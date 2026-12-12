"""Assistant access: the token, the endpoint, and every tool, against a real database.

The tools are called as the endpoint calls them, with a real connection and a
real principal. The endpoint itself is driven over the real ASGI app, once with
raw JSON-RPC and once with the SDK's own client.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import email
import json
import shutil
import socket
import sqlite3
from functools import partial
from typing import TypedDict

import anyio
import httpx2
import pydantic
import pytest
from aiosmtpd.controller import Controller
from fastapi import Request
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from gear_tracker import accounts, assistant, derived, events, localtime, notify, offsite, views
from gear_tracker.app import create_app
from gear_tracker.db import connect, open_db
from gear_tracker.errors import ApiError, BadRequest, Conflict, Forbidden, NotFound, Unavailable
from gear_tracker.sync import Principal
from gear_tracker.ulid import new_ulid

RPC = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

ALICE = "01AAAAAAAAAAAAAAAAAAAAAAAA"
DEVICE = "mcp-01BBBBBBBBBBBBBBBBBBBBBBBB"


def by_header(request: Request, _conn) -> Principal | None:
    """Test-only: the caller says who they are in headers, as tests/test_app.py does."""
    user = request.headers.get("X-Test-User")
    if user is None:
        return None
    return Principal(
        user_id=user,
        device_id=request.headers.get("X-Test-Device", DEVICE),
        active=request.headers.get("X-Test-Active", "yes") == "yes",
        role=request.headers.get("X-Test-Role", "user"),
    )


@pytest.fixture
def who() -> Principal:
    return Principal(user_id=ALICE, device_id=DEVICE)


@pytest.fixture
def inventory(db_path, who):
    """A locker with a stove, three tents under one generic, and two locations."""
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "user", ALICE, "created", {"name": "Alice", "role": "user", "active": True})
        made = {}
        for key, name in (("warm", "Warm locker"), ("cold", "Cold locker")):
            made[key] = _new(conn, "location", {"name": name})
        made["tents_cat"] = _new(conn, "category", {"name": "Tents"})
        made["stove"] = _new(conn, "item", {"name": "Camp stove", "home_location_id": made["warm"]})
        made["tents"] = _new(
            conn,
            "item",
            {
                "name": "4-person tent",
                "generic": True,
                "home_location_id": made["cold"],
                "category_ids": [made["tents_cat"]],
            },
        )
        for number in ("1", "2", "3"):
            made[f"t{number}"] = _new(conn, "item", {"parent_id": made["tents"], "number": number})
    return made


def long_ago() -> int:
    """A time before any tool call in the test, so setup replays first whatever the device ids sort to."""
    return events.now_ms() - 1000


def _new(conn, entity_type, payload):
    from gear_tracker.ulid import new_ulid

    entity_id = new_ulid()
    events.append_server(conn, ALICE, entity_type, entity_id, "created", payload)
    return entity_id


@pytest.fixture
def tools(db_path, who, inventory):
    """Call the tool functions the way the endpoint does."""
    with assistant.acting_as(who, db_path):
        yield inventory


def entity(db_path, entity_type, entity_id):
    with open_db(db_path) as conn:
        return derived.get_entity(conn, entity_type, entity_id)


def logged(db_path):
    with open_db(db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM events ORDER BY seq")]


@pytest.fixture
def admin_id(db_path) -> str:
    """A real, active Admin, distinct from Alice (a User) in the inventory fixture (FR-USR-03).

    A real session too, on the same device_id the `admin` Principal below uses, so list_devices
    and revoke_device (FR-USR-14) have a real row to find, the way they would for a token minted
    through /assistant/connect.
    """
    with open_db(db_path) as conn:
        user_id = accounts.install_admin(conn, "Admin Alex", "alex@example.org", "correct horse battery staple")
        accounts._insert_session(conn, user_id, "mcp-01CCCCCCCCCCCCCCCCCCCCCCCC", events.now_ms())
        return user_id


@pytest.fixture
def admin(admin_id) -> Principal:
    return Principal(user_id=admin_id, device_id="mcp-01CCCCCCCCCCCCCCCCCCCCCCCC", role="admin")


@pytest.fixture
def admin_tools(db_path, admin, inventory):
    """Call the tool functions as an Admin's assistant."""
    with assistant.acting_as(admin, db_path):
        yield inventory


def test_an_admin_reads_and_sets_backup_alerts(admin_tools, admin_id):
    first = assistant.get_backups()["backups"]
    assert first["sent_at"] is None
    assert first["stale_hours"] == 36
    assert assistant.set_backups(stale_hours=48)["backups"]["recipients"] == []
    done = assistant.set_backups(recipients=[admin_id])["backups"]
    assert done["stale_hours"] == 48
    assert [r["id"] for r in done["recipients"]] == [admin_id]
    with pytest.raises(BadRequest, match="say what to change"):
        assistant.set_backups()


def test_get_backups_returns_the_folder_link(admin_tools, db_path):
    with open_db(db_path) as conn:
        offsite.record_sent(conn, "offsite:gear-tracker", link="https://drive.example.org/f/abc")
    assert assistant.get_backups()["backups"]["destination_url"] == "https://drive.example.org/f/abc"


# --- the token ------------------------------------------------------------------------------


@pytest.fixture
def real(db_path):
    """The real authenticator, with an Admin who has signed in."""
    with open_db(db_path) as conn:
        accounts.create_admin(conn, "Alex", "alex@example.org", "correct horse")
    client = TestClient(create_app(db_path))
    signed = client.post(
        "/auth/sign-in", json={"email": "alex@example.org", "password": "correct horse", "device_id": "phone-a"}
    ).json()
    client.headers["Authorization"] = f"Bearer {signed['token']}"
    return client


def call(client, method, params=None, token=None):
    headers = dict(RPC)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    )


def test_connecting_an_assistant_hands_back_a_token_that_works(real):
    made = real.post("/assistant/connect").json()
    assert made["device_id"].startswith(accounts.ASSISTANT_PREFIX)
    assert made["path"] == "/mcp"

    with real as client:
        answered = call(client, "tools/list", token=made["token"])
    assert answered.status_code == 200
    assert answered.json()["result"]["tools"]


def test_the_assistant_is_a_device_in_the_list_and_revoking_it_ends_the_token(real):
    made = real.post("/assistant/connect").json()
    me = real.get("/users").json()["users"][0]["id"]

    devices = real.get(f"/users/{me}/devices").json()["devices"]
    assert made["device_id"] in [d["device_id"] for d in devices]

    real.post(f"/users/{me}/devices/{made['device_id']}/revoke")
    with real as client:
        assert call(client, "tools/list", token=made["token"]).status_code == 401


def test_a_bad_token_is_401_and_a_phones_token_is_403(real):
    with real as client:
        refused = call(client, "tools/list", token="not-a-token")
        assert refused.status_code == 401
        assert refused.json()["error"] == "unauthorized"

        # The Admin's own phone token is signed in, and still not an assistant:
        # a phone keeps its own device_seq, and the server keeps an assistant's.
        phone = client.post(
            "/mcp", headers={**RPC, **dict(client.headers)}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert phone.status_code == 403


def test_a_deactivated_account_cannot_use_its_assistant(db_path):
    with TestClient(create_app(db_path, by_header)) as client:
        headers = {**RPC, "X-Test-User": ALICE, "X-Test-Active": "no"}
        refused = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert refused.status_code == 403
    assert refused.json()["error"] == "deactivated"


def test_a_token_gets_a_hundred_and_twenty_calls_a_minute(db_path):
    with TestClient(create_app(db_path, by_header)) as client:
        headers = {**RPC, "X-Test-User": ALICE}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        codes = [client.post("/mcp", headers=headers, json=body).status_code for _ in range(121)]
    assert codes[:120] == [200] * 120
    assert codes[120] == 429


# --- the tool list --------------------------------------------------------------------------


def test_the_tool_list_is_a_user_and_an_admin_together(db_path):
    with TestClient(create_app(db_path, by_header)) as client:
        listed = client.post(
            "/mcp", headers={**RPC, "X-Test-User": ALICE}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        ).json()
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {tool.__name__ for tool in assistant.TOOLS}
    # An Admin's token unlocks an Admin's tools too (FR-MCP-10): the same roster is always
    # listed, and it is each tool's own call that refuses a User at the time it is used.
    for admin_only in ("list_users", "get_mail", "get_group", "delete_item", "print_codes", "preview_csv_import"):
        assert admin_only in names
    assert all(tool.__doc__ for tool in assistant.TOOLS)


def test_the_sdks_own_client_can_talk_to_it(db_path, who, inventory):
    app = create_app(db_path, by_header)

    async def scenario():
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver", headers={"X-Test-User": ALICE}
        )
        async with (
            app.router.lifespan_context(app),
            http,
            streamable_http_client("http://testserver/mcp", http_client=http) as (read, write, *_),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            found = await session.call_tool("search_items", {"query": "stove"})
            content = found.content[0]
            assert isinstance(content, TextContent)
            return [t.name for t in listed.tools], found.is_error, content.text

    names, failed, text = anyio.run(scenario)
    assert "search_items" in names
    assert not failed
    assert "Camp stove" in text


def test_a_refusal_keeps_its_reason_over_the_wire(db_path, who, inventory):
    """The SDK hides an unexpected exception behind a generic message; the app's refusals are not those."""
    app = create_app(db_path, by_header)

    async def scenario():
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver", headers={"X-Test-User": ALICE}
        )
        async with (
            app.router.lifespan_context(app),
            http,
            streamable_http_client("http://testserver/mcp", http_client=http) as (read, write, *_),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return await session.call_tool("check_out", {"item_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV"})

    result = anyio.run(scenario)
    assert result.is_error
    assert "no item with id 01ARZ3NDEKTSV4RRFFQ69G5FAV" in result.content[0].text


def test_a_coerced_type_is_refused_at_the_wire_not_silently_converted(db_path, who, inventory):
    """A JSON string is not a count, over MCP's own transport, not just the arg model in isolation."""
    app = create_app(db_path, by_header)

    async def scenario():
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver", headers={"X-Test-User": ALICE}
        )
        async with (
            app.router.lifespan_context(app),
            http,
            streamable_http_client("http://testserver/mcp", http_client=http) as (read, write, *_),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return await session.call_tool("search_items", {"include_retired": "true"})

    result = anyio.run(scenario)
    assert result.is_error
    assert "include_retired" in result.content[0].text


# --- arguments validate strictly, the same as the event log -----------------------------------


def _arg_model(name):
    """The real model the SDK generated for one tool's arguments, coercion rules and all."""
    tool = assistant.build_server()._tool_manager.get_tool(name)
    assert tool is not None
    return tool.fn_metadata.arg_model


def test_set_group_refuses_true_for_overdue_days():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("set_group").model_validate({"fields": {"overdue_days": True}})


def test_check_out_refuses_a_string_count():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("check_out").model_validate({"item_id": "x", "count": "3"})


def test_set_user_active_refuses_one_for_active():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("set_user_active").model_validate({"user_id": "x", "active": 1})


def test_update_user_refuses_an_unknown_field():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("update_user").model_validate({"user_id": "x", "fields": {"name": "Bea", "role": "admin"}})


def test_update_user_refuses_a_bad_email():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("update_user").model_validate({"user_id": "x", "fields": {"email": "not-an-email"}})


def test_add_calendar_feed_refuses_a_url_that_is_not_https():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("add_calendar_feed").model_validate({"url": "http://example.org/feed.ics"})


def test_set_backups_hours_are_strict():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("set_backups").model_validate({"stale_hours": "48"})


def test_recount_refuses_a_float_count():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("recount").model_validate({"item_id": "x", "count": 2.0, "reason": "shelf check"})


def test_create_reservation_refuses_true_for_a_generic_lines_quantity():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("create_reservation").model_validate(
            {
                "event": "Camp",
                "starts": "2099-01-01",
                "ends": "2099-01-02",
                "generics": [{"item_id": "x", "quantity": True}],
            }
        )


def test_create_join_link_refuses_a_string_for_expiry_days():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("create_join_link").model_validate({"expiry_days": "7"})


def test_create_join_link_refuses_a_day_count_that_is_not_one_of_the_three_choices():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("create_join_link").model_validate({"expiry_days": 14})


# --- reading ---------------------------------------------------------------------------------


def test_search_groups_units_under_their_generic_and_counts_them(tools):
    rows = assistant.search_items()["rows"]
    kinds = {row["name"]: row for row in rows}
    assert kinds["Camp stove"]["kind"] == "single"
    assert kinds["Camp stove"]["home"] == "Warm locker"
    assert kinds["4-person tent"] == {
        "kind": "generic",
        "item_id": tools["tents"],
        "name": "4-person tent",
        "units": 3,
        "in": 3,
        "out": 0,
        "missing": 0,
        "unit_ids": [tools["t1"], tools["t2"], tools["t3"]],
        "categories": ["Tents"],
    }
    assert assistant.search_items(query="stove")["count"] == 1
    assert assistant.search_items(query="nothing here")["rows"] == []


def test_search_filters_by_location_and_status(tools):
    assistant.check_out(tools["stove"], event="Fall Camp")
    assert [r["name"] for r in assistant.search_items(status="out")["rows"]] == ["Camp stove"]
    # Units still group under their generic; with the stove out, only the tents are in.
    still_in = assistant.search_items(status="in")["rows"]
    assert [r["name"] for r in still_in] == ["4-person tent"]
    assert still_in[0]["units"] == 3


def test_search_counts_a_generic_over_all_its_units_and_lists_the_ones_that_match(tools):
    assistant.check_out(tools["t1"])
    row = next(r for r in assistant.search_items(status="in")["rows"] if r["name"] == "4-person tent")
    assert (row["units"], row["in"], row["out"], row["missing"]) == (2, 2, 1, 0)
    assert row["unit_ids"] == [tools["t2"], tools["t3"]]
    assert [r["name"] for r in assistant.search_items(location_id=tools["warm"])["rows"]] == ["Camp stove"]


def test_search_filters_by_what_is_not_set_up(db_path, tools):
    """FR-MCP-39."""
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())
        events.append_server(
            conn, ALICE, "code", "ABCDEFGH23", "code_bound", {"item_id": tools["stove"]}, now=long_ago()
        )
    assistant.update_item(tools["t1"], assistant.ItemFields(home_location_id=tools["cold"], sub_location="shelf 4"))

    def found(needs):
        return {r["name"]: r for r in assistant.search_items(needs=needs)["rows"]}

    assert set(found("code")) == {"4-person tent"}
    assert set(found("location")) == {"4-person tent"}
    assert found("location")["4-person tent"]["units"] == 2
    assert set(found("shelf")) == {"Camp stove", "4-person tent"}
    assert found("shelf")["4-person tent"]["units"] == 2

    assistant.unassign_code(tools["stove"])
    assert set(found("code")) == {"Camp stove", "4-person tent"}


def test_search_refuses_an_unknown_needs():
    with pytest.raises(pydantic.ValidationError):
        _arg_model("search_items").model_validate({"needs": "photo"})


def test_get_item_carries_the_unit_its_generic_its_history_and_its_tickets(tools):
    assistant.check_out(tools["t1"], event="Fall Camp")
    assistant.raise_ticket(tools["t1"], "bent pole")
    unit = assistant.get_item(tools["t1"])

    assert unit["name"] == "4-person tent #1"
    assert unit["generic_id"] == tools["tents"] and unit["number"] == "1"
    assert unit["status"] == "out" and unit["holder"] == "Alice"
    assert unit["event"] == "Fall Camp"
    assert unit["categories"] == ["Tents"]  # a unit reads its generic's categories (FR-SET-07)
    assert [t["description"] for t in unit["open_tickets"]] == ["bent pole"]
    assert [h["type"] for h in unit["history"]] == ["checked_out"]
    assert unit["history"][0]["by"] == "Alice"
    assert unit["notes"] == []

    generic = assistant.get_item(tools["tents"])
    assert generic["generic"] is True
    assert [u["name"] for u in generic["units"]] == ["4-person tent #1", "4-person tent #2", "4-person tent #3"]

    with pytest.raises(NotFound):
        assistant.get_item("nope")


def test_a_deleted_item_is_not_there_at_all(db_path, tools):
    """A record made in error is off every list, and no tool acts on it (FR-INV-32)."""
    gone = {"field": "deleted", "value": True, "old": None}
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "item", tools["stove"], "field_changed", gone)

    assert [r["name"] for r in assistant.search_items()["rows"]] == ["4-person tent"]
    line = assistant.GenericLine(item_id=tools["stove"], quantity=1)
    with pytest.raises(NotFound):
        assistant.create_reservation("Camp", "2099-01-01", "2099-01-02", generics=[line])
    with pytest.raises(NotFound):
        assistant.create_reservation("Camp", "2099-01-01", "2099-01-02", items=[tools["stove"]])
    with pytest.raises(NotFound):
        assistant.get_item(tools["stove"])
    with pytest.raises(NotFound):
        assistant.check_out(tools["stove"])


def test_whats_out_is_by_holder_with_the_event(tools):
    assistant.check_out(tools["stove"], event="Fall Camp")
    report = assistant.whats_out()
    assert report["total"] == 1 and report["overdue"] == 0
    assert report["holders"][0]["holder"] == "Alice"
    assert report["holders"][0]["items"][0]["event"] == "Fall Camp"


def test_whats_out_narrows_to_one_event(tools, pool_id):
    assistant.check_out(tools["stove"], event="Fall  Camp")
    assistant.check_out(pool_id, count=4, event="fall camp")
    assistant.check_out(pool_id, count=2, event="Meeting")

    report = assistant.whats_out(event="FALL CAMP")

    rows = [row for holder in report["holders"] for row in holder["items"]]
    assert sorted((r["item_id"], r.get("count")) for r in rows) == sorted([(tools["stove"], None), (pool_id, 4)])
    assert report["total"] == 2
    assert assistant.whats_out(event="Nothing here") == {"holders": [], "total": 0, "overdue": 0}
    everything = assistant.whats_out(event="  ")
    assert sum(len(holder["items"]) for holder in everything["holders"]) == 3


def test_check_out_refuses_more_of_a_pool_than_are_in(pool_id):
    with pytest.raises(BadRequest, match="only 20 in; recount first"):
        assistant.check_out(pool_id, count=21)
    assistant.check_out(pool_id, count=20)


def test_list_locations_counts_what_lives_there(tools):
    found = {loc["name"]: loc for loc in assistant.list_locations()["locations"]}
    assert found["Warm locker"]["items"] == 1
    assert found["Cold locker"]["items"] == 1  # the generic; its units take no home of their own here


def test_list_categories_counts_the_units_not_the_generic(tools):
    found = {cat["name"]: cat for cat in assistant.list_categories()["categories"]}
    assert found["Tents"]["items"] == 3
    assert found["Tents"]["category_id"] == tools["tents_cat"]


def test_list_repairs_shows_open_ones_with_their_comments(tools):
    ticket = assistant.raise_ticket(tools["stove"], "valve sticks")["ticket_id"]
    assistant.comment_ticket(ticket, "new valve ordered")
    open_now = assistant.list_repairs()["tickets"]
    assert [t["item"] for t in open_now] == ["Camp stove"]
    assert [c["text"] for c in open_now[0]["comments"]] == ["new valve ordered"]

    assistant.set_ticket_state(ticket, "resolved")
    assert assistant.list_repairs()["tickets"] == []
    assert [t["state"] for t in assistant.list_repairs(open_only=False)["tickets"]] == ["resolved"]
    with pytest.raises(NotFound):
        assistant.comment_ticket("nope", "hello")


def test_delete_ticket_takes_an_untouched_ticket_of_your_own_off_every_list(db_path, tools, admin):
    mine = assistant.raise_ticket(tools["stove"], "valve sticks")["ticket_id"]
    assert assistant.delete_ticket(mine) == {"ticket_id": mine, "deleted": True}
    assert entity(db_path, "repair", mine)["state"] == "wont_fix"
    assert assistant.list_repairs(open_only=False)["tickets"] == []
    with pytest.raises(NotFound):
        assistant.comment_ticket(mine, "hello")

    touched = assistant.raise_ticket(tools["stove"], "leg bent")["ticket_id"]
    with assistant.acting_as(admin, db_path):
        assistant.comment_ticket(touched, "on it")
    with pytest.raises(BadRequest, match="ask an Admin"):
        assistant.delete_ticket(touched)
    assert entity(db_path, "repair", touched)["state"] == "open"
    with assistant.acting_as(admin, db_path):
        assistant.delete_ticket(touched)
    assert assistant.list_repairs(open_only=False)["tickets"] == []


# --- writing ------------------------------------------------------------------------------------


def test_a_write_is_an_ordinary_event_from_the_assistant_device(db_path, tools, who):
    assistant.check_out(tools["stove"])

    movement = [e for e in logged(db_path) if e["type"] == "checked_out"]
    assert len(movement) == 1
    assert movement[0]["actor_id"] == ALICE
    assert movement[0]["device_id"] == DEVICE
    assert movement[0]["device_seq"] == 1
    assert entity(db_path, "item", tools["stove"])["status"] == "out"


def test_device_seq_climbs_across_calls_and_is_kept_on_the_server(db_path, tools):
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"])
    assistant.check_out(tools["t1"])

    mine = [e["device_seq"] for e in logged(db_path) if e["device_id"] == DEVICE]
    assert mine == [1, 2, 3]
    with open_db(db_path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (f"device_seq:{DEVICE}",)).fetchone()
    assert int(row["value"]) == 3


def test_check_out_and_in_mirror_the_app(db_path, tools):
    assistant.check_out(tools["t1"], event="Fall Camp")
    with pytest.raises(Conflict):
        assistant.check_out(tools["t1"])
    with pytest.raises(BadRequest):
        assistant.check_out(tools["tents"])  # a generic does not move (FR-INV-21)

    back = assistant.check_in(tools["t1"])
    assert back["status"] == "in"
    with pytest.raises(Conflict):
        assistant.check_in(tools["t1"])
    assert entity(db_path, "item", tools["t1"])["holder_id"] is None


def test_check_in_clears_missing(db_path, tools):
    assistant.mark_missing(tools["stove"])
    assert entity(db_path, "item", tools["stove"])["missing"] is True
    assert assistant.mark_missing(tools["stove"])["already"] is True

    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"])
    assert entity(db_path, "item", tools["stove"])["missing"] is False


def test_a_generic_or_a_pool_cannot_be_marked_missing(tools, pool_id):
    with pytest.raises(BadRequest, match="one of its units does"):
        assistant.mark_missing(tools["tents"])
    with pytest.raises(BadRequest, match="use mark_pool_missing"):
        assistant.mark_missing(pool_id)


def test_unassign_code_releases_it_and_needs_one_bound_first(db_path, tools):
    with pytest.raises(BadRequest):
        assistant.unassign_code(tools["stove"])

    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())
        events.append_server(
            conn, ALICE, "code", "ABCDEFGH23", "code_bound", {"item_id": tools["stove"]}, now=long_ago()
        )

    released = assistant.unassign_code(tools["stove"])
    assert released == {"item_id": tools["stove"], "code": "ABCDEFGH23"}
    assert entity(db_path, "code", "ABCDEFGH23")["item_id"] is None

    with pytest.raises(BadRequest):
        assistant.unassign_code(tools["stove"])


def test_deleting_merging_and_unmerging_are_admin_only(tools):
    with pytest.raises(Forbidden) as exc:
        assistant.delete_item(tools["stove"])
    assert exc.value.message == "Admins only"
    with pytest.raises(Forbidden):
        assistant.merge_items(tools["t1"], tools["t2"])
    with pytest.raises(Forbidden):
        assistant.unmerge_item(tools["t1"])


def test_an_admin_deletes_an_item_that_is_in(db_path, admin_tools):
    deleted = assistant.delete_item(admin_tools["stove"])
    assert deleted == {"item_id": admin_tools["stove"], "deleted": True, "released_codes": []}
    assert entity(db_path, "item", admin_tools["stove"])["deleted"] is True
    with pytest.raises(NotFound):
        assistant.get_item(admin_tools["stove"])


def test_deleting_an_item_releases_its_codes(db_path, admin_tools):
    """The record was made in error, so its stickers are free to go on the real one (FR-INV-32, FR-TAG-14)."""
    stove = admin_tools["stove"]
    with open_db(db_path) as conn:
        for code in ("ABCDEFGH23", "BCDEFGHJ34"):
            events.append_server(conn, ALICE, "code", code, "created", {}, now=long_ago())
            events.append_server(conn, ALICE, "code", code, "code_bound", {"item_id": stove}, now=long_ago())

    deleted = assistant.delete_item(stove)
    assert deleted["released_codes"] == ["BCDEFGHJ34", "ABCDEFGH23"]
    for code in ("ABCDEFGH23", "BCDEFGHJ34"):
        assert entity(db_path, "code", code)["item_id"] is None

    # Free again: the current code and the replaced one both go on the item that is real.
    assistant.assign_code("ABCDEFGH23", admin_tools["t1"])
    assert entity(db_path, "code", "ABCDEFGH23")["item_id"] == admin_tools["t1"]
    with pytest.raises(NotFound):
        assistant.assign_code("BCDEFGHJ34", stove)


def test_an_item_that_is_out_cannot_be_deleted(admin_tools):
    assistant.check_out(admin_tools["stove"])
    with pytest.raises(BadRequest):
        assistant.delete_item(admin_tools["stove"])


def test_a_generic_with_units_cannot_be_deleted(admin_tools):
    with pytest.raises(BadRequest):
        assistant.delete_item(admin_tools["tents"])


def test_an_admin_merges_a_duplicate_and_can_undo_it(db_path, admin_tools):
    merged = assistant.merge_items(admin_tools["t1"], admin_tools["stove"])
    assert merged == {"duplicate_id": admin_tools["t1"], "survivor_id": admin_tools["stove"]}
    assert entity(db_path, "item", admin_tools["t1"])["merged_into"] == admin_tools["stove"]
    assert assistant.get_item(admin_tools["t1"])["item_id"] == admin_tools["stove"]

    with pytest.raises(BadRequest):
        assistant.merge_items(admin_tools["t1"], admin_tools["stove"])

    unmerged = assistant.unmerge_item(admin_tools["t1"])
    assert unmerged == {"item_id": admin_tools["t1"], "merged_into": None}
    assert entity(db_path, "item", admin_tools["t1"])["merged_into"] is None


def test_an_item_that_is_out_cannot_be_merged(admin_tools):
    assistant.check_out(admin_tools["t1"])
    with pytest.raises(BadRequest):
        assistant.merge_items(admin_tools["t1"], admin_tools["stove"])


def test_a_generic_cannot_be_merged(admin_tools):
    with pytest.raises(BadRequest, match="generic"):
        assistant.merge_items(admin_tools["tents"], admin_tools["stove"])
    with pytest.raises(BadRequest, match="generic"):
        assistant.merge_items(admin_tools["stove"], admin_tools["tents"])


def test_nothing_merges_into_a_deleted_item(admin_tools):
    assistant.delete_item(admin_tools["t3"])
    with pytest.raises(NotFound):
        assistant.merge_items(admin_tools["stove"], admin_tools["t3"])
    with pytest.raises(NotFound):
        assistant.merge_items(admin_tools["t3"], admin_tools["stove"])


def test_a_pool_takes_no_units(db_path, tools):
    with open_db(db_path) as conn:
        pool = _new(conn, "item", {"name": "Tent pegs", "generic": True, "pool": True, "quantity": 40})
    with pytest.raises(BadRequest, match="pool"):
        assistant.add_unit(pool)


def test_an_item_never_merged_refuses_to_unmerge(admin_tools):
    with pytest.raises(BadRequest, match="not merged"):
        assistant.unmerge_item(admin_tools["stove"])


def test_a_pool_with_stock_out_cannot_be_deleted_or_merged(db_path, admin_tools):
    with open_db(db_path) as conn:
        pool = _new(conn, "item", {"name": "Tent pegs", "generic": True, "pool": True, "quantity": 40})
    assistant.check_out(pool, count=10)
    with pytest.raises(BadRequest):
        assistant.delete_item(pool)
    with pytest.raises(BadRequest):
        assistant.merge_items(pool, admin_tools["stove"])


def test_a_pool_with_a_missing_count_cannot_be_deleted_until_it_is_settled(db_path, admin_tools):
    with open_db(db_path) as conn:
        pool = _new(conn, "item", {"name": "Tent pegs", "generic": True, "pool": True, "quantity": 40})
    assistant.check_out(pool, count=2)
    assistant.mark_pool_missing(pool, count=2)
    with pytest.raises(BadRequest, match="mark it found or write it off first"):
        assistant.delete_item(pool)
    assistant.write_off_pool(pool, count=2)
    assert assistant.delete_item(pool)["deleted"] is True


def test_get_item_shows_the_current_code(db_path, tools):
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())
        events.append_server(
            conn, ALICE, "code", "ABCDEFGH23", "code_bound", {"item_id": tools["stove"]}, now=long_ago()
        )
    assert assistant.get_item(tools["stove"])["code"] == "ABCDEFGH23"
    assert "code" not in assistant.get_item(tools["t1"])


def test_creating_an_item_a_generic_and_its_units(db_path, tools):
    made = assistant.create_item("Dining shelter", home_location_id=tools["warm"], description="green")
    assert entity(db_path, "item", made["item_id"])["name"] == "Dining shelter"

    generic = assistant.create_item("Trangia", home_location_id=tools["cold"], generic=True)["item_id"]
    first = assistant.add_unit(generic)
    second = assistant.add_unit(generic, nickname="dented")
    lettered = assistant.add_unit(generic, number=" 3b ")
    assert (first["number"], second["number"], lettered["number"]) == ("1", "2", "3b")
    assert entity(db_path, "item", second["item_id"])["home_location_id"] == tools["cold"]

    with pytest.raises(Conflict):
        assistant.add_unit(generic, number="1")
    with pytest.raises(BadRequest):
        assistant.add_unit(generic, number="   ")
    with pytest.raises(BadRequest):
        assistant.add_unit(tools["stove"])
    with pytest.raises(NotFound):
        assistant.create_item("Axe", home_location_id="nowhere")
    with pytest.raises(BadRequest):
        assistant.create_item("   ")


def test_categorising_an_item(db_path, tools):
    made = assistant.create_item("Axe", home_location_id=tools["warm"], category_ids=[tools["tents_cat"]])
    assert entity(db_path, "item", made["item_id"])["category_ids"] == [tools["tents_cat"]]
    assert assistant.get_item(made["item_id"])["categories"] == ["Tents"]
    rows = {r["name"]: r for r in assistant.search_items()["rows"]}
    assert rows["Axe"]["categories"] == ["Tents"]

    with pytest.raises(NotFound):
        assistant.create_item("Saw", category_ids=["nowhere"])

    with pytest.raises(BadRequest):
        assistant.update_item(tools["t1"], assistant.ItemFields(category_ids=[tools["tents_cat"]]))

    changed = assistant.update_item(tools["tents"], assistant.ItemFields(category_ids=None))
    # None clears the field once, then a second call finds nothing left to change.
    assert changed["changed"] == ["category_ids"]
    again = assistant.update_item(tools["tents"], assistant.ItemFields(category_ids=None))
    assert again["changed"] == []


def test_an_item_can_be_put_in_several_categories(db_path, tools):
    with open_db(db_path) as conn:
        tarps_cat = _new(conn, "category", {"name": "Tarps"})

    made = assistant.create_item("Tarp", category_ids=[tools["tents_cat"], tarps_cat])
    # Stored by name, Tarps before Tents, whatever order the caller gave.
    assert entity(db_path, "item", made["item_id"])["category_ids"] == [tarps_cat, tools["tents_cat"]]
    assert assistant.get_item(made["item_id"])["categories"] == ["Tarps", "Tents"]


def test_changing_to_a_new_set_of_categories_records_one_change(db_path, tools):
    with open_db(db_path) as conn:
        tarps_cat = _new(conn, "category", {"name": "Tarps"})

    changed = assistant.update_item(tools["tents"], assistant.ItemFields(category_ids=[tools["tents_cat"], tarps_cat]))

    assert changed["changed"] == ["category_ids"]
    # Stored in the order replay applied them; read by category name.
    assert entity(db_path, "item", tools["tents"])["category_ids"] == [tools["tents_cat"], tarps_cat]
    assert assistant.get_item(tools["tents"])["categories"] == ["Tarps", "Tents"]


def test_a_category_change_records_what_was_added_and_removed(db_path, tools):
    with open_db(db_path) as conn:
        tarps_cat = _new(conn, "category", {"name": "Tarps"})

    assistant.update_item(tools["tents"], assistant.ItemFields(category_ids=[tarps_cat]))

    payload = json.loads([e["payload"] for e in logged(db_path) if e["type"] == "field_changed"][-1])
    assert payload == {
        "field": "category_ids",
        "value": [tarps_cat],
        "old": [tools["tents_cat"]],
        "added": [tarps_cat],
        "removed": [tools["tents_cat"]],
    }


def test_list_categories_counts_an_item_under_each_of_its_categories(db_path, tools):
    with open_db(db_path) as conn:
        tarps_cat = _new(conn, "category", {"name": "Tarps"})
    assistant.update_item(tools["tents"], assistant.ItemFields(category_ids=[tools["tents_cat"], tarps_cat]))

    found = {cat["name"]: cat for cat in assistant.list_categories()["categories"]}
    assert found["Tents"]["items"] == 3
    assert found["Tarps"]["items"] == 3


def test_an_old_item_with_only_category_id_falls_back_to_one_category(db_path, tools):
    """An item from before September 2026 may still carry the single `category_id`."""
    with open_db(db_path) as conn:
        old_style = _new(conn, "item", {"name": "Old axe", "category_id": tools["tents_cat"]})

    assert assistant.get_item(old_style)["categories"] == ["Tents"]

    assistant.update_item(old_style, assistant.ItemFields(category_ids=[]))

    # category_ids: [] wins over the old category_id it still carries: no categories.
    assert "categories" not in assistant.get_item(old_style)


def test_updating_an_item_records_only_what_differs(db_path, tools):
    changed = assistant.update_item(
        tools["stove"], assistant.ItemFields(description="Two burner", sub_location="shelf 3")
    )
    assert set(changed["changed"]) == {"description", "sub_location"}
    again = assistant.update_item(tools["stove"], assistant.ItemFields(description="Two burner"))
    assert again["changed"] == []

    assistant.update_item(tools["t2"], assistant.ItemFields(nickname="patched fly"))
    assert assistant.get_item(tools["t2"])["name"] == "4-person tent #2 (patched fly)"
    with pytest.raises(Conflict):
        assistant.update_item(tools["t2"], assistant.ItemFields(number="3"))
    with pytest.raises(BadRequest):
        assistant.update_item(tools["stove"], assistant.ItemFields(number="2"))
    with pytest.raises(BadRequest):
        assistant.update_item(tools["stove"], assistant.ItemFields())


# --- reservations ------------------------------------------------------------------------------


class _EventDates(TypedDict):
    event: str
    starts: str
    ends: str


FALL: _EventDates = {"event": "Fall Camp", "starts": "2099-10-02", "ends": "2099-10-04"}


def test_a_reservation_is_created_edited_and_cancelled(db_path, tools):
    made = assistant.create_reservation(**FALL, items=[tools["stove"]])
    assert made["saved"] is True
    reservation_id = made["reservation_id"]

    assistant.add_to_reservation(reservation_id, tools["tents"], quantity=2)
    assistant.add_to_reservation(reservation_id, tools["t1"])
    got = assistant.get_reservation(reservation_id)
    assert [row["name"] for row in got["to_pack"]] == ["4-person tent #1", "Camp stove"]
    assert got["generic_lines"] == [{"item_id": tools["tents"], "name": "4-person tent", "quantity": 2, "done": 0}]

    assistant.remove_from_reservation(reservation_id, tools["t1"])
    assistant.remove_from_reservation(reservation_id, tools["tents"])
    assert assistant.get_reservation(reservation_id)["items"] == 1
    assert assistant.get_reservation(reservation_id)["generic_lines"] == []

    renamed = assistant.update_reservation(reservation_id, event="Fall camp 2026", ends="2099-10-05")
    assert set(renamed["changed"]) == {"event", "ends"}
    assert entity(db_path, "reservation", reservation_id)["ends"] == "2099-10-05"

    assistant.cancel_reservation(reservation_id)
    assert entity(db_path, "reservation", reservation_id)["cancelled"] is True
    assert assistant.cancel_reservation(reservation_id)["already"] is True


def test_the_gear_list_is_only_ever_written_one_line_at_a_time(db_path, tools):
    made = assistant.create_reservation(**FALL)["reservation_id"]
    assistant.add_to_reservation(made, tools["stove"])
    assistant.add_to_reservation(made, tools["tents"], quantity=1)
    assistant.remove_from_reservation(made, tools["stove"])

    kinds = [e["type"] for e in logged(db_path) if e["entity_type"] == "reservation"]
    assert kinds == ["created", "item_added", "quantity_changed", "item_removed"]
    # A whole-list write is not a thing the server will take (FR-RES-07).
    with open_db(db_path) as conn, pytest.raises(ApiError, match="one line at a time"):
        assistant._push(
            conn,
            Principal(user_id=ALICE, device_id=DEVICE),
            [assistant._draft("reservation", made, "field_changed", {"field": "items", "value": [], "old": []})],
        )


def test_a_clash_is_named_and_nothing_is_saved(db_path, tools):
    first = assistant.create_reservation(**FALL, items=[tools["stove"]])["reservation_id"]

    refused = assistant.create_reservation(
        event="Cub camp", starts="2099-10-04", ends="2099-10-05", items=[tools["stove"]]
    )
    assert refused["saved"] is False
    assert refused["clashes"] == [
        {"reservation_id": first, "event": "Fall Camp", "detail": "Camp stove"},
    ]
    assert refused["message"] == "Already reserved for Fall Camp (Camp stove)."
    assert len([e for e in logged(db_path) if e["entity_type"] == "reservation"]) == 1


def test_an_event_alone_over_stock_is_refused_and_nothing_is_saved(db_path, tools):
    refused = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=4)])
    assert refused["saved"] is False
    assert refused["message"] == "More than we have: 4 × 4-person tent, we have 3."
    assert refused["clashes"] == []
    assert refused["over_stock"] == [{"item_id": tools["tents"], "name": "4-person tent", "wanted": 4, "owned": 3}]
    assert [e for e in logged(db_path) if e["entity_type"] == "reservation"] == []

    made = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)])
    assert made["saved"] is True
    made = made["reservation_id"]
    over = assistant.add_to_reservation(made, tools["t1"])
    assert over["saved"] is False
    assert over["over_stock"][0]["wanted"] == 4
    assert "4-person tent #1" not in str(assistant.get_reservation(made)["to_pack"])


def test_an_event_already_over_stock_can_be_edited_unless_it_asks_for_more(tools):
    made = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)])
    made = made["reservation_id"]
    assistant.retire_item(tools["t3"])

    renamed = assistant.update_reservation(made, event="Fall Camp 2")
    assert renamed["saved"] is True
    assert assistant.get_reservation(made)["event"] == "Fall Camp 2"

    raised = assistant.add_to_reservation(made, tools["tents"], quantity=4)
    assert raised["saved"] is False
    assert raised["over_stock"] == [{"item_id": tools["tents"], "name": "4-person tent", "wanted": 4, "owned": 2}]


def test_an_event_over_stock_says_so_when_read(tools):
    made = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)])
    made = made["reservation_id"]
    assert assistant.get_reservation(made)["over_stock"] == []
    row = next(r for r in assistant.list_reservations()["reservations"] if r["reservation_id"] == made)
    assert row["over_stock"] is False

    assistant.retire_item(tools["t3"])

    assert assistant.get_reservation(made)["over_stock"] == [
        {"item_id": tools["tents"], "name": "4-person tent", "wanted": 3, "owned": 2}
    ]
    row = next(r for r in assistant.list_reservations()["reservations"] if r["reservation_id"] == made)
    assert row["over_stock"] is True


def test_a_past_or_cancelled_event_over_stock_says_nothing(tools):
    tents = [assistant.GenericLine(item_id=tools["tents"], quantity=3)]
    old = assistant.create_reservation(event="Last spring", starts="2020-04-01", ends="2020-04-03", generics=tents)
    old = old["reservation_id"]
    soon = assistant.create_reservation(**FALL, generics=tents)["reservation_id"]
    assistant.retire_item(tools["t3"])

    assert assistant.get_reservation(old)["over_stock"] == []
    listed = assistant.list_reservations(upcoming_only=False)["reservations"]
    assert [(r["reservation_id"], r["over_stock"]) for r in listed] == [(old, False), (soon, True)]

    assistant.cancel_reservation(soon)
    assert assistant.get_reservation(soon)["over_stock"] == []


def test_an_event_over_stock_still_says_so_on_its_last_day(tools, monkeypatch):
    made = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)])
    made = made["reservation_id"]
    assistant.retire_item(tools["t3"])
    last_day = int(datetime.datetime(2099, 10, 4, 12, tzinfo=datetime.UTC).timestamp() * 1000)
    monkeypatch.setattr(assistant, "now_ms", lambda: last_day)

    assert assistant.get_reservation(made)["over_stock"] != []
    row = next(r for r in assistant.list_reservations()["reservations"] if r["reservation_id"] == made)
    assert row["over_stock"] is True


def test_an_event_over_stock_still_says_so_on_its_last_evening(tools, monkeypatch, server_tz):
    made = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)])
    made = made["reservation_id"]
    assistant.retire_item(tools["t3"])
    evening = int(datetime.datetime(2099, 10, 5, 5, 57, tzinfo=datetime.UTC).timestamp() * 1000)
    monkeypatch.setattr(assistant, "now_ms", lambda: evening)

    listed = assistant.list_reservations()
    assert listed["today"] == FALL["ends"]
    assert assistant.get_reservation(made)["over_stock"] != []
    row = next(r for r in listed["reservations"] if r["reservation_id"] == made)
    assert row["over_stock"] is True


def test_over_stock_is_named_before_a_clash(tools):
    first = assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)])
    assert first["saved"] is True

    refused = assistant.create_reservation(
        event="Cub camp",
        starts="2099-10-03",
        ends="2099-10-03",
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=4)],
    )
    assert refused["saved"] is False
    assert refused["clashes"] == []
    assert refused["message"].startswith("More than we have:")
    assert "Fall Camp" not in refused["message"]


def test_a_generic_over_stock_clashes_on_the_way_in(tools):
    assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)])
    fits = assistant.create_reservation(
        event="Cub camp",
        starts="2099-10-03",
        ends="2099-10-05",
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)],
    )
    assert fits["saved"] is True

    over = assistant.add_to_reservation(fits["reservation_id"], tools["tents"], quantity=2)
    assert over["saved"] is False
    assert "we have 3" in over["clashes"][0]["detail"]


def test_get_item_lists_its_upcoming_reservations(tools):
    """Named directly, named through a generic line, cancelled, or ended (FR-INV-37, FR-RES-13)."""
    named = assistant.create_reservation(**FALL, items=[tools["stove"]])["reservation_id"]
    by_generic = assistant.create_reservation(
        event="Spring camp",
        starts="2099-11-01",
        ends="2099-11-03",
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)],
    )["reservation_id"]
    cancelled = assistant.create_reservation(
        event="Cub camp", starts="2099-12-01", ends="2099-12-03", items=[tools["stove"]]
    )["reservation_id"]
    assistant.cancel_reservation(cancelled)
    assistant.create_reservation(event="Last spring", starts="2020-04-01", ends="2020-04-03", items=[tools["stove"]])

    assert assistant.get_item(tools["stove"])["reservations"] == [
        {"reservation_id": named, "event": "Fall Camp", "starts": "2099-10-02", "ends": "2099-10-04"}
    ]

    # A generic's line reserves the type, not one particular unit: every unit sees it.
    assert [r["reservation_id"] for r in assistant.get_item(tools["t1"])["reservations"]] == [by_generic]
    assert [r["reservation_id"] for r in assistant.get_item(tools["t2"])["reservations"]] == [by_generic]
    assert assistant.get_item(tools["tents"])["reservations"] == [
        {"reservation_id": by_generic, "event": "Spring camp", "starts": "2099-11-01", "ends": "2099-11-03"}
    ]


def test_moving_the_dates_onto_another_camp_is_refused(tools):
    assistant.create_reservation(**FALL, items=[tools["stove"]])
    later = assistant.create_reservation(
        event="Cub camp", starts="2099-11-01", ends="2099-11-02", items=[tools["stove"]]
    )["reservation_id"]

    refused = assistant.update_reservation(later, starts="2099-10-03", ends="2099-10-03")
    assert refused["saved"] is False and refused["clashes"][0]["event"] == "Fall Camp"
    assert assistant.get_reservation(later)["starts"] == "2099-11-01"


def test_duplicating_a_reservation_copies_its_gear_onto_new_days(tools):
    last_year = assistant.create_reservation(
        event="Fall Camp",
        starts="2025-10-03",
        ends="2025-10-05",
        items=[tools["stove"]],
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)],
    )["reservation_id"]

    copy = assistant.duplicate_reservation(last_year, "Fall Camp 2026", "2099-10-02", "2099-10-04")
    assert copy["saved"] is True and copy["copied_from"] == last_year
    made = assistant.get_reservation(copy["reservation_id"])
    assert [row["name"] for row in made["to_pack"]] == ["Camp stove"]
    assert made["generic_lines"][0]["quantity"] == 2

    again = assistant.duplicate_reservation(last_year, "Cub camp", "2099-10-03", "2099-10-03")
    assert again["saved"] is False


def test_deleted_gear_leaves_its_events_and_their_copies(db_path, tools):
    """FR-RES-64."""
    with open_db(db_path) as conn:
        pegs = _new(conn, "item", {"name": "Tent pegs", "generic": True, "pool": True, "quantity": 40})
    made = assistant.create_reservation(
        **FALL,
        items=[tools["stove"]],
        generics=[
            assistant.GenericLine(item_id=tools["tents"], quantity=2),
            assistant.GenericLine(item_id=pegs, quantity=10),
        ],
    )["reservation_id"]
    gone = {"field": "deleted", "value": True, "old": None}
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "item", tools["stove"], "field_changed", gone)
        events.append_server(conn, ALICE, "item", pegs, "field_changed", gone)

    got = assistant.get_reservation(made)
    assert got["to_pack"] == []
    assert [g["name"] for g in got["generic_lines"]] == ["4-person tent"]
    assert [g["name"] for g in got["generic_out"]] == ["4-person tent"]
    assert (got["items"], got["generics"]) == (0, 2)
    row = next(r for r in assistant.list_reservations()["reservations"] if r["reservation_id"] == made)
    assert (row["items"], row["generics"]) == (0, 2)

    copy_id = assistant.duplicate_reservation(made, "Spring camp", "2099-05-01", "2099-05-03")["reservation_id"]
    copy = entity(db_path, "reservation", copy_id)
    assert copy["items"] == []
    assert copy["generics"] == [{"item_id": tools["tents"], "quantity": 2}]

    with pytest.raises(NotFound):
        assistant.add_to_reservation(made, tools["stove"])
    with pytest.raises(NotFound):
        assistant.remove_from_reservation(made, tools["stove"])
    assistant.add_to_reservation(made, tools["t1"])
    saved = entity(db_path, "reservation", made)
    assert saved["items"] == [tools["stove"], tools["t1"]]
    assert len(saved["generics"]) == 2


def test_packing_is_derived_from_what_went_out_for_the_reservation(tools):
    made = assistant.create_reservation(
        **FALL, items=[tools["stove"]], generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)]
    )["reservation_id"]
    assistant.check_out(tools["stove"], event="Fall Camp", reservation_id=made)
    assistant.check_out(tools["t2"], event="Fall Camp", reservation_id=made)

    packed = assistant.get_reservation(made)
    assert [row["name"] for row in packed["packed"]] == ["Camp stove"]
    assert packed["to_pack"] == []
    assert packed["generic_lines"][0]["done"] == 1
    assert packed["fully_packed"] is True


def test_get_reservation_lists_what_is_not_back(tools, pool_id):
    made = assistant.create_reservation(
        **FALL,
        items=[tools["stove"]],
        generics=[
            assistant.GenericLine(item_id=tools["tents"], quantity=1),
            assistant.GenericLine(item_id=pool_id, quantity=4),
        ],
    )["reservation_id"]
    clean = assistant.get_reservation(made)
    assert clean["not_returned"] == []
    assert [g["out"] for g in clean["generic_out"]] == [0, 0]

    assistant.check_out(tools["stove"], event="Fall Camp", reservation_id=made)
    assistant.send_home_with(tools["stove"], "Smith")
    assistant.check_out(tools["t2"], event="Fall Camp", reservation_id=made)
    assistant.check_out(pool_id, count=5, event="Fall Camp", reservation_id=made)

    got = assistant.get_reservation(made)
    assert [(row["name"], row["cleaner"]) for row in got["not_returned"]] == [("Camp stove", "Smith")]
    assert {g["item_id"]: (g["quantity"], g["out"]) for g in got["generic_out"]} == {
        tools["tents"]: (1, 1),
        pool_id: (4, 5),
    }

    assistant.check_in(tools["stove"])
    assistant.check_in(tools["t2"])
    assistant.check_in(pool_id, count=5)
    back = assistant.get_reservation(made)
    assert back["not_returned"] == []
    assert [g["out"] for g in back["generic_out"]] == [0, 0]


def test_a_check_out_under_the_event_name_alone_packs_nothing(tools):
    made = assistant.create_reservation(**FALL, items=[tools["stove"]])["reservation_id"]
    assistant.check_out(tools["stove"], event="Fall Camp")
    assert [row["name"] for row in assistant.get_reservation(made)["to_pack"]] == ["Camp stove"]


def test_check_out_for_an_unknown_reservation_is_refused(tools):
    with pytest.raises(NotFound):
        assistant.check_out(tools["stove"], reservation_id="01ARZ3NDEKTSV4RRFFQ69G5FAV")


def test_reservations_are_listed_upcoming_or_all(tools):
    old = assistant.create_reservation(event="Last spring", starts="2020-04-01", ends="2020-04-03")["reservation_id"]
    soon = assistant.create_reservation(event="Fall Camp", starts="2099-10-02", ends="2099-10-04")["reservation_id"]

    upcoming = [r["reservation_id"] for r in assistant.list_reservations()["reservations"]]
    assert upcoming == [soon]
    everything = [r["reservation_id"] for r in assistant.list_reservations(upcoming_only=False)["reservations"]]
    assert everything == [old, soon]
    with pytest.raises(NotFound):
        assistant.get_reservation("nope")


def test_reservations_list_how_much_is_out_under_each(tools):
    old = assistant.create_reservation(
        event="Last spring",
        starts="2020-04-01",
        ends="2020-04-03",
        items=[tools["stove"]],
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)],
    )["reservation_id"]
    soon = assistant.create_reservation(event="Fall Camp", starts="2099-10-02", ends="2099-10-04", items=[tools["t1"]])[
        "reservation_id"
    ]
    assistant.check_out(tools["t1"], reservation_id=soon)
    assistant.check_out(tools["stove"], reservation_id=old)
    assistant.check_out(tools["t2"], reservation_id=old)
    assistant.send_home_with(tools["t2"], "Smith")

    listed = assistant.list_reservations(upcoming_only=False)["reservations"]
    assert [(r["out"], r.get("at_home")) for r in listed] == [(2, None), (1, 0)]
    assistant.check_in(tools["stove"])
    assert assistant.list_reservations(upcoming_only=False)["reservations"][0]["out"] == 1
    assistant.send_home_with(tools["t1"], "Jones")
    soon_row = assistant.list_reservations()["reservations"][0]
    assert (soon_row["out"], soon_row["at_home"]) == (0, 1)


def test_the_out_count_is_what_the_reservation_counts_as_not_returned(tools, pool_id):
    made = assistant.create_reservation(
        event="Last spring",
        starts="2020-04-01",
        ends="2020-04-03",
        items=[tools["t1"]],
        generics=[assistant.GenericLine(item_id=pool_id, quantity=6)],
    )["reservation_id"]
    assistant.check_out(tools["stove"], reservation_id=made)
    assistant.check_out(tools["t1"], reservation_id=made)
    assistant.check_out(pool_id, count=5, reservation_id=made)
    assistant.send_home_with(pool_id, "Smith", 2)
    assistant.mark_missing(tools["t1"])

    out = assistant.get_reservation(made)
    listed = assistant.list_reservations(upcoming_only=False)["reservations"][0]["out"]
    assert listed == len(out["not_returned"]) + sum(g["out"] for g in out["generic_out"]) == 6


def test_an_upcoming_reservation_counts_named_gear_at_home_under_another_event(tools):
    made = assistant.create_reservation(
        event="Fall Camp", starts="2099-10-02", ends="2099-10-04", items=[tools["stove"]]
    )
    soon = made["reservation_id"]
    assistant.check_out(tools["stove"], event="Summer camp")
    assistant.send_home_with(tools["stove"], "Smith")
    row = next(r for r in assistant.list_reservations()["reservations"] if r["reservation_id"] == soon)
    assert (row["out"], row["at_home"]) == (0, 1)


def test_a_reservation_that_ends_before_it_starts_is_refused(tools):
    with pytest.raises(BadRequest):
        assistant.create_reservation(event="Backwards", starts="2099-10-04", ends="2099-10-02")


def test_a_blank_name_is_refused_on_an_edit_as_on_a_new_reservation(db_path, tools):
    made = assistant.create_reservation(**FALL)["reservation_id"]
    with pytest.raises(BadRequest, match="say what the event is called"):
        assistant.update_reservation(made, event="  ")
    assert entity(db_path, "reservation", made)["event"] == "Fall Camp"
    with pytest.raises(BadRequest, match="say what the event is called"):
        assistant.create_reservation(event="  ", starts=FALL["starts"], ends=FALL["ends"])


def test_a_quantity_and_a_named_item_are_not_interchangeable(tools):
    made = assistant.create_reservation(**FALL)["reservation_id"]
    with pytest.raises(BadRequest):
        assistant.add_to_reservation(made, tools["stove"], quantity=2)
    with pytest.raises(BadRequest):
        assistant.add_to_reservation(made, tools["tents"])
    with pytest.raises(NotFound):
        assistant.remove_from_reservation(made, tools["stove"])


# --- admin tools (FR-MCP-10) ------------------------------------------------------------------


def test_admin_tools_refuse_a_user_the_same_way_the_app_does(tools):
    with pytest.raises(Forbidden) as exc:
        assistant.list_users()
    assert exc.value.message == "Admins only"
    with pytest.raises(Forbidden):
        assistant.get_mail()
    with pytest.raises(Forbidden):
        assistant.update_user(ALICE, accounts.UserEdit(name="Not Alice"))
    with pytest.raises(Forbidden):
        assistant.list_calendar_feeds()
    with pytest.raises(Forbidden):
        assistant.add_calendar_feed("https://example.org/feed.ics")
    with pytest.raises(Forbidden):
        assistant.refresh_calendar_feeds()
    with pytest.raises(Forbidden):
        assistant.get_backups()
    with pytest.raises(Forbidden):
        assistant.set_backups(stale_hours=48)
    with pytest.raises(Forbidden):
        assistant.clear_mail()
    with pytest.raises(Forbidden):
        assistant.add_location("Trailer")
    with pytest.raises(Forbidden):
        assistant.delete_location(tools["warm"])
    with pytest.raises(Forbidden):
        assistant.print_codes()
    with pytest.raises(Forbidden):
        assistant.preview_csv_import("id,kind,name\n")
    with pytest.raises(Forbidden):
        assistant.apply_csv_import("id,kind,name\n")

    # Group settings are an event the sync layer itself gates for `setting` (sync._check_entity_rules),
    # so this one is refused with the app's own rejection reason rather than "Admins only".
    with pytest.raises(BadRequest) as settings_exc:
        assistant.set_group(assistant.GroupFields(name="10th Richmond"))
    assert settings_exc.value.message == "settings are changed by an Admin"


def test_a_user_can_see_their_own_devices_but_not_anyone_elses(tools):
    assert assistant.list_devices(ALICE) == {"devices": []}
    with pytest.raises(Forbidden):
        assistant.list_devices("01ZZZZZZZZZZZZZZZZZZZZZZZZ")


def test_an_admin_sees_and_ends_a_sign_in_lock(admin_tools, db_path):
    """FR-USR-29, through the assistant (FR-MCP-10)."""
    bea_id = assistant.invite_user("Bea", "bea@example.org", "user")["user_id"]
    with open_db(db_path) as conn:
        for _ in range(5):
            with pytest.raises(ApiError):
                accounts.sign_in(conn, accounts.SignIn(email="bea@example.org", password="wrong guess", device_id="p"))
    listed = {u["user_id"]: u for u in assistant.list_users()["users"]}
    assert listed[bea_id]["locked_until"] is not None

    assert assistant.unlock_user(bea_id)["user"]["user_id"] == bea_id
    listed = {u["user_id"]: u for u in assistant.list_users()["users"]}
    assert listed[bea_id]["locked_until"] is None


def test_a_user_cannot_unlock_through_the_assistant(tools, admin_id):
    with pytest.raises(Forbidden):
        assistant.unlock_user(admin_id)


def test_an_admin_invites_promotes_and_deactivates_people(admin_tools, admin_id):
    invited = assistant.invite_user("Bea", "bea@example.org", "user")
    assert invited["token"]
    assert invited["link"] is None  # no site address is set yet (FR-USR-12)
    assert "site address" in invited["note"]
    assert invited["emailed"] is False

    listed = {u["email"]: u for u in assistant.list_users()["users"]}
    assert "bea@example.org" in listed
    bea_id = listed["bea@example.org"]["user_id"]
    assert listed["bea@example.org"]["role"] == "user"

    promoted = assistant.set_user_role(bea_id, "admin")
    assert promoted["user"]["role"] == "admin"

    reset = assistant.reset_link(bea_id)
    assert reset["token"] and reset["token"] != invited["token"]

    deactivated = assistant.set_user_active(bea_id, False)
    assert deactivated["user"]["active"] is False
    reactivated = assistant.set_user_active(bea_id, True)
    assert reactivated["user"]["active"] is True

    # The last Admin cannot be deactivated or demoted (FR-USR-03): it holds once Bea is a User again.
    assistant.set_user_role(bea_id, "user")
    with pytest.raises(Conflict):
        assistant.set_user_active(admin_id, False)
    with pytest.raises(Conflict):
        assistant.set_user_role(admin_id, "user")


def test_an_admin_fixes_a_name_and_an_email(admin_tools, admin_id):
    assistant.invite_user("Bea", "bea@example.org", "user")
    listed = {u["email"]: u for u in assistant.list_users()["users"]}
    bea_id = listed["bea@example.org"]["user_id"]

    fixed = assistant.update_user(bea_id, accounts.UserEdit(name="Beatrice", email="beatrice@example.org"))
    assert fixed["user"]["name"] == "Beatrice"
    assert fixed["user"]["email"] == "beatrice@example.org"

    with pytest.raises(Conflict, match="email"):
        assistant.update_user(bea_id, accounts.UserEdit(email="alex@example.org"))
    with pytest.raises(BadRequest, match="say what to change"):
        assistant.update_user(bea_id, accounts.UserEdit())


def test_devices_are_listed_and_revoked_for_self_or_by_an_admin(admin_tools, admin_id):
    devices = assistant.list_devices(admin_id)["devices"]
    assert [d["device_id"] for d in devices] == ["mcp-01CCCCCCCCCCCCCCCCCCCCCCCC"]

    # Revoking the token making the call is "sign out instead" (accounts.revoke_device's own rule).
    with pytest.raises(Conflict):
        assistant.revoke_device(admin_id, "mcp-01CCCCCCCCCCCCCCCCCCCCCCCC")


def test_devices_say_what_they_are_and_which_version_they_run(admin_tools, admin_id, db_path):
    """FR-MCP-58, FR-MCP-59."""
    with open_db(db_path) as conn:
        accounts._open_session(
            conn, admin_id, "phone-a", events.now_ms(), accounts.Client("web abc1234", "Safari on iPhone")
        )
    [phone] = [d for d in assistant.list_devices(admin_id)["devices"] if d["device_id"] == "phone-a"]
    assert (phone["label"], phone["client_version"]) == ("Safari on iPhone", "web abc1234")
    assert phone["last_seen_at"] == phone["created_at"]

    assert [(v["client_version"], v["devices"]) for v in assistant.client_versions()["versions"]] == [
        ("web abc1234", 1)
    ]


def test_client_versions_are_admin_only(tools):
    with pytest.raises(Forbidden):
        assistant.client_versions()


def test_an_admin_creates_lists_and_revokes_a_join_link(admin_tools, admin_id):
    made = assistant.create_join_link()
    assert made["token"]
    assert made["url"] is None  # no site address is set yet (FR-USR-19), the same as invite_user
    assert "site address" in made["note"]

    listed = assistant.list_join_links()["links"]
    assert [line["id"] for line in listed] == [made["id"]]
    assert listed[0]["created_by"] == admin_id
    assert "token" not in listed[0]

    assistant.set_group(assistant.GroupFields(code_url="https://example.org/gear"))
    built = assistant.create_join_link(expiry_days=1)
    assert built["url"] == f"https://example.org/gear/join?link={built['token']}"
    assert built["qr_svg"].startswith("<?xml")

    revoked = assistant.revoke_join_link(made["id"])
    assert [line["id"] for line in revoked["links"]] == [built["id"]]


def test_an_admin_labels_a_join_link_and_renames_it(admin_tools):
    made = assistant.create_join_link(label="Beaver leaders")
    assert made["label"] == "Beaver leaders"
    assert [line["label"] for line in assistant.list_join_links()["links"]] == ["Beaver leaders"]

    renamed = assistant.rename_join_link(made["id"], "Cub leaders")
    assert [line["label"] for line in renamed["links"]] == ["Cub leaders"]

    assert [line["label"] for line in assistant.rename_join_link(made["id"])["links"]] == [""]


def test_renaming_a_join_link_that_is_not_there_is_not_found(admin_tools):
    with pytest.raises(NotFound):
        assistant.rename_join_link("nope", "Cub leaders")


def test_a_join_link_can_be_created_with_no_expiry(admin_tools):
    made = assistant.create_join_link(expiry_days=None)
    assert made["expires_at"] is None
    listed = assistant.list_join_links()["links"]
    assert listed[0]["expires_at"] is None


def test_join_links_are_admin_only(tools):
    with pytest.raises(Forbidden):
        assistant.create_join_link()
    with pytest.raises(Forbidden):
        assistant.list_join_links()
    with pytest.raises(Forbidden):
        assistant.revoke_join_link("nope")
    with pytest.raises(Forbidden):
        assistant.rename_join_link("nope", "Cubs")


class _Mailbox:
    """Every message a local SMTP server accepted, for send_test_mail to be exercised for real."""

    def __init__(self) -> None:
        self.messages: list[email.message.Message] = []
        self.port = 0

    async def handle_DATA(self, _server, _session, envelope) -> str:  # noqa: N802 (aiosmtpd's name)
        self.messages.append(email.message_from_bytes(envelope.content))
        return "250 OK"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def smtp():
    """A real SMTP server on localhost. Plain, since TLS on localhost tests the certificate store, not us."""
    box = _Mailbox()
    controller = Controller(box, hostname="127.0.0.1", port=_free_port(), auth_require_tls=False)
    controller.start()
    box.port = controller.port
    try:
        yield box
    finally:
        controller.stop()


def test_an_admin_sets_up_mail_and_sends_a_test(admin_tools, smtp):
    assert assistant.get_mail() == {"mail": None}

    saved = assistant.set_mail(host="127.0.0.1", from_address="gear@example.org", port=smtp.port, encryption="none")
    assert saved["mail"]["host"] == "127.0.0.1"
    assert saved["mail"]["has_password"] is False

    sent = assistant.send_test_mail()
    assert sent["sent_to"] == "alex@example.org"
    assert smtp.messages[0]["To"] == "alex@example.org"


def test_an_admin_changes_group_settings(admin_tools):
    assert assistant.get_group() == {
        "name": "",
        "code_url": "",
        "contact": "",
        "overdue_days": None,
        "iphone_app_url": "",
    }

    saved = assistant.set_group(
        assistant.GroupFields(name="10th Richmond", code_url="https://example.org/gear", contact="qm@example.org")
    )
    assert saved == {
        "name": "10th Richmond",
        "code_url": "https://example.org/gear",
        "contact": "qm@example.org",
        "overdue_days": None,
        "iphone_app_url": "",
    }

    changed = assistant.set_group(assistant.GroupFields(overdue_days=14))
    assert changed["overdue_days"] == 14
    assert changed["name"] == "10th Richmond"  # untouched

    linked = assistant.set_group(assistant.GroupFields(iphone_app_url="https://apps.example.com/app/id1"))
    assert linked["iphone_app_url"] == "https://apps.example.com/app/id1"
    with pytest.raises(pydantic.ValidationError, match="must be an https:// address"):
        assistant.GroupFields(iphone_app_url="http://apps.example.com/app/id1")
    # What get_group says for no link, set_group takes back.
    cleared = assistant.set_group(assistant.GroupFields(iphone_app_url=""))
    assert cleared["iphone_app_url"] == ""
    # Trimmed first, as the other text fields are; blank is no link.
    spaced = assistant.set_group(assistant.GroupFields(iphone_app_url=" https://apps.example.com/x "))
    assert spaced["iphone_app_url"] == "https://apps.example.com/x"
    assert assistant.set_group(assistant.GroupFields(iphone_app_url=" "))["iphone_app_url"] == ""


def test_an_admin_manages_calendar_feeds(admin_tools):
    assert assistant.list_calendar_feeds() == {"feeds": []}

    # Port 1 refuses the connection right away, so the feed's own fetch failure is exercised
    # without a real ICS server (calendars.py already covers a successful fetch).
    added = assistant.add_calendar_feed("https://127.0.0.1:1/feed.ics", label="Troop")
    feed = added["feed"]
    assert feed["label"] == "Troop"
    assert feed["url_redacted"] == "https://127.0.0.1:1/feed.ics"
    assert feed["last_error"]

    assert assistant.list_calendar_feeds() == {"feeds": [feed]}

    removed = assistant.remove_calendar_feed(feed["id"])
    assert removed == {"feed_id": feed["id"], "deleted": True}
    assert assistant.list_calendar_feeds() == {"feeds": []}

    with pytest.raises(NotFound):
        assistant.remove_calendar_feed(feed["id"])


def test_an_invite_link_is_built_from_the_group_site_address_once_it_is_set(admin_tools):
    assistant.set_group(assistant.GroupFields(code_url="https://example.org/gear"))
    invited = assistant.invite_user("Bea", "bea@example.org")
    assert invited["link"] == f"https://example.org/gear/join?token={invited['token']}"
    assert "note" not in invited


def test_an_admin_manages_locations_and_categories(db_path, admin_tools):
    added = assistant.add_location("Trailer")
    assert added["name"] == "Trailer"
    renamed = assistant.rename_location(added["location_id"], "Trailer 2")
    assert renamed["name"] == "Trailer 2"
    assert entity(db_path, "location", added["location_id"])["name"] == "Trailer 2"

    added_cat = assistant.add_category("Stoves")
    renamed_cat = assistant.rename_category(added_cat["category_id"], "Camp stoves")
    assert renamed_cat["name"] == "Camp stoves"

    with pytest.raises(NotFound):
        assistant.rename_location("nope", "Somewhere")
    with pytest.raises(NotFound):
        assistant.delete_category("nope")

    deleted = assistant.delete_location(added["location_id"])
    assert deleted == {"location_id": added["location_id"], "deleted": True}
    assert added["location_id"] not in [loc["location_id"] for loc in assistant.list_locations()["locations"]]


def test_deleting_a_location_still_in_use_is_blocked_and_names_what_uses_it(admin_tools):
    with pytest.raises(Conflict) as exc:
        assistant.delete_location(admin_tools["warm"])
    assert "Camp stove" in exc.value.message


def test_deleting_a_category_in_use_names_the_items_it_came_off(admin_tools):
    deleted = assistant.delete_category(admin_tools["tents_cat"])
    assert deleted["removed_from"] == ["4-person tent"]
    assert admin_tools["tents_cat"] not in [c["category_id"] for c in assistant.list_categories()["categories"]]
    with pytest.raises(NotFound):
        assistant.delete_category(admin_tools["tents_cat"])
    with pytest.raises(NotFound):
        assistant.rename_category(admin_tools["tents_cat"], "Shelters")
    with pytest.raises(NotFound):
        assistant.create_item("Tarp", category_ids=[admin_tools["tents_cat"]])


def test_print_codes_needs_the_group_set_up_first(admin_tools):
    with pytest.raises(Conflict):
        assistant.print_codes()

    assistant.set_group(
        assistant.GroupFields(name="10th Richmond", code_url="https://example.org/gear", contact="qm@example.org")
    )
    made = assistant.print_codes()
    assert len(made["codes"]) == 32  # one sheet, the default
    assert made["pdf_base64"]

    with pytest.raises(BadRequest):
        assistant.print_codes(sheets=11)


def test_print_codes_cards_make_twelve_to_a_sheet(admin_tools):
    assistant.set_group(
        assistant.GroupFields(name="10th Richmond", code_url="https://example.org/gear", contact="qm@example.org")
    )
    assert len(assistant.print_codes(layout="cards")["codes"]) == 12
    with pytest.raises(BadRequest):
        assistant.print_codes(layout="round")  # ty: ignore[invalid-argument-type]


def test_csv_export_is_open_to_a_user_but_import_is_admin_only(db_path, who, admin, inventory):
    with assistant.acting_as(who, db_path):
        exported = assistant.export_csv()["csv"]
        assert "Camp stove" in exported
        with pytest.raises(Forbidden):
            assistant.preview_csv_import("id,kind,name\n,single,New tent\n")

    with assistant.acting_as(admin, db_path):
        preview = assistant.preview_csv_import("id,kind,name\n,single,New tent\n")
        assert preview["adds"] == 1
        applied = assistant.apply_csv_import("id,kind,name\n,single,New tent\n")
        assert applied["added"] == 1
        assert "New tent" in assistant.export_csv()["csv"]


def test_anyone_adds_a_category_and_a_repeat_name_returns_the_first(tools):
    first = assistant.add_category("Stoves")
    again = assistant.add_category(" stoves ")
    assert again == first
    with pytest.raises(Forbidden):
        assistant.rename_category(first["category_id"], "Burners")


def test_a_category_name_with_a_semicolon_is_refused(admin_tools):
    with pytest.raises(BadRequest, match="semicolon"):
        assistant.add_category("Pots; pans")
    with pytest.raises(BadRequest, match="semicolon"):
        assistant.rename_category(admin_tools["tents_cat"], "Tents; shelters")
    names = [c["name"] for c in assistant.list_categories()["categories"]]
    assert "Pots; pans" not in names and "Tents; shelters" not in names


# --- pools (FR-INV-34 to FR-INV-36, FR-OUT-22 to FR-OUT-24, FR-MCP-08) -----------------------------


@pytest.fixture
def pool_id(db_path, tools) -> str:
    """A pool of tent pegs, 20 on the shelf, alongside the rest of the inventory fixture."""
    with open_db(db_path) as conn:
        return _new(conn, "item", {"name": "Tent pegs", "generic": True, "pool": True, "quantity": 20})


def test_creating_a_pool_implies_generic_and_needs_a_quantity(db_path, tools):
    made = assistant.create_item("Bowls", pool=True, quantity=12)
    assert made["generic"] is True and made["pool"] is True
    stored = entity(db_path, "item", made["item_id"])
    assert stored["pool"] is True and stored["generic"] is True and stored["quantity"] == 12

    with pytest.raises(BadRequest):
        assistant.create_item("Cups", pool=True)  # no quantity
    with pytest.raises(BadRequest):
        assistant.create_item("Plates", quantity=5)  # quantity without pool


def test_a_pools_page_reports_owned_in_and_out_by_holder(tools, pool_id):
    got = assistant.get_item(pool_id)
    assert got["pool"] is True
    assert got["owned"] == 20 and got["in"] == 20 and got["out"] == []
    assert "units" not in got and "code" not in got

    assistant.check_out(pool_id, count=6, event="Fall Camp")
    got = assistant.get_item(pool_id)
    assert got["owned"] == 20 and got["in"] == 14
    assert got["out"] == [{"holder_id": ALICE, "holder": "Alice", "count": 6}]


def test_a_pools_history_carries_checkouts_and_recounts(tools, pool_id):
    assistant.check_out(pool_id, count=10, event="Fall Camp")
    assistant.recount(pool_id, count=28, reason="shelf count")

    history = assistant.get_item(pool_id)["history"]
    assert [h["type"] for h in history] == ["recounted", "checked_out"]
    assert history[0]["count"] == 28 and history[0]["reason"] == "shelf count"
    assert history[1]["count"] == 10 and history[1]["event"] == "Fall Camp"


def test_search_marks_a_pool_row_and_carries_its_counts(tools, pool_id):
    assistant.check_out(pool_id, count=6)
    rows = {r["name"]: r for r in assistant.search_items()["rows"]}
    assert rows["Tent pegs"]["kind"] == "pool"
    assert rows["Tent pegs"]["owned"] == 20
    assert rows["Tent pegs"]["in"] == 14
    assert rows["Tent pegs"]["out"] == [{"holder_id": ALICE, "holder": "Alice", "count": 6}]


def test_check_out_and_in_a_pool_move_by_count(tools, pool_id):
    with pytest.raises(BadRequest):
        assistant.check_out(pool_id)  # a pool moves by count
    with pytest.raises(BadRequest):
        assistant.check_out(tools["stove"], count=1)  # count is only for a pool
    with pytest.raises(BadRequest):
        assistant.check_in(tools["stove"], count=1)

    out = assistant.check_out(pool_id, count=6, event="Fall Camp")
    assert out == {"item_id": pool_id, "event": "Fall Camp", "count": 6}

    back = assistant.check_in(pool_id, count=2)
    assert back == {"item_id": pool_id, "count": 2}
    left = assistant.get_item(pool_id)
    assert left["in"] == 16 and left["out"] == [{"holder_id": ALICE, "holder": "Alice", "count": 4}]

    # Left off, it defaults to what is still out (FR-OUT-23).
    rest = assistant.check_in(pool_id)
    assert rest == {"item_id": pool_id, "count": 4}
    assert assistant.get_item(pool_id)["out"] == []

    with pytest.raises(BadRequest):
        assistant.check_in(pool_id)  # nothing left out


def test_checking_in_more_of_a_pool_than_you_have_out_is_refused(tools, pool_id):
    assistant.check_out(pool_id, count=6)
    with pytest.raises(BadRequest, match="only 6 out"):
        assistant.check_in(pool_id, count=50)
    back = assistant.check_in(pool_id, count=6)
    assert back == {"item_id": pool_id, "count": 6}


def test_recount_sets_what_is_on_the_shelf_and_leaves_what_is_out(tools, pool_id):
    assistant.check_out(pool_id, count=5)
    result = assistant.recount(pool_id, count=3, reason="shelf count")
    assert result == {"item_id": pool_id, "in": 3, "owned": 8}

    with pytest.raises(BadRequest):
        assistant.recount(tools["stove"], count=1, reason="why not")
    assistant.recount(pool_id, count=4)
    assistant.recount(pool_id, count=5, reason="   ")
    recounts = [h for h in assistant.get_item(pool_id)["history"] if h["type"] == "recounted"]
    assert [h["count"] for h in recounts] == [5, 4, 3]
    assert "reason" not in recounts[0] and "reason" not in recounts[1]
    assert recounts[2]["reason"] == "shelf count"


def test_mark_pool_missing_takes_a_count_off_the_holder_and_keeps_it_owned(tools, pool_id):
    assistant.check_out(pool_id, count=12)
    assistant.check_in(pool_id, count=11)
    result = assistant.mark_pool_missing(pool_id, count=1)
    assert result == {"item_id": pool_id, "in": 19, "missing": 1, "owned": 20}
    got = assistant.get_item(pool_id)
    assert got["out"] == [] and got["missing"] == 1 and got["owned"] == 20
    assert assistant.whats_out()["holders"] == []
    row = next(r for r in assistant.search_items(status="missing")["rows"] if r["name"] == "Tent pegs")
    assert row["missing"] == 1
    assert [h["type"] for h in got["history"]][:1] == ["pool_missing"]
    assert got["history"][0]["count"] == 1


def test_mark_pool_missing_refuses_what_the_holder_does_not_have(tools, pool_id, bob):
    with pytest.raises(BadRequest, match="you have none"):
        assistant.mark_pool_missing(pool_id, count=1)
    assistant.check_out(pool_id, count=3)
    with pytest.raises(BadRequest, match="only 3 out"):
        assistant.mark_pool_missing(pool_id, count=4)
    with pytest.raises(BadRequest, match="Bob has none"):
        assistant.mark_pool_missing(pool_id, count=1, holder_id=BOB)
    with pytest.raises(BadRequest, match="a stack marks a count missing"):
        assistant.mark_pool_missing(tools["stove"], count=1)
    with pytest.raises(BadRequest, match="say whose share"):
        assistant.mark_pool_missing(pool_id, count=1, cleaner="  ")


def test_mark_pool_missing_for_another_holder(db_path, tools, pool_id, bob):
    with open_db(db_path) as conn:
        events.append_server(
            conn, BOB, "item", pool_id, "checked_out", {"holder_id": BOB, "event": None, "count": 5}, now=long_ago()
        )
    result = assistant.mark_pool_missing(pool_id, count=2, holder_id=BOB)
    assert result["missing"] == 2
    assert assistant.get_item(pool_id)["out"] == [{"holder_id": BOB, "holder": "Bob", "count": 3}]


def test_mark_pool_found_puts_a_missing_count_back_in(tools, pool_id):
    assistant.check_out(pool_id, count=4)
    assistant.mark_pool_missing(pool_id, count=3)
    with pytest.raises(BadRequest, match="only 3 are missing"):
        assistant.mark_pool_found(pool_id, count=4)
    result = assistant.mark_pool_found(pool_id, count=2)
    assert result == {"item_id": pool_id, "in": 18, "missing": 1, "owned": 20}
    assistant.mark_pool_found(pool_id, count=1)
    with pytest.raises(BadRequest, match="none of this is missing"):
        assistant.mark_pool_found(pool_id, count=1)
    with pytest.raises(BadRequest, match="only a pool"):
        assistant.mark_pool_found(tools["stove"], count=1)
    assert "missing" not in assistant.get_item(pool_id)


def test_write_off_pool_drops_missing_gear_from_owned(tools, pool_id):
    assistant.check_out(pool_id, count=4)
    with pytest.raises(BadRequest, match="none of this is missing"):
        assistant.write_off_pool(pool_id, count=1)
    assistant.mark_pool_missing(pool_id, count=3)
    with pytest.raises(BadRequest, match="only 3 are missing"):
        assistant.write_off_pool(pool_id, count=4)
    with pytest.raises(BadRequest, match="only a pool"):
        assistant.write_off_pool(tools["stove"], count=1)
    result = assistant.write_off_pool(pool_id, count=2, reason="left at camp")
    assert result == {"item_id": pool_id, "in": 16, "missing": 1, "owned": 18}
    assistant.write_off_pool(pool_id, count=1)
    got = assistant.get_item(pool_id)
    assert got["owned"] == 17 and "missing" not in got
    written = [h for h in got["history"] if h["type"] == "pool_written_off"]
    assert [h["count"] for h in written] == [1, 2]
    assert written[1]["reason"] == "left at camp" and "reason" not in written[0]


def test_a_recount_with_a_missing_count_owns_the_recount_plus_out_plus_missing(tools, pool_id):
    assistant.check_out(pool_id, count=5)
    assistant.mark_pool_missing(pool_id, count=2)
    assert assistant.recount(pool_id, count=10) == {"item_id": pool_id, "in": 10, "owned": 15}
    assert assistant.get_item(pool_id)["owned"] == 15


def test_a_reservation_records_who_created_it_and_when(tools):
    made = assistant.create_reservation(**FALL)["reservation_id"]
    got = assistant.get_reservation(made)
    assert got["created_by"] == "Alice"
    assert got["added_at"] is not None

    listed = assistant.list_reservations()["reservations"][0]
    assert listed["created_by"] == "Alice"
    assert listed["added_at"] == got["added_at"]


def test_assign_code_binds_a_printed_code_to_a_unit(db_path, tools):
    with pytest.raises(BadRequest):
        assistant.assign_code("not a code", tools["stove"])
    with pytest.raises(NotFound):
        assistant.assign_code("ABCDEFGH23", tools["stove"])

    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())

    with pytest.raises(BadRequest):
        assistant.assign_code("ABCDEFGH23", tools["tents"])  # a generic takes no code
    assert assistant.assign_code("ABCDEFGH23", tools["stove"]) == {"item_id": tools["stove"], "code": "ABCDEFGH23"}
    assert entity(db_path, "code", "ABCDEFGH23")["item_id"] == tools["stove"]

    with pytest.raises(Conflict):
        assistant.assign_code("ABCDEFGH23", tools["stove"])


def test_assign_code_refuses_a_second_code_unless_asked(db_path, tools):
    """A second code is usually a mistake (FR-TAG-21); `another` is the deliberate case (FR-TAG-20)."""
    with open_db(db_path) as conn:
        for code in ("ABCDEFGH23", "BCDEFGHJ34"):
            events.append_server(conn, ALICE, "code", code, "created", {}, now=long_ago())
    assistant.assign_code("ABCDEFGH23", tools["stove"])

    with pytest.raises(Conflict, match="another=true"):
        assistant.assign_code("BCDEFGHJ34", tools["stove"])
    assert entity(db_path, "code", "BCDEFGHJ34").get("item_id") is None

    assistant.assign_code("BCDEFGHJ34", tools["stove"], another=True)
    got = assistant.get_item(tools["stove"])
    assert got["codes"] == ["BCDEFGHJ34", "ABCDEFGH23"]
    assert got["code"] == "BCDEFGHJ34"


def test_unassign_code_can_release_an_older_code(db_path, tools):
    with open_db(db_path) as conn:
        for code in ("ABCDEFGH23", "BCDEFGHJ34"):
            events.append_server(conn, ALICE, "code", code, "created", {}, now=long_ago())
    assistant.assign_code("ABCDEFGH23", tools["stove"])
    assistant.assign_code("BCDEFGHJ34", tools["stove"], another=True)

    with pytest.raises(BadRequest, match="not on this item"):
        assistant.unassign_code(tools["stove"], code="CDEFGHJK45")
    assert assistant.unassign_code(tools["stove"], code="ABCDEFGH23") == {
        "item_id": tools["stove"],
        "code": "ABCDEFGH23",
    }
    assert entity(db_path, "code", "ABCDEFGH23")["item_id"] is None
    assert entity(db_path, "code", "BCDEFGHJ34")["item_id"] == tools["stove"]


def test_assign_code_can_bind_to_a_pools_container(db_path, tools, pool_id):
    """A pool takes a code on the container, not a labelled unit (FR-TAG-15)."""
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())

    assert assistant.assign_code("ABCDEFGH23", pool_id) == {"item_id": pool_id, "code": "ABCDEFGH23"}
    assert assistant.get_item(pool_id)["code"] == "ABCDEFGH23"


def test_retire_item_and_bring_it_back(db_path, tools):
    assert assistant.retire_item(tools["stove"]) == {"item_id": tools["stove"], "retired": True}
    assert entity(db_path, "item", tools["stove"])["retired"] is True
    assert assistant.retire_item(tools["stove"])["already"] is True
    assert assistant.retire_item(tools["stove"], retired=False) == {"item_id": tools["stove"], "retired": False}
    assert entity(db_path, "item", tools["stove"])["retired"] is False


def test_retire_generic_needs_its_units_retired_first(db_path, tools):
    with pytest.raises(BadRequest):
        assistant.retire_item(tools["tents"])
    for key in ("t1", "t2", "t3"):
        assistant.retire_item(tools[key])
    assert assistant.retire_item(tools["tents"])["retired"] is True


def test_retired_gear_is_not_reshaped(db_path, tools):
    with open_db(db_path) as conn:
        spare = _new(conn, "item", {"name": "Spare tent", "generic": True})
        lamp = _new(conn, "item", {"name": "Lamp"})
    assistant.retire_item(tools["stove"])
    assistant.retire_item(tools["t1"])
    attempts = [
        lambda: assistant.mark_missing(tools["stove"]),
        lambda: assistant.make_pool(tools["stove"], 2),
        lambda: assistant.group_items(tools["stove"], tools["tents"], "4"),
        lambda: assistant.move_unit(tools["t1"], spare),
    ]
    for attempt in attempts:
        with pytest.raises(BadRequest, match="retired"):
            attempt()

    assert assistant.move_unit(tools["t1"], tools["tents"])["already"] is True
    with pytest.raises(BadRequest, match="other item is retired"):
        assistant.group_items(lamp, tools["stove"], "2")

    assistant.retire_item(spare)
    with pytest.raises(BadRequest, match="retired"):
        assistant.make_single(spare)
    with pytest.raises(BadRequest, match="generic is retired"):
        assistant.add_unit(spare)
    with pytest.raises(BadRequest, match="generic is retired"):
        assistant.move_unit(tools["t2"], spare)


def test_nothing_joins_a_retired_generic_through_a_live_unit(db_path, tools):
    for key in ("t1", "t2", "t3", "tents"):
        assistant.retire_item(tools[key])
    assistant.retire_item(tools["t2"], retired=False)
    with pytest.raises(BadRequest, match="generic is retired"):
        assistant.group_items(tools["stove"], tools["t2"], "4")


def test_found_reports_are_listed_until_resolved(db_path, tools):
    assert assistant.list_found_reports() == {"reports": []}
    with open_db(db_path) as conn:
        report = {"code": "ABCDEFGH23", "item_id": tools["stove"], "note": "By the gate", "contact": "555-0100"}
        events.append_server(conn, "public", "found_report", "01REPORT00000000000000000A", "created", report)

    listed = assistant.list_found_reports()["reports"]
    assert len(listed) == 1
    assert listed[0]["report_id"] == "01REPORT00000000000000000A"
    assert listed[0]["item"] == "Camp stove"
    assert listed[0]["note"] == "By the gate"

    resolved = assistant.resolve_found_report("01REPORT00000000000000000A")
    assert resolved == {"report_id": "01REPORT00000000000000000A", "resolved": True}
    assert assistant.list_found_reports() == {"reports": []}
    assert assistant.resolve_found_report("01REPORT00000000000000000A")["already"] is True
    with pytest.raises(NotFound):
        assistant.resolve_found_report("nope")


def test_notification_categories_round_trip(admin_tools):
    before = assistant.get_notifications()
    assert before["categories"] == {"found": False, "repair": False, "joined": False}
    assert before["mail_configured"] is False

    saved = assistant.set_notifications(notify.Preferences(found=True, repair=False, joined=True))
    assert saved["categories"] == {"found": True, "repair": False, "joined": True}
    assert assistant.get_notifications()["categories"] == saved["categories"]


def test_link_out_to_reservation_corrects_the_movement_and_adds_the_item(db_path, tools):
    stove = tools["stove"]
    rid = assistant.create_reservation(**FALL)["reservation_id"]
    with pytest.raises(BadRequest):
        assistant.link_out_to_reservation(rid, stove)  # not out yet

    assistant.check_out(stove, event="camp")
    linked = assistant.link_out_to_reservation(rid, stove)
    assert linked == {"reservation_id": rid, "item_id": stove, "corrected": True}

    item = entity(db_path, "item", stove)
    assert item["movement"]["event"] == FALL["event"]
    assert item["movement"]["reservation_id"] == rid
    assert stove in entity(db_path, "reservation", rid)["items"]

    assert assistant.link_out_to_reservation(rid, stove)["corrected"] is False


def _out_unplanned(db_path, item_id, event, count=None):
    """Gear out under an event name with no reservation, as an older app build records it."""
    payload = {"holder_id": ALICE, "event": event, "reservation_id": None}
    if count is not None:
        payload["count"] = count
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "item", item_id, "checked_out", payload, now=long_ago())


def test_link_out_to_reservation_takes_a_pools_counts_under_that_event(db_path, tools, pool_id):
    rid = assistant.create_reservation(**FALL)["reservation_id"]
    _out_unplanned(db_path, pool_id, FALL["event"], 4)
    _out_unplanned(db_path, pool_id, "Meeting", 2)

    assert assistant.link_out_to_reservation(rid, pool_id)["corrected"] is True

    assert entity(db_path, "reservation", rid)["generics"] == [{"item_id": pool_id, "quantity": 4}]
    assert entity(db_path, "item", pool_id)["pool_reservations"] == {rid: 4}
    rows = [row for holder in assistant.whats_out()["holders"] for row in holder["items"]]
    assert sorted((r["event"], r["count"]) for r in rows if r["item_id"] == pool_id) == [
        (FALL["event"], 4),
        ("Meeting", 2),
    ]
    with pytest.raises(BadRequest):
        assistant.link_out_to_reservation(rid, pool_id)


def test_link_out_to_reservation_leaves_a_pools_counts_out_after_the_event(db_path, tools, pool_id):
    rid = assistant.create_reservation(event="Fall Camp", starts="2020-10-02", ends="2020-10-04")["reservation_id"]
    _out_unplanned(db_path, pool_id, "Fall Camp", 4)

    with pytest.raises(BadRequest, match="after the event ended"):
        assistant.link_out_to_reservation(rid, pool_id)

    assert not entity(db_path, "reservation", rid).get("generics")


def test_link_out_to_reservation_refuses_an_item_out_under_another_event_after_the_event(db_path, tools):
    rid = assistant.create_reservation(event="Fall Camp", starts="2020-10-02", ends="2020-10-04")["reservation_id"]
    _out_unplanned(db_path, tools["stove"], "Meeting")

    with pytest.raises(BadRequest, match="after the event ended"):
        assistant.link_out_to_reservation(rid, tools["stove"])


def test_link_out_to_reservation_refuses_an_item_under_the_events_own_name_after_the_event(db_path, tools):
    rid = assistant.create_reservation(event="Fall Camp", starts="2020-10-02", ends="2020-10-04")["reservation_id"]
    _out_unplanned(db_path, tools["stove"], "Fall Camp")

    with pytest.raises(BadRequest, match="after the event ended"):
        assistant.link_out_to_reservation(rid, tools["stove"])


def test_a_pools_line_stays_at_what_is_packed_after_a_return_or_a_send_home(db_path, tools, pool_id):
    rid = assistant.create_reservation(**FALL)["reservation_id"]
    _out_unplanned(db_path, pool_id, FALL["event"], 4)
    assistant.link_out_to_reservation(rid, pool_id)

    assistant.check_in(pool_id, count=2)
    _out_unplanned(db_path, pool_id, FALL["event"], 2)
    assistant.link_out_to_reservation(rid, pool_id)
    assert entity(db_path, "reservation", rid)["generics"] == [{"item_id": pool_id, "quantity": 4}]

    assistant.send_home_with(pool_id, "Smith", 2)
    _out_unplanned(db_path, pool_id, FALL["event"], 2)
    assistant.link_out_to_reservation(rid, pool_id)
    assert entity(db_path, "reservation", rid)["generics"] == [{"item_id": pool_id, "quantity": 4}]


def test_clear_mail_forgets_the_account(admin_tools):
    assistant.set_mail(host="mail.example.org", from_address="gear@example.org", password="x")
    assert assistant.get_mail()["mail"] is not None
    assert assistant.clear_mail() == {"mail": None}
    assert assistant.get_mail()["mail"] is None


def test_refresh_calendar_feeds_reports_each_feed(admin_tools):
    assistant.add_calendar_feed("https://127.0.0.1:1/feed.ics", label="Troop")
    feeds = assistant.refresh_calendar_feeds()["feeds"]
    assert len(feeds) == 1
    assert feeds[0]["label"] == "Troop"
    assert feeds[0]["last_error"]


# --- what the app does that the assistant also does (FR-MCP-11 to FR-MCP-30) ------------------------------


BOB = "01DDDDDDDDDDDDDDDDDDDDDDDD"


@pytest.fixture
def bob(db_path, tools):
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "user", BOB, "created", {"name": "Bob", "role": "user", "active": True})
    return BOB


def test_transfer_hands_gear_on_and_takes_it_back_without_a_conflict(db_path, tools, bob):
    assert {m["name"] for m in assistant.list_members()["members"]} == {"Alice", "Bob"}
    with pytest.raises(BadRequest, match="not out"):
        assistant.transfer(tools["stove"], bob)

    assistant.check_out(tools["stove"], event="Fall Camp")
    assert assistant.transfer(tools["stove"], bob, event="Fall Camp")["holder"] == "Bob"
    with pytest.raises(Conflict):
        assistant.transfer(tools["stove"], bob)
    with pytest.raises(NotFound):
        assistant.transfer(tools["stove"], "01EEEEEEEEEEEEEEEEEEEEEEEE")

    assistant.transfer(tools["stove"])
    stored = entity(db_path, "item", tools["stove"])
    assert stored["holder_id"] == ALICE
    assert not stored.get("conflicts")


def test_a_take_over_under_an_event_with_no_reservation_makes_one_and_the_gear_joins(db_path, tools, bob):
    today = localtime.today(events.now_ms())
    assistant.check_out(tools["stove"])
    assistant.transfer(tools["stove"], bob, event="Fall Camp")
    [r] = _reservations_named(db_path, "Fall Camp")
    assert (r["starts"], r["ends"]) == (today, today)
    assert r["items"] == [tools["stove"]]
    assert entity(db_path, "item", tools["stove"])["movement"]["reservation_id"] == r["id"]


def test_a_take_over_under_an_event_joins_its_reservation(db_path, tools, bob):
    today = localtime.today(events.now_ms())
    camp = assistant.create_reservation("Fall Camp", today, today)["reservation_id"]
    assistant.check_out(tools["stove"])
    assistant.transfer(tools["stove"], bob, event="Fall Camp")
    assert len(_reservations_named(db_path, "Fall Camp")) == 1
    assert entity(db_path, "reservation", camp)["items"] == [tools["stove"]]
    assert entity(db_path, "item", tools["stove"])["movement"]["reservation_id"] == camp


def test_the_event_on_a_take_over_is_tidied_like_the_reservation_name(db_path, tools, bob):
    assistant.check_out(tools["stove"])
    assistant.transfer(tools["stove"], bob, event="Fall  Camp")
    assert entity(db_path, "item", tools["stove"])["movement"]["event"] == "Fall Camp"
    assert len(_reservations_named(db_path, "Fall Camp")) == 1


def test_the_event_on_a_check_out_is_tidied_like_the_reservation_name(db_path, tools):
    assistant.check_out(tools["stove"], event="Fall  Camp")
    assert entity(db_path, "item", tools["stove"])["movement"]["event"] == "Fall Camp"


def test_a_take_over_with_a_reservation_id_does_not_look_for_another(db_path, tools, bob):
    today = localtime.today(events.now_ms())
    mine = assistant.create_reservation("Spring Camp", today, today)["reservation_id"]
    assistant.check_out(tools["stove"])
    assistant.transfer(tools["stove"], bob, event="Fall Camp", reservation_id=mine)
    assert _reservations_named(db_path, "Fall Camp") == []
    assert entity(db_path, "item", tools["stove"])["movement"]["reservation_id"] == mine
    assert entity(db_path, "reservation", mine)["items"] == []


def test_a_take_over_of_gear_at_a_cleaners_keeps_its_event_and_makes_no_reservation(db_path, tools, bob):
    assistant.check_out(tools["stove"], event="Fall Camp")
    assistant.send_home_with(tools["stove"], "Smith")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assistant.transfer(tools["stove"], bob, event="Winter Camp")
    movement = entity(db_path, "item", tools["stove"])["movement"]
    assert (movement["event"], movement["reservation_id"]) == ("Fall Camp", camp["id"])
    assert _reservations_named(db_path, "Winter Camp") == []


def _checked_out_elsewhere(db_path, item_id, holder):
    """A second check-out from another device, with no check-in between: a conflict (FR-OFF-10)."""
    with open_db(db_path) as conn:
        events.append_server(conn, holder, "item", item_id, "checked_out", {"holder_id": holder, "event": None})


def test_a_double_check_out_is_listed_and_settled_either_way(db_path, tools, bob):
    for item_id in (tools["t1"], tools["t2"]):
        assistant.check_out(item_id)
        _checked_out_elsewhere(db_path, item_id, bob)
    listed = assistant.list_conflicts()["conflicts"]
    assert [c["item_id"] for c in listed] == [tools["t1"], tools["t2"]]
    assert listed[0]["earlier"]["holder"] == "Alice" and listed[0]["later"]["holder"] == "Bob"

    assistant.settle_conflict(tools["t1"], "keep")
    assistant.settle_conflict(tools["t2"], "back")
    assert assistant.list_conflicts()["conflicts"] == []
    assert entity(db_path, "item", tools["t1"])["holder_id"] == BOB
    assert entity(db_path, "item", tools["t2"])["status"] == "in"
    with pytest.raises(BadRequest, match="no open conflict"):
        assistant.settle_conflict(tools["t1"], "keep")


def test_a_single_item_becomes_several_and_back_again(db_path, tools):
    made = assistant.make_generic(tools["stove"])
    generic = entity(db_path, "item", made["generic_id"])
    assert generic["generic"] is True and generic["name"] == "Camp stove"
    assert entity(db_path, "item", tools["stove"])["parent_id"] == made["generic_id"]
    with pytest.raises(BadRequest):
        assistant.make_generic(tools["stove"])

    back = assistant.make_single(made["generic_id"])
    assert back["item_id"] == tools["stove"]
    stove = entity(db_path, "item", tools["stove"])
    assert stove["name"] == "Camp stove" and stove.get("parent_id") is None
    assert entity(db_path, "item", made["generic_id"])["merged_into"] == tools["stove"]


def test_create_item_makes_units_from_one(db_path, tools):
    made = assistant.create_item(
        "Trangia", home_location_id=tools["cold"], sub_location="Shelf 2", generic=True, units=3
    )
    assert len(made["unit_ids"]) == 3
    for number, unit_id in enumerate(made["unit_ids"], start=1):
        unit = entity(db_path, "item", unit_id)
        assert unit["number"] == str(number) and unit["parent_id"] == made["item_id"]
        assert unit["home_location_id"] == tools["cold"] and unit["sub_location"] == "Shelf 2"
    assert "unit_ids" not in assistant.create_item("Pan", generic=True)


def test_create_item_refuses_units_without_a_plain_generic(tools):
    with pytest.raises(BadRequest, match="units is only for a generic"):
        assistant.create_item("Axe", units=2)
    with pytest.raises(BadRequest, match="units is only for a generic"):
        assistant.create_item("Bowls", pool=True, quantity=4, units=2)


@pytest.mark.parametrize("units", [0, 101])
def test_create_item_refuses_units_out_of_range(units):
    with pytest.raises(pydantic.ValidationError):
        _arg_model("create_item").model_validate({"name": "Pan", "generic": True, "units": units})


def test_make_generic_adds_units_with_the_next_numbers(db_path, tools):
    made = assistant.make_generic(tools["stove"], number="A", total=3)
    assert len(made["unit_ids"]) == 2
    numbers = [entity(db_path, "item", i)["number"] for i in made["unit_ids"]]
    assert numbers == ["1", "2"]
    assert entity(db_path, "item", tools["stove"])["number"] == "A"
    assert all(entity(db_path, "item", i)["parent_id"] == made["generic_id"] for i in made["unit_ids"])


def test_make_generic_without_a_total_adds_none(tools):
    assert "unit_ids" not in assistant.make_generic(tools["stove"])


def test_make_generic_of_a_retired_item_refuses_more_units(tools):
    assistant.retire_item(tools["stove"])
    with pytest.raises(BadRequest, match="retired"):
        assistant.make_generic(tools["stove"], total=3)
    assert "unit_ids" not in assistant.make_generic(tools["stove"], total=1)


def test_make_generic_refuses_a_total_out_of_range():
    for total in (0, 101):
        with pytest.raises(pydantic.ValidationError):
            _arg_model("make_generic").model_validate({"item_id": "x", "total": total})


def test_making_an_item_generic_keeps_its_categories(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(category_ids=[tools["tents_cat"]]))
    made = assistant.make_generic(tools["stove"])
    assert entity(db_path, "item", made["generic_id"])["category_ids"] == [tools["tents_cat"]]
    assert assistant.get_item(tools["stove"])["categories"] == ["Tents"]


def test_making_a_generic_single_keeps_its_categories(db_path, tools):
    made = assistant.make_generic(tools["stove"])
    assistant.update_item(made["generic_id"], assistant.ItemFields(category_ids=[tools["tents_cat"]]))
    assistant.make_single(made["generic_id"])
    assert assistant.get_item(tools["stove"])["categories"] == ["Tents"]


def test_make_single_refuses_several_units_and_makes_an_item_from_none(db_path, tools):
    with pytest.raises(BadRequest, match="no more than one"):
        assistant.make_single(tools["tents"])
    empty = assistant.create_item("Dining fly", generic=True)["item_id"]
    made = assistant.make_single(empty)["item_id"]
    assert entity(db_path, "item", made)["name"] == "Dining fly"
    assert entity(db_path, "item", empty)["merged_into"] == made


def test_make_single_from_no_units_keeps_the_capacity(db_path, tools):
    empty = assistant.create_item("Tank", generic=True)["item_id"]
    assistant.update_item(empty, assistant.ItemFields(capacity=assistant.Weight(value=20, unit="lb")))
    made = assistant.make_single(empty)["item_id"]
    assert entity(db_path, "item", made)["capacity"] == {"value": 20, "unit": "lb"}


def test_two_items_are_grouped_and_a_unit_moves_between_generics(db_path, tools):
    a = assistant.create_item("Blue tarp")["item_id"]
    b = assistant.create_item("Blue tarp")["item_id"]
    with pytest.raises(BadRequest, match="different numbers"):
        assistant.group_items(a, b, number="1")
    grouped = assistant.group_items(a, b, number="2")
    assert entity(db_path, "item", a)["parent_id"] == grouped["generic_id"]
    assert entity(db_path, "item", b)["number"] == "1"

    moved = assistant.move_unit(tools["t1"], grouped["generic_id"])
    assert moved["number"] == "3"  # 1 is taken there, so it is bumped
    assert entity(db_path, "item", tools["t1"])["parent_id"] == grouped["generic_id"]


def test_a_single_item_becomes_a_counted_pool(db_path, tools):
    made = assistant.make_pool(tools["stove"], 4)
    pool = entity(db_path, "item", made["item_id"])
    assert pool["pool"] is True and pool["quantity"] == 4 and pool["name"] == "Camp stove"
    assert entity(db_path, "item", tools["stove"])["merged_into"] == made["item_id"]


def test_a_generic_with_unused_units_becomes_a_counted_pool(db_path, tools):
    made = assistant.make_pool(tools["tents"], 3)
    pool = entity(db_path, "item", made["item_id"])
    assert pool["pool"] is True and pool["quantity"] == 3 and pool["name"] == "4-person tent"
    for key in ("t1", "t2", "t3", "tents"):
        assert entity(db_path, "item", tools[key])["merged_into"] == made["item_id"]


def test_a_used_unit_stops_a_counted_pool(db_path, tools):
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "created", {}, now=long_ago())
        events.append_server(conn, ALICE, "code", "ABCDEFGH23", "code_bound", {"item_id": tools["t1"]})
        events.append_server(conn, ALICE, "item", tools["t2"], "note_added", {"text": "smells"})
        events.append_server(
            conn,
            ALICE,
            "item",
            tools["t3"],
            "photo_added",
            {"photo_id": "01000000000000000000000AAA", "content_type": "image/jpeg", "size": 10},
        )
    with pytest.raises(BadRequest, match="#1 has a code, #2 has notes, #3 has photos"):
        assistant.make_pool(tools["tents"], 3)


def test_a_booking_by_count_stops_a_counted_pool(db_path, tools):
    assistant.create_reservation(**FALL, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)])
    with pytest.raises(BadRequest, match="booked by count on an event"):
        assistant.make_pool(tools["tents"], 3)


def test_a_unit_that_absorbed_a_used_duplicate_stops_a_counted_pool(db_path, tools):
    dup = assistant.create_item("Tent dup")["item_id"]
    assistant.raise_ticket(dup, "bent pole")
    with open_db(db_path) as conn:
        events.append_server(
            conn, ALICE, "item", dup, "field_changed", {"field": "merged_into", "value": tools["t1"], "old": None}
        )
    with pytest.raises(BadRequest, match="#1 has a repair ticket"):
        assistant.make_pool(tools["tents"], 3)


def test_a_past_booking_does_not_stop_a_counted_pool(db_path, tools):
    with open_db(db_path) as conn:
        events.append_server(
            conn,
            ALICE,
            "reservation",
            "old-camp",
            "created",
            {"event": "Old", "starts": "2001-01-01", "ends": "2001-01-02", "items": [tools["t1"]], "generics": []},
            now=long_ago(),
        )
    assert assistant.make_pool(tools["tents"], 3)["quantity"] == 3


def test_a_deleted_record_is_not_reshaped_back_to_life(db_path, tools, admin):
    empty = assistant.create_item("Dining fly", generic=True)["item_id"]
    with assistant.acting_as(admin, db_path):
        assistant.delete_item(empty)
    with pytest.raises(NotFound):
        assistant.make_single(empty)
    with pytest.raises(NotFound):
        assistant.make_pool(empty, 2)


def test_notes_from_older_app_builds_are_corrected_and_deleted(db_path, tools):
    assert "add_note" not in {tool.__name__ for tool in assistant.TOOLS}
    with open_db(db_path) as conn:
        note_id = events.append_server(
            conn, ALICE, "item", tools["stove"], "note_added", {"text": "the burner sticks"}
        ).id
    assert assistant.get_item(tools["stove"])["notes"][0]["note_id"] == note_id
    assistant.correct_note(tools["stove"], note_id, "the left burner sticks")
    assert assistant.get_item(tools["stove"])["notes"][0]["text"] == "the left burner sticks"
    assistant.delete_note(tools["stove"], note_id)
    assert assistant.get_item(tools["stove"])["notes"] == []
    with pytest.raises(NotFound):
        assistant.delete_note(tools["stove"], note_id)


def test_the_event_gear_is_out_under_is_corrected(db_path, tools):
    with pytest.raises(BadRequest, match="only gear that is out"):
        assistant.correct_event(tools["stove"], event="x")
    _out_unplanned(db_path, tools["stove"], "Fall Camp", None)
    assistant.correct_event(tools["stove"], event="Winter Camp")
    assert entity(db_path, "item", tools["stove"])["movement"]["event"] == "Winter Camp"
    assert assistant.get_item(tools["stove"])["history"][0]["event"] == "Winter Camp"


def test_correcting_linked_gear_relinks_it_and_drops_what_only_the_check_out_added(db_path, tools):
    today = localtime.today(events.now_ms())
    assistant.check_out(tools["stove"], event="Fall Cmap")
    [typo] = _reservations_named(db_path, "Fall Cmap")
    assert typo["items"] == [tools["stove"]]

    assistant.correct_event(tools["stove"], event="Fall  Camp")
    [fixed] = _reservations_named(db_path, "Fall Camp")
    assert (fixed["starts"], fixed["ends"]) == (today, today)
    assert fixed["items"] == [tools["stove"]]
    movement = entity(db_path, "item", tools["stove"])["movement"]
    assert (movement["event"], movement["reservation_id"]) == ("Fall Camp", fixed["id"])
    [typo] = _reservations_named(db_path, "Fall Cmap")
    assert typo["items"] == [] and (typo["starts"], typo["ends"]) == (today, today)

    assistant.correct_event(tools["stove"], event="fall camp")  # the same event: nothing to do
    assert len(_reservations_named(db_path, "Fall Camp")) == 1


def test_correcting_linked_gear_keeps_what_was_planned_and_joins_a_matching_reservation(db_path, tools):
    today = localtime.today(events.now_ms())
    camp = assistant.create_reservation("Fall Camp", today, today, items=[tools["stove"]])["reservation_id"]
    winter = assistant.create_reservation("Winter Camp", today, today)["reservation_id"]
    assistant.check_out(tools["stove"], event="Fall Camp", reservation_id=camp)

    assistant.correct_event(tools["stove"], event="Winter Camp")
    assert entity(db_path, "item", tools["stove"])["movement"]["reservation_id"] == winter
    assert entity(db_path, "reservation", winter)["items"] == [tools["stove"]]
    assert entity(db_path, "reservation", camp)["items"] == [tools["stove"]]

    assistant.correct_event(tools["stove"], event=None)
    movement = entity(db_path, "item", tools["stove"])["movement"]
    assert (movement["event"], movement["reservation_id"]) == (None, None)


def test_a_pool_comes_back_from_someone_else(db_path, tools, pool_id, bob):
    with open_db(db_path) as conn:
        events.append_server(
            conn, BOB, "item", pool_id, "checked_out", {"holder_id": BOB, "event": None, "count": 5}, now=long_ago()
        )
    with pytest.raises(BadRequest, match="you have none"):
        assistant.check_in(pool_id)
    out = assistant.get_item(pool_id)["out"]
    assert out == [{"holder_id": BOB, "holder": "Bob", "count": 5}]
    assistant.check_in(pool_id, count=3, holder_id=BOB)
    assert assistant.get_item(pool_id)["out"][0]["count"] == 2
    with pytest.raises(BadRequest, match="only for a pool"):
        assistant.check_in(tools["stove"], holder_id=BOB)


CAROL = "01EEEEEEEEEEEEEEEEEEEEEEEE"


@pytest.fixture
def carol(db_path, bob):
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "user", CAROL, "created", {"name": "Carol", "role": "user", "active": True})
    return CAROL


def _take_pegs(db_path, who, pool_id, count, reservation_id=None, now=None):
    payload = {"holder_id": who, "event": None, "count": count}
    if reservation_id:
        payload["reservation_id"] = reservation_id
    with open_db(db_path) as conn:
        events.append_server(conn, who, "item", pool_id, "checked_out", payload, now=now)


def _shares(reply):
    return [(s["holder"], s["count"]) for s in reply["from"]]


def test_a_pool_return_with_no_holder_comes_off_yours_then_your_events_then_the_oldest(
    db_path, tools, pool_id, bob, carol
):
    _take_pegs(db_path, CAROL, pool_id, 4, now=long_ago())
    assistant.check_out(tools["stove"], event="Camp")
    reservation = entity(db_path, "item", tools["stove"])["movement"]["reservation_id"]
    _take_pegs(db_path, BOB, pool_id, 5, reservation)
    assistant.check_out(pool_id, count=2)

    reply = assistant.check_in(pool_id, count=8)
    assert reply["item_id"] == pool_id and reply["count"] == 8
    assert _shares(reply) == [("Alice", 2), ("Bob", 5), ("Carol", 1)]
    assert [(o["holder"], o["count"]) for o in assistant.get_item(pool_id)["out"]] == [("Carol", 3)]


def test_a_pool_return_with_no_holder_refuses_more_than_is_out(db_path, tools, pool_id, bob):
    _take_pegs(db_path, BOB, pool_id, 5)
    with pytest.raises(BadRequest, match="only 5 out"):
        assistant.check_in(pool_id, count=6)
    assert _shares(assistant.check_in(pool_id, count=5)) == [("Bob", 5)]


def test_a_pool_return_with_no_holder_counts_an_event_you_returned_gear_from_today(db_path, tools, pool_id, bob, carol):
    _take_pegs(db_path, CAROL, pool_id, 4, now=long_ago())
    assistant.check_out(tools["stove"])
    reservation = "01RRRRRRRRRRRRRRRRRRRRRRRR"
    with open_db(db_path) as conn:
        movement_id = entity(db_path, "item", tools["stove"])["movement"]["id"]
        payload = {"movement_id": movement_id, "event": "Camp", "reservation_id": reservation}
        events.append_server(conn, ALICE, "item", tools["stove"], "event_corrected", payload)
    _take_pegs(db_path, BOB, pool_id, 5, reservation)
    assistant.check_in(tools["stove"])

    assert _shares(assistant.check_in(pool_id, count=6)) == [("Bob", 5), ("Carol", 1)]


def test_a_pool_return_with_no_holder_ignores_gear_returned_yesterday(db_path, tools, pool_id, bob, carol, monkeypatch):
    year = datetime.datetime.now(datetime.UTC).year + 1
    evening = int(datetime.datetime(year, 1, 7, 5, 57, tzinfo=datetime.UTC).timestamp() * 1000)
    monkeypatch.setattr(events, "now_ms", lambda: evening)
    monkeypatch.setattr(assistant, "now_ms", lambda: evening)
    midnight = localtime.start_of_day(datetime.datetime.fromtimestamp(evening / 1000, localtime.ZONE).date())
    y = midnight - 3_600_000
    reservation = "01RRRRRRRRRRRRRRRRRRRRRRRR"
    _take_pegs(db_path, CAROL, pool_id, 4, now=long_ago())
    _take_pegs(db_path, BOB, pool_id, 5, reservation, now=events.now_ms() + 1000)
    with open_db(db_path) as conn:
        for seq, (type, payload, at) in enumerate(
            (
                ("checked_out", {"holder_id": ALICE, "event": None, "reservation_id": reservation}, y),
                ("checked_in", {}, y + 60_000),
            ),
            start=1,
        ):
            event = {
                "id": new_ulid(at),
                "entity_type": "item",
                "entity_id": tools["stove"],
                "type": type,
                "actor_id": ALICE,
                "device_id": "old-phone",
                "device_seq": seq,
                "occurred_at": at,
                "clock_offset": 0,
                "payload": payload,
            }
            events.append(conn, event)

    assert _shares(assistant.check_in(pool_id, count=6)) == [("Carol", 4), ("Bob", 2)]


PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode()


def test_a_photo_is_added_fetched_and_removed(db_path, tools):
    added = assistant.add_photo("item", tools["stove"], "image/png", PNG)
    listed = assistant.list_photos("item", tools["stove"])["photos"]
    assert [p["photo_id"] for p in listed] == [added["photo_id"]]
    assert assistant.get_item(tools["stove"])["photos"] == 1

    image = assistant.get_photo(added["photo_id"])
    assert image.data == base64.b64decode(PNG)

    assistant.remove_photo("item", tools["stove"], added["photo_id"])
    assert assistant.list_photos("item", tools["stove"])["photos"] == []
    wrapped = "\n".join(PNG[i : i + 8] for i in range(0, len(PNG), 8))
    assert assistant.add_photo("item", tools["stove"], "image/png", wrapped)["size"] == len(base64.b64decode(PNG))
    with pytest.raises(BadRequest, match="base64"):
        assistant.add_photo("item", tools["stove"], "image/png", "not base64!")


def test_the_assistant_puts_a_photo_on_a_merged_items_survivor_and_refuses_a_deleted_item(db_path, admin_tools):
    assistant.merge_items(admin_tools["t1"], admin_tools["stove"])
    added = assistant.add_photo("item", admin_tools["t1"], "image/png", PNG)
    listed = assistant.list_photos("item", admin_tools["stove"])["photos"]
    assert [p["photo_id"] for p in listed] == [added["photo_id"]]
    assert not entity(db_path, "item", admin_tools["t1"]).get("photos")
    assistant.delete_item(admin_tools["t2"])
    with pytest.raises(NotFound):
        assistant.add_photo("item", admin_tools["t2"], "image/png", PNG)


def test_a_stock_check_finds_misplaced_unseen_and_missing_gear(db_path, tools):
    for unit in ("t1", "t2", "t3"):
        assistant.update_item(tools[unit], assistant.ItemFields(home_location_id=tools["cold"]))
    assistant.mark_missing(tools["t1"])
    checked = assistant.stock_check(tools["cold"], seen=[tools["t1"], tools["stove"], "01FFFFFFFFFFFFFFFFFFFFFFFF"])
    assert [b["item_id"] for b in checked["misplaced"]] == [tools["stove"]]
    assert [b["item_id"] for b in checked["seen_here"]] == [tools["t1"]]
    assert {b["item_id"] for b in checked["not_seen"]} == {tools["t2"], tools["t3"]}
    assert checked["found_again"] == [tools["t1"]]
    assert checked["unknown"] == ["01FFFFFFFFFFFFFFFFFFFFFFFF"]
    assert "missing" not in checked["seen_here"][0]
    assert entity(db_path, "item", tools["t1"])["missing"] is False


def test_a_stock_check_leaves_a_merged_away_item_out_of_not_seen(tools, db_path, admin):
    for unit in ("t1", "t2"):
        assistant.update_item(tools[unit], assistant.ItemFields(home_location_id=tools["cold"]))
    with assistant.acting_as(admin, db_path):
        assistant.merge_items(tools["t2"], tools["t1"])
    checked = assistant.stock_check(tools["cold"], seen=[])
    assert [b["item_id"] for b in checked["not_seen"]] == [tools["t1"]]


def test_an_admin_reads_the_audit_log_and_a_user_cannot(tools, db_path, admin):
    with pytest.raises(Forbidden):
        assistant.read_audit_log()
    with assistant.acting_as(admin, db_path):
        page = assistant.read_audit_log(type="created", entity_type="item")
    assert page["more"] is False
    assert {e["item"] for e in page["events"]} >= {"Camp stove", "4-person tent"}
    with assistant.acting_as(admin, db_path):
        stove = assistant.read_audit_log(item_id=tools["stove"])
    assert stove["events"] and {e["item"] for e in stove["events"]} == {"Camp stove"}
    with assistant.acting_as(admin, db_path), pytest.raises(NotFound):
        assistant.read_audit_log(item_id="no-such-item")
    with assistant.acting_as(admin, db_path), pytest.raises(BadRequest):
        assistant.read_audit_log(type="nonsense")


def test_a_user_folds_a_generic_whose_other_units_were_deleted(db_path, tools, admin):
    with assistant.acting_as(admin, db_path):
        assistant.delete_item(tools["t2"])
        assistant.delete_item(tools["t3"])
    assert assistant.make_single(tools["tents"])["item_id"] == tools["t1"]
    assert entity(db_path, "item", tools["tents"])["merged_into"] == tools["t1"]


def test_an_oversized_photo_is_refused_before_it_is_decoded(tools):
    with pytest.raises(ApiError, match="at most"):
        assistant.add_photo("item", tools["stove"], "image/png", "A" * (8 * 1024 * 1024))


def test_a_single_item_goes_home_to_clean_and_the_name_is_corrected(tools):
    assistant.check_out(tools["t1"])
    with pytest.raises(BadRequest):
        assistant.transfer(tools["t1"], cleaner="  ")

    assistant.transfer(tools["t1"], cleaner=" Smith family ")
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Alice" and unit["cleaner"] == "Smith family"
    assert unit["history"][0]["cleaner"] == "Smith family"
    assert assistant.whats_out()["holders"][0]["items"][0]["cleaner"] == "Smith family"

    assistant.correct_sent_home_with(tools["t1"], "Smith Family")
    unit = assistant.get_item(tools["t1"])
    assert unit["cleaner"] == "Smith Family" and unit["history"][0]["cleaner"] == "Smith Family"

    with pytest.raises(BadRequest):
        assistant.correct_sent_home_with(tools["t2"], "Jones")  # not sent home


def test_pool_shares_go_home_with_different_families(tools, pool_id):
    assistant.check_out(pool_id, count=9)
    assistant.send_home_with(pool_id, "Smith", 4)
    assistant.send_home_with(pool_id, "Jones", 2)
    with pytest.raises(BadRequest):
        assistant.check_in(tools["stove"], cleaner="Smith")  # a single item has no shares

    assert assistant.get_item(pool_id)["cleaners"] == [
        {"cleaner": "Jones", "count": 2},
        {"cleaner": "Smith", "count": 4},
    ]
    lines = {(e.get("cleaner"), e["count"]) for e in assistant.whats_out()["holders"][0]["items"]}
    assert lines == {(None, 3), ("Smith", 4), ("Jones", 2)}

    assistant.check_in(pool_id, count=2, cleaner=" smith")
    assistant.check_in(pool_id, count=1)  # a plain return leaves both families' shares
    assert assistant.get_item(pool_id)["cleaners"] == [
        {"cleaner": "Jones", "count": 2},
        {"cleaner": "Smith", "count": 2},
    ]

    assistant.correct_sent_home_with(pool_id, "Smith-Lee", was="Smith")
    assert [c["cleaner"] for c in assistant.get_item(pool_id)["cleaners"]] == ["Jones", "Smith-Lee"]
    with pytest.raises(BadRequest):
        assistant.correct_sent_home_with(pool_id, "Smith-Lee")  # a pool needs `was`


def test_one_send_home_over_several_lots_is_renamed_whole(tools, pool_id):
    for count in (2, 2, 3):
        assistant.check_out(pool_id, count=count, event="Fall Camp")
    assistant.send_home_with(pool_id, "Smth", 5)
    assert assistant.correct_sent_home_with(pool_id, "Smith", was="Smth")["corrected"] == 1
    assert assistant.get_item(pool_id)["cleaners"] == [{"cleaner": "Smith", "count": 5}]


def test_cleaned_gear_comes_back_to_the_scouter(tools, pool_id):
    with pytest.raises(BadRequest):
        assistant.back_from_home(tools["t1"])  # not sent home
    assistant.check_out(tools["t1"])
    assistant.transfer(tools["t1"], cleaner="Smith")
    assistant.back_from_home(tools["t1"])
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Alice" and "cleaner" not in unit
    assert unit["history"][0]["type"] == "cleaning_ended"
    assert assistant.whats_out()["holders"][0]["items"][0].get("cleaner") is None

    assistant.check_out(pool_id, count=6)
    assistant.send_home_with(pool_id, "Smith", 4)
    assistant.send_home_with(pool_id, "Jones", 2)
    with pytest.raises(BadRequest):
        assistant.back_from_home(pool_id)  # a pool needs a name
    with pytest.raises(BadRequest):
        assistant.back_from_home(pool_id, "Smith", count=5)
    assistant.back_from_home(pool_id, " smith", count=3)
    assert assistant.get_item(pool_id)["cleaners"] == [
        {"cleaner": "Jones", "count": 2},
        {"cleaner": "Smith", "count": 1},
    ]
    lines = {
        (e.get("cleaner"), e["count"]) for e in assistant.whats_out()["holders"][0]["items"] if e["item_id"] == pool_id
    }
    assert lines == {(None, 3), ("Smith", 1), ("Jones", 2)}


def test_gear_out_for_cleaning_keeps_its_cleaner_through_a_transfer_and_its_event_can_be_corrected(tools, bob):
    assistant.check_out(tools["t1"])
    assistant.transfer(tools["t1"], cleaner="Smith")
    assistant.correct_event(tools["t1"], "Fall Camp")
    assert assistant.get_item(tools["t1"])["event"] == "Fall Camp"
    assistant.transfer(tools["t1"], bob)
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Bob" and unit["cleaner"] == "Smith" and unit["event"] == "Fall Camp"


def test_gear_that_is_out_is_sent_home_with_a_transfer(tools):
    with pytest.raises(BadRequest):
        assistant.transfer(tools["t1"], cleaner="Smith")  # not out yet
    assistant.check_out(tools["t1"], event="Fall Camp")
    with pytest.raises(BadRequest):
        assistant.transfer(tools["t1"], cleaner="  ")
    since = assistant.get_item(tools["t1"])["since"]
    assistant.transfer(tools["t1"], cleaner=" Smith family ")
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Alice" and unit["cleaner"] == "Smith family"
    assert unit["event"] == "Fall Camp" and unit["since"] == since
    assert unit["history"][0]["type"] == "cleaning_started"
    assistant.correct_sent_home_with(tools["t1"], "Smith Family")
    assert assistant.get_item(tools["t1"])["history"][0]["cleaner"] == "Smith Family"
    with pytest.raises(Conflict):
        assistant.transfer(tools["t1"], cleaner="Jones")


def test_send_home_with_takes_a_single_item_without_a_count(tools):
    with pytest.raises(BadRequest):
        assistant.send_home_with(tools["t1"], "Smith")  # not out yet
    assistant.check_out(tools["t1"], event="Fall Camp")
    with pytest.raises(BadRequest):
        assistant.send_home_with(tools["t1"], "Smith", 1)  # a single item has no count
    assistant.send_home_with(tools["t1"], " Smith ")
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Alice" and unit["cleaner"] == "Smith" and unit["event"] == "Fall Camp"
    with pytest.raises(Conflict):
        assistant.send_home_with(tools["t1"], "Jones")


def test_a_transfer_of_gear_at_a_cleaners_keeps_the_send_home_correctable(tools, bob):
    assistant.check_out(tools["t1"], event="Fall Camp")
    assistant.transfer(tools["t1"], cleaner="Smth")
    assistant.transfer(tools["t1"], bob)
    assistant.correct_sent_home_with(tools["t1"], "Smith")
    unit = assistant.get_item(tools["t1"])
    assert unit["holder"] == "Bob" and unit["cleaner"] == "Smith" and unit["event"] == "Fall Camp"
    assert unit["history"][1]["cleaner"] == "Smith"


def test_sending_a_double_check_out_home_leaves_the_conflict_open(db_path, tools, bob):
    assistant.check_out(tools["t1"])
    _checked_out_elsewhere(db_path, tools["t1"], bob)
    assistant.transfer(tools["t1"], cleaner="Smith")
    assert [c["item_id"] for c in assistant.list_conflicts()["conflicts"]] == [tools["t1"]]


def test_sending_gear_home_leaves_its_holder_alone(tools):
    assistant.check_out(tools["t2"])
    assistant.transfer(tools["t2"], cleaner="Smith")
    assert assistant.get_item(tools["t2"])["holder"] == "Alice"


def test_a_pool_count_out_at_camp_goes_home_to_clean(tools, pool_id):
    with pytest.raises(BadRequest):
        assistant.send_home_with(pool_id, "Smith", 1)  # none out yet
    with pytest.raises(BadRequest):
        assistant.send_home_with(tools["t1"], "Smith", 1)  # a single item uses transfer
    assistant.check_out(pool_id, count=5, event="Fall Camp")
    with pytest.raises(BadRequest):
        assistant.send_home_with(pool_id, "Smith", 6)
    assistant.send_home_with(pool_id, " Smith ", 3)
    assistant.send_home_with(pool_id, "Jones", 2)
    with pytest.raises(BadRequest):
        assistant.send_home_with(pool_id, "Smith", 1)  # all five are at families now
    assert sorted(assistant.get_item(pool_id)["cleaners"], key=str) == [
        {"cleaner": "Jones", "count": 2},
        {"cleaner": "Smith", "count": 3},
    ]
    lines = [(e.get("cleaner"), e["count"], e.get("event")) for e in assistant.whats_out()["holders"][0]["items"]]
    assert sorted(lines, key=str) == [("Jones", 2, "Fall Camp"), ("Smith", 3, "Fall Camp")]
    assistant.back_from_home(pool_id, "Smith", count=1)
    assert assistant.get_item(pool_id)["history"][0]["type"] == "cleaning_ended"


def test_make_generic_numbers_on_from_a_superscript_digit(db_path, tools):
    made = assistant.make_generic(tools["stove"], number="²", total=2)
    assert entity(db_path, "item", tools["stove"])["number"] == "²"
    assert [entity(db_path, "item", i)["number"] for i in made["unit_ids"]] == ["1"]


def test_a_unit_shows_its_generics_purchase_date_until_it_has_its_own(db_path, tools):
    assistant.update_item(tools["tents"], assistant.ItemFields(purchase_date="2021-05-01"))
    unit = assistant.get_item(tools["t1"])
    assert unit["generic_purchase_date"] == "2021-05-01"
    assert "purchase_date" not in unit

    assistant.update_item(tools["t1"], assistant.ItemFields(purchase_date="2023-06-02"))
    unit = assistant.get_item(tools["t1"])
    assert unit["purchase_date"] == "2023-06-02"
    assert "generic_purchase_date" not in unit
    assert assistant.get_item(tools["tents"])["purchase_date"] == "2021-05-01"

    assistant.update_item(tools["t1"], assistant.ItemFields(purchase_date=None))
    assert assistant.get_item(tools["t1"])["generic_purchase_date"] == "2021-05-01"


def test_a_unit_shows_its_generics_description_until_it_has_its_own(db_path, tools):
    assistant.update_item(tools["tents"], assistant.ItemFields(description="Four poles"))
    unit = assistant.get_item(tools["t1"])
    assert unit["generic_description"] == "Four poles"
    assert unit["description"] == ""

    assistant.update_item(tools["t1"], assistant.ItemFields(description="Torn fly"))
    unit = assistant.get_item(tools["t1"])
    assert unit["description"] == "Torn fly"
    assert "generic_description" not in unit


def test_making_an_item_generic_moves_its_description_to_the_generic(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(description="Propane"))
    made = assistant.make_generic(tools["stove"])
    assert entity(db_path, "item", made["generic_id"])["description"] == "Propane"
    assert not entity(db_path, "item", tools["stove"]).get("description")
    assert assistant.get_item(tools["stove"])["generic_description"] == "Propane"


def test_make_single_keeps_the_units_own_description(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(description="Propane"))
    made = assistant.make_generic(tools["stove"])
    assistant.update_item(tools["stove"], assistant.ItemFields(description="Dented"))
    assistant.make_single(made["generic_id"])
    assert entity(db_path, "item", tools["stove"])["description"] == "Dented"


def test_making_an_item_generic_moves_its_purchase_date_to_the_generic(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(purchase_date="2020-01-02"))
    made = assistant.make_generic(tools["stove"], total=2)
    assert entity(db_path, "item", made["generic_id"])["purchase_date"] == "2020-01-02"
    assert entity(db_path, "item", tools["stove"]).get("purchase_date") is None
    assert entity(db_path, "item", made["unit_ids"][0]).get("purchase_date") is None
    assert assistant.get_item(tools["stove"])["generic_purchase_date"] == "2020-01-02"


def test_back_to_single_takes_the_units_own_date_else_the_generics(db_path, tools):
    for own, expected in (("2024-01-01", "2024-01-01"), (None, "2021-05-01")):
        generic = assistant.create_item("Fly", generic=True, units=1)
        assistant.update_item(generic["item_id"], assistant.ItemFields(purchase_date="2021-05-01"))
        if own:
            assistant.update_item(generic["unit_ids"][0], assistant.ItemFields(purchase_date=own))
        made = assistant.make_single(generic["item_id"])
        assert entity(db_path, "item", made["item_id"])["purchase_date"] == expected


def test_a_person_can_be_an_items_home(db_path, tools):
    """FR-MCP-42."""
    assistant.update_item(tools["stove"], assistant.ItemFields(home_user_id=ALICE))
    stove = entity(db_path, "item", tools["stove"])
    assert stove["home_user_id"] == ALICE and stove["home_location_id"] is None
    assert assistant.get_item(tools["stove"])["home"] == "Kept by Alice"
    assert assistant.get_item(tools["stove"])["home_user_id"] == ALICE
    assert [r["name"] for r in assistant.search_items(home_user_id=ALICE)["rows"]] == ["Camp stove"]
    assert assistant.whats_out()["total"] == 0

    assistant.check_out(tools["stove"], event="Fall Camp")
    assert assistant.whats_out()["total"] == 1
    assistant.check_in(tools["stove"])
    assert assistant.get_item(tools["stove"])["home"] == "Kept by Alice"

    assistant.update_item(tools["stove"], assistant.ItemFields(home_location_id=tools["cold"]))
    stove = entity(db_path, "item", tools["stove"])
    assert stove["home_location_id"] == tools["cold"] and stove["home_user_id"] is None


def test_a_person_home_clears_the_shelf_and_refuses_a_location_beside_it(db_path, tools):
    assistant.update_item(tools["t1"], assistant.ItemFields(home_location_id=tools["cold"], sub_location="shelf 4"))
    assistant.update_item(tools["t1"], assistant.ItemFields(home_user_id=ALICE))
    unit = entity(db_path, "item", tools["t1"])
    assert unit["home_user_id"] == ALICE and not unit["home_location_id"] and not unit["sub_location"]
    with pytest.raises(BadRequest):
        assistant.update_item(tools["t1"], assistant.ItemFields(home_user_id=ALICE, home_location_id=tools["cold"]))
    with pytest.raises(NotFound):
        assistant.update_item(tools["t2"], assistant.ItemFields(home_user_id="nobody"))


def test_a_new_item_and_its_units_can_be_kept_by_a_person(db_path, tools):
    made = assistant.create_item("Flagpole", home_user_id=ALICE, generic=True, units=2)
    assert entity(db_path, "item", made["item_id"])["home_user_id"] == ALICE
    assert all(entity(db_path, "item", u)["home_user_id"] == ALICE for u in made["unit_ids"])
    with pytest.raises(BadRequest):
        assistant.create_item("Badge box", home_user_id=ALICE, home_location_id=tools["cold"])


def test_gear_kept_by_someone_made_inactive_stays_with_them(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(home_user_id=ALICE))
    with open_db(db_path) as conn:
        events.append_server(
            conn, ALICE, "user", ALICE, "field_changed", {"field": "active", "value": False, "old": True}
        )
    assert assistant.get_item(tools["stove"])["home"] == "Kept by Alice (inactive)"


def test_a_person_home_takes_no_shelf_and_is_not_missing_one(db_path, tools):
    assistant.update_item(tools["stove"], assistant.ItemFields(home_user_id=ALICE))
    with pytest.raises(BadRequest):
        assistant.update_item(tools["stove"], assistant.ItemFields(sub_location="shelf 1"))
    assert "Camp stove" not in [r["name"] for r in assistant.search_items(needs="shelf")["rows"]]
    assistant.update_item(tools["stove"], assistant.ItemFields(home_user_id=None, sub_location="shelf 1"))
    assert entity(db_path, "item", tools["stove"])["sub_location"] == "shelf 1"
    with pytest.raises(NotFound, match="list_members"):
        assistant.update_item(tools["stove"], assistant.ItemFields(home_user_id="nobody"))


def _reservations_named(db_path, event):
    with open_db(db_path) as conn:
        state = derived.snapshot(conn)
    return [r for r in views.reservations(state) if r["event"] == event]


def test_check_out_under_a_new_event_makes_a_reservation_for_today(db_path, tools):
    today = localtime.today(events.now_ms())
    assistant.check_out(tools["stove"], event="Fall Camp")
    assistant.check_out(tools["t1"], event="fall  camp")

    [made] = _reservations_named(db_path, "Fall Camp")
    assert (made["starts"], made["ends"]) == (today, today)
    assert made["items"] == [tools["stove"], tools["t1"]]
    assert entity(db_path, "item", tools["stove"])["movement"]["reservation_id"] == made["id"]
    assert entity(db_path, "item", tools["t1"])["movement"]["reservation_id"] == made["id"]


def test_check_out_without_an_event_or_with_a_reservation_id_makes_none(db_path, tools):
    assistant.check_out(tools["stove"])
    packing = assistant.create_reservation("Other", "2999-01-01", "2999-01-02")["reservation_id"]
    assistant.check_out(tools["t1"], event="Fall Camp", reservation_id=packing)
    assert _reservations_named(db_path, "Fall Camp") == []


def test_check_out_of_a_pool_gives_the_reservation_its_count(db_path, tools, pool_id):
    assistant.check_out(pool_id, count=4, event="Fall Camp")
    assistant.check_out(pool_id, count=2, event="Fall Camp")
    [made] = _reservations_named(db_path, "Fall Camp")
    assert made["generics"] == [{"item_id": pool_id, "quantity": 6}]


def test_a_later_check_out_moves_an_ended_events_end_date_out(db_path, tools, monkeypatch):
    first = events.now_ms() - 3 * 86_400_000
    monkeypatch.setattr(assistant, "now_ms", lambda: first)
    assistant.check_out(tools["stove"], event="Fall Camp")
    monkeypatch.undo()

    today = localtime.today(events.now_ms())
    assistant.check_out(tools["t1"], event="Fall Camp")
    [made] = _reservations_named(db_path, "Fall Camp")
    assert made["ends"] == today
    assert made["items"] == [tools["stove"], tools["t1"]]

    # Nothing out under it any more: the name makes a new reservation instead.
    assistant.check_in(tools["stove"])
    assistant.check_in(tools["t1"])
    far = events.now_ms() + 30 * 86_400_000
    monkeypatch.setattr(assistant, "now_ms", lambda: far)
    assistant.check_out(tools["t2"], event="Fall Camp")
    assert len(_reservations_named(db_path, "Fall Camp")) == 2


def _days_ago(monkeypatch, days):
    then = events.now_ms() - days * 86_400_000
    monkeypatch.setattr(assistant, "now_ms", lambda: then)


def test_a_stray_tent_from_last_year_does_not_keep_an_old_event_open(db_path, tools, monkeypatch):
    _days_ago(monkeypatch, 400)
    assistant.check_out(tools["stove"], event="Fall Camp")
    monkeypatch.undo()

    assistant.check_out(tools["t1"], event="Fall Camp")
    old, new = sorted(_reservations_named(db_path, "Fall Camp"), key=lambda r: r["ends"])
    assert entity(db_path, "item", tools["t1"])["movement"]["reservation_id"] == new["id"]
    assert old["ends"] < new["ends"] and old["items"] == [tools["stove"]]


def test_the_latest_ended_event_with_gear_out_wins(db_path, tools):
    def day(ago):
        return localtime.today(events.now_ms() - ago * 86_400_000)

    older = assistant.create_reservation("Fall Camp", day(8), day(5))["reservation_id"]
    newer = assistant.create_reservation("Fall Camp", day(4), day(2))["reservation_id"]
    assistant.check_out(tools["stove"], event="Fall Camp", reservation_id=older)
    assistant.check_out(tools["t1"], event="Fall Camp", reservation_id=newer)

    assistant.check_out(tools["t2"], event="Fall Camp")
    assert entity(db_path, "item", tools["t2"])["movement"]["reservation_id"] == newer
    assert entity(db_path, "reservation", newer)["ends"] == day(0)
    assert entity(db_path, "reservation", older)["ends"] == day(5)


def test_the_end_date_stays_put_when_it_would_clash_but_the_gear_joins(db_path, tools, monkeypatch):
    _days_ago(monkeypatch, 3)
    assistant.check_out(tools["stove"], event="Fall Camp")
    monkeypatch.undo()
    today = localtime.today(events.now_ms())
    assistant.create_reservation("Other", today, today, items=[tools["stove"]])

    assistant.check_out(tools["t1"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] < today
    assert camp["items"] == [tools["stove"], tools["t1"]]
    assert entity(db_path, "item", tools["t1"])["movement"]["reservation_id"] == camp["id"]


def test_the_end_date_stays_put_when_it_would_leave_a_later_day_short_of_a_generic(db_path, tools, monkeypatch):
    _days_ago(monkeypatch, 3)
    assistant.check_out(tools["t1"], event="Fall Camp")
    monkeypatch.undo()
    today = localtime.today(events.now_ms())
    yesterday = localtime.today(events.now_ms() - 86_400_000)
    assistant.create_reservation(
        "Later", yesterday, today, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)]
    )

    assistant.check_out(tools["stove"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] < today
    assert tools["stove"] in camp["items"]


def test_the_end_date_stays_put_when_an_event_it_already_clashes_with_would_be_short_on_the_added_days(
    db_path, tools, monkeypatch
):
    now = events.now_ms()
    today = localtime.today(now)
    three_days_ago = localtime.today(now - 3 * 86_400_000)
    assistant.create_reservation(
        "Other", three_days_ago, today, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=3)]
    )
    monkeypatch.setattr(assistant, "now_ms", lambda: now - 3 * 86_400_000)
    assistant.check_out(tools["t1"], event="Fall Camp")
    monkeypatch.setattr(assistant, "now_ms", lambda: now)

    assistant.check_out(tools["stove"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] == three_days_ago
    assert tools["stove"] in camp["items"]


def test_a_clash_on_the_events_own_days_alone_does_not_stop_its_end_date_moving_out(db_path, tools, monkeypatch):
    now = events.now_ms()
    three_days_ago = localtime.today(now - 3 * 86_400_000)
    assistant.create_reservation("Other", three_days_ago, three_days_ago, items=[tools["stove"]])
    monkeypatch.setattr(assistant, "now_ms", lambda: now - 3 * 86_400_000)
    assistant.check_out(tools["stove"], event="Fall Camp")
    monkeypatch.setattr(assistant, "now_ms", lambda: now)

    assistant.check_out(tools["t1"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] == localtime.today(now)


def test_the_end_date_stays_put_when_the_gear_checked_out_clashes_on_the_added_days(db_path, tools, monkeypatch):
    now = events.now_ms()
    today = localtime.today(now)
    monkeypatch.setattr(assistant, "now_ms", lambda: now - 3 * 86_400_000)
    assistant.check_out(tools["t1"], event="Fall Camp")
    monkeypatch.setattr(assistant, "now_ms", lambda: now)
    assistant.create_reservation("Other", today, today, items=[tools["stove"]])

    assistant.check_out(tools["stove"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] < today
    assert camp["items"] == [tools["t1"], tools["stove"]]


def test_the_end_date_moves_out_when_the_gear_checked_out_clashes_with_nobody(db_path, tools, monkeypatch):
    now = events.now_ms()
    today = localtime.today(now)
    monkeypatch.setattr(assistant, "now_ms", lambda: now - 3 * 86_400_000)
    assistant.check_out(tools["t1"], event="Fall Camp")
    monkeypatch.setattr(assistant, "now_ms", lambda: now)
    assistant.create_reservation("Other", today, today, items=[tools["t2"]])

    assistant.check_out(tools["stove"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["ends"] == today


def test_the_end_date_stays_put_when_a_unit_with_room_on_a_generic_line_is_named_elsewhere(db_path, tools):
    now = events.now_ms()
    today = localtime.today(now)
    then = localtime.today(now - 3 * 86_400_000)
    camp = assistant.create_reservation(
        "Fall Camp", then, then, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)]
    )["reservation_id"]
    assistant.create_reservation("Other", today, today, items=[tools["t1"]])
    assistant.check_out(tools["t2"], event="Fall Camp", reservation_id=camp)

    assistant.check_out(tools["t1"], event="Fall Camp")
    assert entity(db_path, "reservation", camp)["ends"] == then
    assert entity(db_path, "item", tools["t1"])["movement"]["reservation_id"] == camp


def test_the_end_date_stays_put_when_a_pool_count_clashes_on_the_added_days(db_path, tools, pool_id):
    now = events.now_ms()
    today = localtime.today(now)
    then = localtime.today(now - 3 * 86_400_000)
    camp = assistant.create_reservation("Fall Camp", then, then)["reservation_id"]
    assistant.check_out(tools["t1"], event="Fall Camp", reservation_id=camp)
    assistant.create_reservation("Other", today, today, generics=[assistant.GenericLine(item_id=pool_id, quantity=15)])

    assistant.check_out(pool_id, event="Fall Camp", count=6)
    assert entity(db_path, "reservation", camp)["ends"] == then


def test_the_end_date_stays_put_when_a_unit_overflows_its_generic_line_into_a_clash(db_path, tools):
    now = events.now_ms()
    today = localtime.today(now)
    then = localtime.today(now - 3 * 86_400_000)
    camp = assistant.create_reservation(
        "Fall Camp", then, then, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)]
    )["reservation_id"]
    assistant.create_reservation(
        "Other", today, today, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)]
    )
    assistant.check_out(tools["t2"], event="Fall Camp", reservation_id=camp)

    assistant.check_out(tools["t1"], event="Fall Camp")
    assert entity(db_path, "reservation", camp)["ends"] == then


def test_a_transfer_under_the_same_event_does_not_count_the_gear_twice(db_path, tools, bob):
    now = events.now_ms()
    today = localtime.today(now)
    then = localtime.today(now - 3 * 86_400_000)
    camp = assistant.create_reservation(
        "Fall Camp", then, then, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)]
    )["reservation_id"]
    assistant.check_out(tools["t1"], event="Fall Camp", reservation_id=camp)
    assistant.create_reservation(
        "Other", today, today, generics=[assistant.GenericLine(item_id=tools["tents"], quantity=2)]
    )

    assistant.transfer(tools["t1"], to_user_id=bob, event="Fall Camp")
    assert entity(db_path, "reservation", camp)["ends"] == today


def test_a_unit_counts_against_its_generics_line_and_a_named_item_is_not_added_again(db_path, tools):
    today = localtime.today(events.now_ms())
    assistant.create_reservation(
        "Fall Camp",
        today,
        today,
        items=[tools["stove"]],
        generics=[assistant.GenericLine(item_id=tools["tents"], quantity=1)],
    )
    assistant.check_out(tools["stove"], event="Fall Camp")
    assistant.check_out(tools["t1"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["items"] == [tools["stove"]]
    assert camp["generics"] == [{"item_id": tools["tents"], "quantity": 1}]

    assistant.check_out(tools["t2"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert camp["items"] == [tools["stove"]]
    assert camp["generics"] == [{"item_id": tools["tents"], "quantity": 2}]
    assert [e["type"] for e in logged(db_path)].count("item_added") == 0


def test_gear_at_a_cleaners_home_keeps_an_ended_event_joinable(db_path, tools, monkeypatch):
    _days_ago(monkeypatch, 3)
    assistant.check_out(tools["stove"], event="Fall Camp")
    monkeypatch.undo()
    assistant.send_home_with(tools["stove"], "Smith")

    assistant.check_out(tools["t1"], event="Fall Camp")
    [camp] = _reservations_named(db_path, "Fall Camp")
    assert entity(db_path, "item", tools["t1"])["movement"]["reservation_id"] == camp["id"]
    assert camp["ends"] == localtime.today(events.now_ms())


def test_the_event_name_is_tidied_before_a_reservation_is_made(db_path, tools):
    assistant.check_out(tools["stove"], event="  Fall \t  Camp ")
    assert len(_reservations_named(db_path, "Fall Camp")) == 1


# --- gear weighed to see what is left (FR-INV-62 to FR-INV-68, FR-MCP-43 to FR-MCP-46) -----------------


def _tank(tools):
    """The stove as a propane tank: 18 lb empty, holding 20 lb."""
    assistant.update_item(
        tools["stove"],
        assistant.ItemFields(
            empty_weight=assistant.Weight(value=18, unit="lb"), capacity=assistant.Weight(value=20, unit="lb")
        ),
    )


def _left(tools, item="stove"):
    return assistant.get_item(tools[item])["left"]


def test_update_item_sets_and_shows_an_empty_weight_and_capacity(tools):
    assert "empty_weight" not in assistant.get_item(tools["stove"])
    _tank(tools)
    got = assistant.get_item(tools["stove"])
    assert got["empty_weight"] == {"value": 18, "unit": "lb"}
    assert got["capacity"] == {"value": 20, "unit": "lb"}
    assert got["left"] is None
    same = assistant.update_item(tools["stove"], assistant.ItemFields(capacity=assistant.Weight(value=20, unit="lb")))
    assert same["changed"] == []
    cleared = assistant.update_item(tools["stove"], assistant.ItemFields(capacity=None))
    assert cleared["changed"] == ["capacity"]
    assert "capacity" not in assistant.get_item(tools["stove"])


def test_a_weight_needs_a_known_unit_and_a_positive_capacity(tools):
    with pytest.raises(pydantic.ValidationError):
        assistant.Weight.model_validate({"value": 5, "unit": "stone"})
    with pytest.raises(pydantic.ValidationError):
        assistant.Weight(value=-1, unit="lb")
    with pytest.raises(BadRequest, match="capacity"):
        assistant.update_item(tools["stove"], assistant.ItemFields(capacity=assistant.Weight(value=0, unit="lb")))


def test_a_unit_takes_its_generics_capacity_and_a_generic_has_no_empty_weight(tools):
    assistant.update_item(tools["tents"], assistant.ItemFields(capacity=assistant.Weight(value=20, unit="lb")))
    with pytest.raises(BadRequest, match="own empty weight"):
        assistant.update_item(tools["tents"], assistant.ItemFields(empty_weight=assistant.Weight(value=1, unit="lb")))
    assistant.update_item(tools["t1"], assistant.ItemFields(empty_weight=assistant.Weight(value=9, unit="kg")))
    got = assistant.get_item(tools["t1"])
    assert got["capacity"] == {"value": 20, "unit": "lb"}
    assert got["left"] is None
    assistant.refilled(tools["t1"])
    left = _left(tools, "t1")
    assert (left["unit"], left["percent"], left["full"]) == ("kg", 100, True)
    assert left["left"] == 9.1


def test_weigh_gives_what_is_left_in_the_items_unit(tools):
    _tank(tools)
    below = assistant.weigh(tools["stove"], 14, "lb")["left"]
    assert (below["unit"], below["left"], below["percent"], below["full"]) == ("lb", 0, 0, False)
    # 12 kg is 26.46 lb: 8.5 lb over the empty weight, 42.3 percent of the 20 lb it holds.
    left = assistant.weigh(tools["stove"], 12, "kg")["left"]
    assert (left["unit"], left["left"], left["percent"]) == ("lb", 8.5, 42)
    assert _left(tools) == left
    over = assistant.weigh(tools["stove"], 99, "lb")["left"]
    assert (over["left"], over["percent"]) == (20, 100)


def test_weigh_unknown_clears_what_is_left(tools):
    _tank(tools)
    assistant.weigh(tools["stove"], 28, "lb")
    assert _left(tools)
    assert assistant.weigh(tools["stove"], unknown=True)["left"] is None
    assert _left(tools) is None


@pytest.mark.parametrize(
    "args",
    [{}, {"value": 5}, {"unit": "lb"}, {"unknown": True, "value": 5, "unit": "lb"}, {"unknown": True, "unit": "lb"}],
)
def test_weigh_takes_a_value_and_unit_or_unknown_alone(tools, args):
    _tank(tools)
    with pytest.raises(BadRequest, match="unknown"):
        assistant.weigh(tools["stove"], **args)


def test_refilled_is_full(tools):
    _tank(tools)
    assistant.weigh(tools["stove"], 19, "lb")
    left = assistant.refilled(tools["stove"])["left"]
    assert (left["left"], left["percent"], left["full"]) == (20, 100, True)


def test_weigh_and_refilled_need_an_empty_weight_and_a_capacity(tools, pool_id):
    for call in (lambda: assistant.weigh(tools["stove"], 5, "lb"), lambda: assistant.refilled(tools["stove"])):
        with pytest.raises(BadRequest, match="empty weight and capacity"):
            call()
    assistant.update_item(tools["stove"], assistant.ItemFields(empty_weight=assistant.Weight(value=1, unit="lb")))
    with pytest.raises(BadRequest, match="empty weight and capacity"):
        assistant.weigh(tools["stove"], 5, "lb")
    with pytest.raises(BadRequest):
        assistant.weigh(pool_id, 5, "lb")
    with pytest.raises(BadRequest):
        assistant.update_item(pool_id, assistant.ItemFields(capacity=assistant.Weight(value=5, unit="lb")))


def test_check_in_takes_a_weight_and_without_one_the_reading_is_kept_but_stale(tools):
    _tank(tools)
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"], weight=assistant.Weight(value=23, unit="lb"))
    left = _left(tools)
    assert (left["left"], left["percent"]) == (5, 25)
    assert "left_stale" not in assistant.get_item(tools["stove"])
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"])
    got = assistant.get_item(tools["stove"])
    assert got["left"] is None and got["left_stale"] is True
    assistant.weigh(tools["stove"], 28, "lb")
    assert "left_stale" not in assistant.get_item(tools["stove"])


def test_check_in_weight_unknown_clears_what_is_left(tools, db_path):
    _tank(tools)
    assistant.weigh(tools["stove"], 28, "lb")
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"], weight_unknown=True)
    assert json.loads([e["payload"] for e in logged(db_path) if e["type"] == "weighed"][-1])["value"] is None
    got = assistant.get_item(tools["stove"])
    assert got["left"] is None and "left_stale" not in got


def test_check_in_keep_records_the_last_reading_as_current_even_from_before_it_went_out(tools, db_path):
    _tank(tools)
    assistant.weigh(tools["stove"], 28, "lb")
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"], keep=True)
    assert json.loads([e["payload"] for e in logged(db_path) if e["type"] == "weighed"][-1]) == {
        "value": 28,
        "unit": "lb",
    }
    assert _left(tools)["left"] == 10
    assert "left_stale" not in assistant.get_item(tools["stove"])


def test_check_in_keep_after_refilled_stays_full(tools):
    _tank(tools)
    assistant.refilled(tools["stove"])
    assistant.check_out(tools["stove"])
    assistant.check_in(tools["stove"], keep=True)
    assert _left(tools)["full"] is True


def test_check_in_keep_needs_a_reading(tools, db_path):
    _tank(tools)
    assistant.check_out(tools["stove"])
    with pytest.raises(BadRequest, match="no reading to keep"):
        assistant.check_in(tools["stove"], keep=True)
    assistant.weigh(tools["stove"], unknown=True)
    with pytest.raises(BadRequest, match="no reading to keep"):
        assistant.check_in(tools["stove"], keep=True)


def test_check_in_takes_one_of_weight_unknown_and_keep(tools):
    _tank(tools)
    assistant.weigh(tools["stove"], 28, "lb")
    assistant.check_out(tools["stove"])
    w = assistant.Weight(value=23, unit="lb")
    with pytest.raises(BadRequest, match="one of them"):
        assistant.check_in(tools["stove"], weight=w, weight_unknown=True)
    with pytest.raises(BadRequest, match="one of them"):
        assistant.check_in(tools["stove"], weight=w, keep=True)
    with pytest.raises(BadRequest, match="one of them"):
        assistant.check_in(tools["stove"], weight_unknown=True, keep=True)


def test_check_in_with_a_weight_needs_a_weighed_item(tools, db_path):
    assistant.check_out(tools["stove"])
    with pytest.raises(BadRequest, match="empty weight and capacity"):
        assistant.check_in(tools["stove"], weight=assistant.Weight(value=15, unit="lb"))
    assistant.check_in(tools["stove"])
    assert "weighed" not in [e["type"] for e in logged(db_path)]


def test_a_unit_made_single_keeps_its_generics_capacity(db_path, tools):
    made = assistant.create_item("Tank", generic=True, units=1)
    generic, unit = made["item_id"], made["unit_ids"][0]
    assistant.update_item(generic, assistant.ItemFields(capacity=assistant.Weight(value=20, unit="lb")))
    assistant.update_item(unit, assistant.ItemFields(empty_weight=assistant.Weight(value=18, unit="lb")))
    assert assistant.make_single(generic)["item_id"] == unit
    assert entity(db_path, "item", unit)["capacity"] == {"value": 20, "unit": "lb"}
    assistant.refilled(unit)
    assert assistant.get_item(unit)["left"]["percent"] == 100


def test_a_unit_made_single_keeps_its_own_capacity(db_path, tools):
    made = assistant.create_item("Tank", generic=True, units=1)
    generic, unit = made["item_id"], made["unit_ids"][0]
    assistant.update_item(generic, assistant.ItemFields(capacity=assistant.Weight(value=20, unit="lb")))
    assistant.update_item(unit, assistant.ItemFields(capacity=assistant.Weight(value=30, unit="lb")))
    assistant.make_single(generic)
    assert entity(db_path, "item", unit)["capacity"] == {"value": 30, "unit": "lb"}


def test_assistant_calls_racing_on_one_device_are_both_stored(db_path, who):
    mine, other = connect(db_path), connect(db_path)
    raced: list[bool] = []

    def cut_in(statement: str) -> None:
        if statement.startswith("BEGIN") and not raced:
            assistant._push(other, who, [assistant._draft("category", new_ulid(), "created", {"name": "Stoves"})])
            raced.append(True)

    mine.set_trace_callback(cut_in)
    try:
        assistant._push(mine, who, [assistant._draft("category", new_ulid(), "created", {"name": "Packs"})])
    finally:
        mine.set_trace_callback(None)
        mine.close()
        other.close()
    assert raced == [True]
    assert [e["device_seq"] for e in logged(db_path) if e["device_id"] == DEVICE] == [1, 2]


def test_a_refused_event_stores_none_of_the_tool_call(db_path, who):
    with open_db(db_path) as conn:
        with pytest.raises(BadRequest) as refused:
            assistant._push(
                conn,
                who,
                [
                    assistant._draft("category", new_ulid(), "created", {"name": "Packs"}),
                    assistant._draft("location", new_ulid(), "created", {"name": "Hut"}),
                ],
            )
        assert refused.value.message == "locations are an Admin's job"
        assert logged(db_path) == []
        assistant._push(conn, who, [assistant._draft("category", new_ulid(), "created", {"name": "Packs"})])
        assert [e["device_seq"] for e in logged(db_path)] == [1]
        assert conn.in_transaction is False


def test_a_busy_database_stores_none_of_the_tool_call(db_path, who):
    holder = connect(db_path)
    holder.execute("BEGIN IMMEDIATE")
    with open_db(db_path) as conn:
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            with pytest.raises(Unavailable) as busy:
                assistant._push(conn, who, [assistant._draft("category", new_ulid(), "created", {"name": "Packs"})])
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        assert busy.value.message == "the server is busy; try again shortly"
        assert logged(db_path) == []
        assert conn.in_transaction is False


def test_a_full_disk_stores_none_of_the_tool_call_and_the_next_call_lands(db_path, who):
    with open_db(db_path) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        drafts = [assistant._draft("category", new_ulid(), "created", {"name": f"Tents {n}" * 40}) for n in range(30)]
        with pytest.raises(Unavailable) as full:
            assistant._push(conn, who, drafts)
        assert full.value.message == "the server is busy; try again shortly"
        assert conn.in_transaction is False
        assert logged(db_path) == []
        conn.execute("PRAGMA max_page_count = 1000000")
        assistant._push(conn, who, [assistant._draft("category", new_ulid(), "created", {"name": "Packs"})])
    assert [e["device_seq"] for e in logged(db_path)] == [1]


def _note_follow_up(seen: list[str], sql: str) -> None:
    if sql.startswith("SAVEPOINT append_server"):
        seen.append(sql)


def _fill(conn, size):
    """Append server events of one size until the disk is full."""
    try:
        while True:
            events.append_server(conn, ALICE, "location", new_ulid(), "created", {"name": "x" * size})
    except sqlite3.OperationalError:
        pass


def test_a_full_disk_in_a_follow_up_stores_none_of_the_tool_call_and_the_next_call_lands(db_path, who, tmp_path):
    ticket = new_ulid()
    with open_db(db_path) as conn:
        events.append_server(conn, ALICE, "user", ALICE, "created", {"name": "Alice", "role": "user", "active": True})
        events.append_server(conn, ALICE, "repair", ticket, "created", {"item_id": new_ulid(), "description": "Torn"})
        conn.execute(f"PRAGMA max_page_count = {conn.execute('PRAGMA page_count').fetchone()[0]}")
        for size in (4000, 400):
            _fill(conn, size)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # What is left holds the first event and not the follow-up: a first event of the right size finds it.
    gone = assistant._draft("repair", ticket, "field_changed", {"field": "deleted", "value": True, "old": None})
    for pad in range(0, 600, 2):
        copy = tmp_path / f"copy{pad}.db"
        shutil.copy(db_path, copy)
        with open_db(copy) as trial:
            trial.execute(f"PRAGMA max_page_count = {trial.execute('PRAGMA page_count').fetchone()[0]}")
            reached: list[str] = []
            trial.set_trace_callback(partial(_note_follow_up, reached))
            first = assistant._draft("category", new_ulid(), "created", {"name": "x" * pad})
            last = assistant._draft("category", new_ulid(), "created", {"name": "Last"})
            with contextlib.suppress(Unavailable):
                assistant._push(trial, who, [first, gone, last])
            trial.set_trace_callback(None)
            if not reached:
                continue
            assert trial.in_transaction is False
            assert [e for e in logged(copy) if e["device_id"] == DEVICE] == []
            trial.execute("PRAGMA max_page_count = 1000000")
            assistant._push(trial, who, [assistant._draft("category", new_ulid(), "created", {"name": "P"})])
            assert [e["device_seq"] for e in logged(copy) if e["device_id"] == DEVICE] == [1]
            return
    pytest.fail("never reached a full disk inside the follow-up")
