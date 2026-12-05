"""The three routes, over real HTTP semantics, against a real SQLite file."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from gear_tracker import accounts, derived, events, inventory_csv, mail
from gear_tracker.app import (
    ACCESS_LOG,
    ERROR_LOG,
    HOUR_MS,
    KEEP_LOG_DAYS,
    DailyLog,
    FailedSignIns,
    access_logger,
    client_address,
    create_app,
    log_to_files,
)
from gear_tracker.db import open_db
from gear_tracker.sync import Principal
from tests.factories import T0, incoming


def authenticate(request: Request, _conn) -> Principal | None:
    """Test-only: the caller says who they are in headers, so sync can be tested without passwords."""
    user = request.headers.get("X-Test-User")
    if user is None:
        return None
    return Principal(
        user_id=user,
        device_id=request.headers.get("X-Test-Device", "phone"),
        active=request.headers.get("X-Test-Active", "yes") == "yes",
        role=request.headers.get("X-Test-Role", "user"),
    )


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path, authenticate))


@pytest.fixture
def real(db_path):
    """The real authenticator, with the first Admin already created."""
    with open_db(db_path) as conn:
        accounts.create_admin(conn, "Alex", "alex@example.org", "correct horse")
    return TestClient(create_app(db_path))


def as_alice(**extra):
    return {"X-Test-User": "alice", "X-Test-Device": "phone-a", **extra}


def event(**overrides):
    return incoming(actor_id="alice", device_id="phone-a", **overrides)


def push_body(*events):
    return {"device_id": "phone-a", "client_time": T0, "events": list(events)}


def test_every_route_but_the_public_one_needs_a_principal(client):
    assert client.get("/sync/bootstrap").status_code == 401
    assert client.get("/sync/pull?since=0").status_code == 401
    assert client.post("/sync/push", json={}).status_code == 401

    assert client.get("/codes/AAAAAAAAAA").status_code == 401
    assert client.get("/public/codes/AAAAAAAAAA").status_code == 404  # signed out, and looked it up anyway

    body = client.get("/sync/bootstrap").json()
    assert body["error"] == "unauthorized"
    assert isinstance(body["server_time"], int)


def test_the_round_trip(client):
    e = event(type="created", payload={"name": "Tent"})
    pushed = client.post("/sync/push", json=push_body(e), headers=as_alice())
    assert pushed.status_code == 200
    assert pushed.json()["accepted"] == [e["id"]]
    assert "server_time" in pushed.json()

    pulled = client.get("/sync/pull?since=0", headers=as_alice())
    assert pulled.status_code == 200
    assert [x["id"] for x in pulled.json()["events"]] == [e["id"]]
    assert pulled.json()["cursor"] == 1

    booted = client.get("/sync/bootstrap", headers=as_alice())
    assert booted.status_code == 200
    assert booted.json()["snapshot"]["item"]["tent-1"]["name"] == "Tent"
    assert booted.json()["cursor"] == 1


def test_history_is_the_whole_record_in_replay_order(client):
    """The server keeps everything; a device keeps 90 days (FR-INV-31)."""
    old = event(id="01AAAAAAAAAAAAAAAAAAAAAAAA", type="created", payload={"name": "Tent"}, occurred_at=T0, device_seq=1)
    new = event(id="01BBBBBBBBBBBBBBBBBBBBBBBB", occurred_at=T0 + 60_000, device_seq=2)
    other = event(entity_id="tarp-1", type="created", payload={"name": "Tarp"}, device_seq=3)
    assert client.post("/sync/push", json=push_body(old, new, other), headers=as_alice()).status_code == 200

    r = client.get("/history/item/tent-1", headers=as_alice())
    assert r.status_code == 200
    assert [e["id"] for e in r.json()["events"]] == [old["id"], new["id"]]
    assert "server_time" in r.json()

    # The same shape pull sends, so one renderer draws both.
    pulled = client.get("/sync/pull?since=0", headers=as_alice()).json()["events"]
    assert r.json()["events"][0] == next(e for e in pulled if e["id"] == old["id"])


def test_history_of_a_kind_is_every_event_of_it(client):
    """The repair report reads its whole record at once, not one ticket at a time."""
    ticket = {"item_id": "tent-1", "description": "torn fly"}
    one = event(entity_type="repair", entity_id="t-1", type="created", payload=ticket, device_seq=1)
    two = event(entity_type="repair", entity_id="t-2", type="created", payload=ticket, device_seq=2)
    item = event(type="created", payload={"name": "Tent"}, device_seq=3)
    assert client.post("/sync/push", json=push_body(one, two, item), headers=as_alice()).status_code == 200

    r = client.get("/history/repair", headers=as_alice())
    assert {e["id"] for e in r.json()["events"]} == {one["id"], two["id"]}


def test_history_of_something_that_never_existed_is_empty_not_404(client):
    r = client.get("/history/item/no-such-thing", headers=as_alice())
    assert r.status_code == 200
    assert r.json()["events"] == []


def test_history_needs_a_signed_in_caller_and_a_real_entity_type(client):
    assert client.get("/history/item/tent-1").status_code == 401
    assert client.get("/history/item").status_code == 401
    r = client.get("/history/banana/tent-1", headers=as_alice())
    assert r.status_code == 400
    assert "entity_type must be one of" in r.json()["message"]


@pytest.fixture
def admin_account(db_path):
    """For routes that record which Admin did something."""
    with open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO accounts (user_id, email, created_at) VALUES ('alice', 'alice@example.org', ?)", (T0,)
        )


def as_admin(**extra):
    return as_alice(**{"X-Test-Role": "admin", **extra})


DAY_MS = 86_400_000


@pytest.mark.usefixtures("admin_account")
def test_audit_is_the_whole_log_newest_first(client):
    """One screen over every kind of event, not one entity's slice (FR-USR-24)."""
    made = event(type="created", payload={"name": "Tent"}, occurred_at=T0, device_seq=1)
    renamed = event(occurred_at=T0 + 60_000, device_seq=2)
    assert client.post("/sync/push", json=push_body(made, renamed), headers=as_alice()).status_code == 200
    # A user change never comes off a device, and still belongs in the audit (FR-USR-05).
    invited = client.post("/users/invite", json={"name": "Bob", "email": "bob@example.org"}, headers=as_admin())
    assert invited.status_code == 200

    r = client.get("/audit", headers=as_admin())
    assert r.status_code == 200
    assert [(e["entity_type"], e["type"]) for e in r.json()["events"]] == [
        ("user", "created"),
        ("item", "field_changed"),
        ("item", "created"),
    ]
    assert r.json()["more"] is False
    # The same shape pull sends, so one renderer draws both.
    pulled = client.get("/sync/pull?since=0", headers=as_alice()).json()["events"]
    assert r.json()["events"][-1] == next(e for e in pulled if e["id"] == made["id"])


def test_audit_filters_by_event_type_and_by_who_did_it(client):
    mine = event(type="created", payload={"name": "Tent"}, device_seq=1)
    renamed = event(device_seq=2)
    assert client.post("/sync/push", json=push_body(mine, renamed), headers=as_alice()).status_code == 200
    theirs = incoming(actor_id="bob", device_id="phone-b", entity_id="tarp-1", type="created", payload={"name": "Tarp"})
    bob = {"X-Test-User": "bob", "X-Test-Device": "phone-b"}
    body = {"device_id": "phone-b", "client_time": T0, "events": [theirs]}
    assert client.post("/sync/push", json=body, headers=bob).status_code == 200

    by_type = client.get("/audit?type=created", headers=as_admin()).json()["events"]
    assert {e["id"] for e in by_type} == {mine["id"], theirs["id"]}

    by_actor = client.get("/audit?actor=bob", headers=as_admin()).json()["events"]
    assert [e["id"] for e in by_actor] == [theirs["id"]]

    assert client.get("/audit?entity_type=location", headers=as_admin()).json()["events"] == []


def test_audit_dates_are_calendar_days_where_the_group_is(client):
    """T0 is UTC midnight of 2025-09-01, which is still 2025-08-31 evening in Vancouver (NFR-DATA-12)."""
    evening = event(type="created", payload={"name": "Tent"}, occurred_at=T0, device_seq=1)
    next_day = event(occurred_at=T0 + DAY_MS, device_seq=2)
    assert client.post("/sync/push", json=push_body(evening, next_day), headers=as_alice()).status_code == 200

    on_the_day = client.get("/audit?from=2025-08-31&to=2025-08-31", headers=as_admin()).json()["events"]
    assert [e["id"] for e in on_the_day] == [evening["id"]]

    # `to` is inclusive: a range that ends on a day still holds that whole day.
    both = client.get("/audit?from=2025-08-31&to=2025-09-01", headers=as_admin()).json()["events"]
    assert [e["id"] for e in both] == [next_day["id"], evening["id"]]

    assert client.get("/audit?from=2025-09-02", headers=as_admin()).json()["events"] == []


def test_audit_narrows_to_one_item_and_what_hangs_off_it(client, db_path):
    """FR-USR-37: the item, a duplicate merged into it, its ticket, its code, and event gear lists."""
    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "code", "ABCDEFGH23", "created", {})
    trip = {"event": "Camp", "starts": "2025-09-05", "ends": "2025-09-07"}
    ticket = {"item_id": "tent-2", "description": "torn fly"}
    resolved = {"field": "state", "value": "resolved"}

    def code(seq, type, payload):
        return event(entity_type="code", entity_id="ABCDEFGH23", type=type, payload=payload, device_seq=seq)

    def booking(seq, id, type, payload):
        return event(entity_type="reservation", entity_id=id, type=type, payload=payload, device_seq=seq)

    pushed = [
        event(type="created", payload={"name": "Tent"}, device_seq=1),
        event(entity_id="tent-2", type="created", payload={"name": "Tent (dup)"}, device_seq=2),
        event(entity_id="tarp-1", type="created", payload={"name": "Tarp"}, device_seq=3),
        event(entity_id="tent-2", payload={"field": "merged_into", "value": "tent-1", "old": None}, device_seq=4),
        event(entity_type="repair", entity_id="t-1", type="created", payload=ticket, device_seq=5),
        event(entity_type="repair", entity_id="t-1", payload={**resolved, "old": "open"}, device_seq=6),
        code(7, "code_bound", {"item_id": "tent-1"}),
        code(8, "code_released", {}),
        code(9, "code_bound", {"item_id": "tarp-1"}),
        booking(10, "r-1", "created", {**trip, "items": ["tent-1"]}),
        booking(11, "r-2", "created", trip),
        booking(12, "r-2", "item_added", {"item_id": "tent-2"}),
        booking(13, "r-2", "item_added", {"item_id": "tarp-1"}),
        booking(14, "r-3", "created", {**trip, "generics": [{"item_id": "tent-1", "quantity": 2}]}),
    ]
    assert client.post("/sync/push", json=push_body(*pushed), headers=as_admin()).json()["rejected"] == []

    r = client.get("/audit?item=tent-1", headers=as_admin())
    assert r.status_code == 200
    assert {e["id"] for e in r.json()["events"]} == {pushed[i]["id"] for i in (0, 1, 3, 4, 5, 6, 7, 9, 11, 13)}

    narrowed = client.get("/audit?item=tent-1&type=code_bound", headers=as_admin()).json()["events"]
    assert [e["id"] for e in narrowed] == [pushed[6]["id"]]
    assert client.get("/audit?item=no-such-item", headers=as_admin()).status_code == 404


def test_audit_comes_a_page_at_a_time(client):
    made = [
        event(type="created", payload={"name": f"Tent {i}"}, entity_id=f"tent-{i}", device_seq=i) for i in range(1, 103)
    ]
    assert client.post("/sync/push", json=push_body(*made), headers=as_alice()).status_code == 200

    first = client.get("/audit", headers=as_admin()).json()
    assert len(first["events"]) == 100
    assert first["more"] is True

    rest = client.get("/audit?offset=100", headers=as_admin()).json()
    assert len(rest["events"]) == 2
    assert rest["more"] is False
    assert {e["id"] for e in first["events"]} | {e["id"] for e in rest["events"]} == {e["id"] for e in made}


def test_audit_is_for_admins_only_and_says_what_it_will_filter_on(client):
    assert client.get("/audit").status_code == 401
    assert client.get("/audit", headers=as_alice()).status_code == 403

    r = client.get("/audit?type=banana", headers=as_admin())
    assert r.status_code == 400
    assert "type must be one of" in r.json()["message"]

    r = client.get("/audit?entity_type=banana", headers=as_admin())
    assert r.status_code == 400
    assert "entity_type must be one of" in r.json()["message"]


@pytest.mark.usefixtures("admin_account")
def test_audit_actors_are_only_people_with_an_entry(client):
    """Carol is invited but has done nothing, so the Person filter has no use for her (FR-USR-36)."""
    made = incoming(actor_id="bob", device_id="phone-b", type="created", payload={"name": "Tent"})
    bob = {"X-Test-User": "bob", "X-Test-Device": "phone-b"}
    body = {"device_id": "phone-b", "client_time": T0, "events": [made]}
    assert client.post("/sync/push", json=body, headers=bob).status_code == 200
    invited = client.post("/users/invite", json={"name": "Carol", "email": "carol@example.org"}, headers=as_admin())
    assert invited.status_code == 200

    # Whatever the filter: the Person list does not shrink to match it.
    r = client.get("/audit?type=checked_out", headers=as_admin())
    assert sorted(r.json()["actors"]) == ["alice", "bob"]
    assert "actors" not in client.get("/audit?offset=100", headers=as_admin()).json()


def test_push_with_a_non_json_body_is_400(client):
    r = client.post("/sync/push", content=b"not json", headers=as_alice(**{"Content-Type": "application/json"}))
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"
    assert "server_time" in r.json()


def test_push_with_the_wrong_shape_is_400(client):
    r = client.post("/sync/push", json={"device_id": "phone-a", "events": []}, headers=as_alice())
    assert r.status_code == 400
    assert r.json()["message"] == "client_time: Field required"


def test_push_from_another_device_is_403(client):
    r = client.post("/sync/push", json={**push_body(), "device_id": "phone-b"}, headers=as_alice())
    assert r.status_code == 403
    assert r.json()["error"] == "forbidden"


def test_pull_needs_a_non_negative_integer_cursor(client):
    for bad in ("", "?since=abc", "?since=-1", "?since=1.5"):
        r = client.get(f"/sync/pull{bad}", headers=as_alice())
        assert r.status_code == 400, bad
        assert r.json()["error"] == "bad_request"


def test_pull_takes_an_optional_snapshot_cursor(client):
    assert client.get("/sync/pull?since=0&snapshot=0", headers=as_alice()).status_code == 200
    r = client.get("/sync/pull?since=0&snapshot=-1", headers=as_alice())
    assert r.status_code == 400
    assert r.json()["error"] == "bad_request"


def test_a_cursor_the_server_cannot_honour_is_410_not_silence(client):
    r = client.get("/sync/pull?since=500", headers=as_alice())
    assert r.status_code == 410
    assert r.json()["error"] == "re-bootstrap"


def test_a_cursor_from_another_log_is_410(client):
    """A device whose snapshot came from a database that has since been replaced."""
    mine = client.get("/sync/bootstrap", headers=as_alice()).json()["log_id"]

    r = client.get("/sync/pull?since=0&log=somewhere-else", headers=as_alice())
    assert r.status_code == 410
    assert r.json()["error"] == "re-bootstrap"
    assert client.get(f"/sync/pull?since=0&log={mine}", headers=as_alice()).status_code == 200


def test_a_deactivated_account_gets_403_except_on_push(client):
    gone = as_alice(**{"X-Test-Active": "no"})
    assert client.post("/sync/push", json=push_body(event()), headers=gone).status_code == 200
    assert client.get("/sync/pull?since=0", headers=gone).status_code == 403
    assert client.get("/sync/bootstrap", headers=gone).json()["error"] == "deactivated"


def test_a_deactivated_account_cannot_read_history_or_codes_but_can_still_push(client, db_path):
    """A deactivated account can no longer read the log by another door (FR-OFF-06 is push only)."""
    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "code", "ABCDEFGH23", "created", {})
    gone = as_alice(**{"X-Test-Active": "no"})

    assert client.get("/history/item/tent-1", headers=gone).status_code == 403
    assert client.get("/history/item", headers=gone).status_code == 403
    assert client.get("/codes/ABCDEFGH23", headers=gone).status_code == 403
    assert client.post("/sync/push", json=push_body(event()), headers=gone).status_code == 200


def test_each_request_gets_its_own_connection(client):
    """Three requests, three connections, one consistent file."""
    for n in range(1, 4):
        client.post("/sync/push", json=push_body(event(device_seq=n)), headers=as_alice())
    assert client.get("/sync/pull?since=0", headers=as_alice()).json()["cursor"] == 3


def test_the_schema_is_published(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/sync/bootstrap", "/sync/push", "/sync/pull", "/auth/sign-in", "/users/invite"} <= set(paths)


# --- accounts, over HTTP with real tokens ---------------------------------------------------


def sign_in(client, email="alex@example.org", password="correct horse", device="phone-a"):
    r = client.post("/auth/sign-in", json={"email": email, "password": password, "device_id": device})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_sign_in_then_sync_with_a_bearer_token(real):
    auth = sign_in(real)
    assert real.get("/sync/bootstrap", headers=auth).status_code == 200
    assert real.get("/sync/bootstrap").status_code == 401
    assert real.get("/sync/bootstrap", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert real.get("/sync/bootstrap", headers={"Authorization": "Basic abc"}).status_code == 401


def test_wrong_password_is_401_with_no_hint(real):
    r = real.post("/auth/sign-in", json={"email": "alex@example.org", "password": "nope", "device_id": "p"})
    assert r.status_code == 401
    assert r.json()["message"] == "wrong email or password"


def test_sign_in_body_is_validated(real):
    r = real.post("/auth/sign-in", json={"email": "not-an-email", "password": "x", "device_id": "p"})
    assert r.status_code == 400
    assert r.json()["message"].startswith("email:")


def test_invite_redeem_and_manage(real):
    admin = sign_in(real)

    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin)
    assert invited.status_code == 200, invited.text
    user_id, token = invited.json()["user_id"], invited.json()["token"]

    joined = real.post("/auth/redeem", json={"token": token, "password": "battery staple", "device_id": "phone-b"})
    assert joined.status_code == 200, joined.text
    bea = {"Authorization": f"Bearer {joined.json()['token']}"}
    assert joined.json()["user"]["role"] == "user"

    # Bea can sync but not manage users.
    assert real.get("/sync/pull?since=0", headers=bea).status_code == 200
    assert real.get("/users", headers=bea).status_code == 403

    promoted = real.post(f"/users/{user_id}/role", json={"role": "admin"}, headers=admin)
    assert promoted.json()["user"]["role"] == "admin"
    assert real.get("/users", headers=bea).status_code == 200

    # Bea can step Alex down, but not herself: that is the lockout nobody can undo (FR-USR-22, FR-USR-23).
    alex_id = real.get("/users", headers=admin).json()["users"][0]["id"]
    assert real.post(f"/users/{alex_id}/role", json={"role": "user"}, headers=bea).status_code == 200
    r = real.post(f"/users/{user_id}/role", json={"role": "user"}, headers=bea)
    assert r.status_code == 409
    assert r.json()["message"] == "you cannot drop your own Admin role; another Admin must do it"
    r = real.post(f"/users/{user_id}/deactivate", headers=bea)
    assert r.status_code == 409
    assert r.json()["message"] == "you cannot deactivate your own account; another Admin must do it"


def test_edit_user_over_http(real):
    admin = sign_in(real)
    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    user_id = invited["user_id"]
    bea_token = real.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"}
    ).json()["token"]
    bea = {"Authorization": f"Bearer {bea_token}"}

    edit_body = {"name": "Beatrice", "email": "beatrice@example.org"}
    edited = real.post(f"/users/{user_id}/edit", json=edit_body, headers=admin)
    assert edited.status_code == 200, edited.text
    assert edited.json()["user"]["name"] == "Beatrice"

    listed = next(u for u in real.get("/users", headers=admin).json()["users"] if u["id"] == user_id)
    assert listed["name"] == "Beatrice"
    assert listed["email"] == "beatrice@example.org"

    # A changed email does not sign the account out.
    assert real.get("/sync/bootstrap", headers=bea).status_code == 200

    clash = real.post(f"/users/{user_id}/edit", json={"email": "Alex@Example.org"}, headers=admin)
    assert clash.status_code == 409
    assert "email" in clash.json()["message"]

    assert real.post(f"/users/{user_id}/edit", json={}, headers=admin).status_code == 400

    # A User cannot edit anyone, including themself.
    assert real.post(f"/users/{user_id}/edit", json={"name": "Nope"}, headers=bea).status_code == 403


def test_deactivated_over_http(real):
    admin = sign_in(real)
    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    bea_token = real.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"}
    ).json()["token"]
    bea = {"Authorization": f"Bearer {bea_token}"}

    assert real.post(f"/users/{invited['user_id']}/deactivate", headers=admin).status_code == 200

    assert real.get("/sync/pull?since=0", headers=bea).json()["error"] == "deactivated"

    push = real.post("/sync/push", json={"device_id": "phone-b", "client_time": T0, "events": []}, headers=bea)
    assert push.status_code == 200, "the final push is accepted (FR-OFF-06)"
    again = real.post("/sync/push", json={"device_id": "phone-b", "client_time": T0, "events": []}, headers=bea)
    assert again.status_code == 401, "and it was the last thing that session could do"
    r = real.post("/auth/sign-in", json={"email": "bea@example.org", "password": "battery staple", "device_id": "p"})
    assert r.status_code == 403


def test_delete_my_account_over_http(real):
    """FR-USR-25. The last Admin is refused; anyone else is signed out and cannot sign back in."""
    admin = sign_in(real)
    r = real.post("/me/deactivate", headers=admin)
    assert r.status_code == 409
    assert r.json()["message"] == "you are the last Admin; make someone else an Admin first"

    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    real.post("/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"})
    bea = sign_in(real, email="bea@example.org", password="battery staple", device="laptop-b")

    assert real.post("/me/deactivate", headers=bea).status_code == 200
    assert real.get("/sync/bootstrap", headers=bea).status_code == 401
    r = real.post("/auth/sign-in", json={"email": "bea@example.org", "password": "battery staple", "device_id": "p"})
    assert r.status_code == 403
    assert real.post("/me/deactivate").status_code == 401

    assert real.post(f"/users/{invited['user_id']}/reactivate", headers=admin).status_code == 200
    sign_in(real, email="bea@example.org", password="battery staple", device="phone-c")


def test_sign_out(real):
    auth = sign_in(real)
    assert real.post("/auth/sign-out", headers=auth).status_code == 200
    assert real.get("/sync/bootstrap", headers=auth).status_code == 401


def test_reset_link_over_http(real):
    admin = sign_in(real)
    alex_id = real.get("/users", headers=admin).json()["users"][0]["id"]
    token = real.post(f"/users/{alex_id}/reset-link", headers=admin).json()["token"]
    r = real.post("/auth/redeem", json={"token": token, "password": "a new password", "device_id": "phone-z"})
    assert r.status_code == 200
    assert real.get("/sync/bootstrap", headers=admin).status_code == 401, "old sessions are revoked by a reset"
    sign_in(real, password="a new password")


def test_revoke_one_device_over_http(real):
    admin = sign_in(real)
    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    lost = real.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-lost"}
    )
    lost_auth = {"Authorization": f"Bearer {lost.json()['token']}"}
    assert real.get("/sync/pull?since=0", headers=lost_auth).status_code == 200

    devices = real.get(f"/users/{invited['user_id']}/devices", headers=admin).json()["devices"]
    assert [d["device_id"] for d in devices] == ["phone-lost"]

    r = real.post(f"/users/{invited['user_id']}/devices/phone-lost/revoke", headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["devices"] == []
    assert real.get("/sync/pull?since=0", headers=lost_auth).status_code == 401
    # The account is fine: another phone signs in.
    sign_in(real, email="bea@example.org", password="battery staple", device="phone-new")

    alex_id = real.get("/users", headers=admin).json()["users"][0]["id"]
    r = real.post(f"/users/{alex_id}/devices/phone-a/revoke", headers=admin)
    assert r.status_code == 409
    assert r.json()["message"] == "sign out instead"


def test_a_user_sees_and_manages_their_own_devices_over_http(real):
    admin = sign_in(real)
    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    joined = real.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"}
    ).json()
    bea = {"Authorization": f"Bearer {joined['token']}"}

    r = real.get(f"/users/{invited['user_id']}/devices", headers=bea)
    assert r.status_code == 200
    assert [d["device_id"] for d in r.json()["devices"]] == ["phone-b"]

    alex_id = real.get("/users", headers=admin).json()["users"][0]["id"]
    assert real.get(f"/users/{alex_id}/devices", headers=bea).status_code == 403


# --- the iPhone app's origin (NFR-DEP-11) ----------------------------------------------------

APP = {"Origin": "capacitor://localhost"}


def preflight(client, origin, method="POST", headers="authorization,content-type"):
    return client.options(
        "/sync/push",
        headers={"Origin": origin, "Access-Control-Request-Method": method, "Access-Control-Request-Headers": headers},
    )


def test_the_app_may_send_its_bearer_header(real):
    r = preflight(real, "capacitor://localhost")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "capacitor://localhost"
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"authorization", "content-type"} <= allowed
    assert "access-control-allow-credentials" not in r.headers


def test_the_app_may_send_its_version_header(real):
    """A preflight naming a header the server does not allow fails every request from the app (NFR-DEP-16)."""
    r = preflight(real, "capacitor://localhost", headers="authorization,content-type,x-gear-client")
    assert r.status_code == 200
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert "x-gear-client" in allowed


IPAD_APP_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"


def test_a_devices_label_and_version_come_from_its_requests(real):
    """FR-USR-32 to FR-USR-34: named at sign-in; an older build with no header still signs in and syncs."""
    app = {**APP, "User-Agent": IPAD_APP_UA, "X-Gear-Client": "ios 1.0.4 (450) abc1234"}
    r = real.post(
        "/auth/sign-in",
        headers=app,
        json={"email": "alex@example.org", "password": "correct horse", "device_id": "pad"},
    )
    assert r.status_code == 200
    auth = {**app, "Authorization": f"Bearer {r.json()['token']}"}
    old_build = {**APP, "User-Agent": IPAD_APP_UA, **sign_in(real, device="old-pad")}
    assert real.get("/sync/bootstrap", headers=old_build).status_code == 200

    alex_id = real.get("/users", headers=auth).json()["users"][0]["id"]
    devices = {d["device_id"]: d for d in real.get(f"/users/{alex_id}/devices", headers=auth).json()["devices"]}
    assert (devices["pad"]["label"], devices["pad"]["client_version"]) == ("iPad app", "ios 1.0.4 (450) abc1234")
    assert devices["old-pad"]["client_version"] is None
    assert devices["pad"]["last_seen_at"] is not None


def test_the_app_signs_in_and_syncs_cross_origin(real):
    r = real.post(
        "/auth/sign-in",
        headers=APP,
        json={"email": "alex@example.org", "password": "correct horse", "device_id": "iphone"},
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "capacitor://localhost"
    auth = {**APP, "Authorization": f"Bearer {r.json()['token']}"}
    r = real.get("/sync/bootstrap", headers=auth)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "capacitor://localhost"


def test_a_refusal_still_reaches_the_app(real):
    """Without the header the app would see a network error, and call it offline."""
    r = real.get("/sync/bootstrap", headers=APP)
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == "capacitor://localhost"


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost", "capacitor://evil"])
def test_no_other_origin_is_let_in(real, origin):
    assert preflight(real, origin).status_code == 400
    r = real.get("/sync/bootstrap", headers={"Origin": origin, **sign_in(real)})
    assert "access-control-allow-origin" not in r.headers


def test_the_app_may_upload_a_photo(real):
    """A photo goes up as a PUT with an image type, which no simple request covers."""
    r = preflight(real, "capacitor://localhost", method="PUT")
    assert r.status_code == 200
    assert "PUT" in r.headers["access-control-allow-methods"]


def test_a_crash_still_reaches_the_app(db_path):
    """Without the header the app would read a server bug as no signal."""
    app = create_app(db_path, authenticate)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("kaboom")

    crashing = TestClient(app, raise_server_exceptions=False)
    r = crashing.get("/boom", headers={**APP, **as_alice()})
    assert r.status_code == 500
    assert r.headers["access-control-allow-origin"] == "capacitor://localhost"


def test_the_app_may_send_no_other_header(real):
    assert preflight(real, "capacitor://localhost", headers="x-test-user").status_code == 400


def test_same_origin_calls_carry_no_cors_headers(real):
    r = real.get("/sync/bootstrap", headers=sign_in(real))
    assert not [h for h in r.headers if h.startswith("access-control-")]


# --- standing join links, over HTTP (FR-USR-19) -------------------------------------------


JOIN_LINK_TEMPLATE = "https://example.org/gear/join?link=TOKEN"


def test_a_standing_join_link_is_created_used_and_revoked_over_http(real):
    admin = sign_in(real)

    made = real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE}, headers=admin)
    assert made.status_code == 200, made.text
    body = made.json()
    assert body["url"] == f"https://example.org/gear/join?link={body['token']}"
    assert body["qr_svg"].startswith("<?xml")
    assert body["expires_at"] - body["created_at"] == 7 * 24 * HOUR_MS

    listed = real.get("/join-links", headers=admin).json()["links"]
    assert [line["id"] for line in listed] == [body["id"]]
    assert listed[0]["created_by_name"] == "Alex"
    assert "token" not in listed[0]

    joined = real.post("/join", json=join_body(body["token"], name="Bea", email="bea@example.org"))
    assert joined.status_code == 200, joined.text
    assert joined.json()["user"]["role"] == "user"
    bea = {"Authorization": f"Bearer {joined.json()['token']}"}
    assert real.get("/sync/bootstrap", headers=bea).status_code == 200

    revoked = real.post(f"/join-links/{body['id']}/revoke", headers=admin)
    assert revoked.json()["links"] == []

    refused = real.post("/join", json=join_body(body["token"], name="Cal", email="cal@example.org"))
    assert refused.status_code == 401
    assert refused.json()["message"] == "this link is not valid"


def test_a_join_link_is_labelled_at_creation_and_renamed_later_over_http(real):
    admin = sign_in(real)
    body = {"link": JOIN_LINK_TEMPLATE, "label": "Beaver leaders"}
    made = real.post("/join-links", json=body, headers=admin).json()
    assert made["label"] == "Beaver leaders"

    renamed = real.post(f"/join-links/{made['id']}/label", json={"label": "Cub leaders"}, headers=admin)
    assert renamed.status_code == 200, renamed.text
    assert [line["label"] for line in renamed.json()["links"]] == ["Cub leaders"]

    joined = real.post("/join", json=join_body(made["token"], name="Bea", email="bea@example.org"))
    assert joined.status_code == 200, "renaming does not spend the link"

    missing = real.post("/join-links/nope/label", json={"label": "Cub leaders"}, headers=admin)
    assert missing.status_code == 404


def test_a_join_link_can_be_created_with_no_expiry(real):
    admin = sign_in(real)
    made = real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE, "expiry_days": None}, headers=admin).json()
    assert made["expires_at"] is None
    listed = real.get("/join-links", headers=admin).json()["links"]
    assert listed[0]["expires_at"] is None


def join_body(token, name="Bea", email="bea@example.org", password="battery staple", device="phone-b"):
    return {"link": token, "name": name, "email": email, "password": password, "device_id": device}


def test_join_body_is_validated(real):
    admin = sign_in(real)
    made = real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE}, headers=admin).json()
    body = join_body(made["token"])
    del body["device_id"]
    r = real.post("/join", json=body)
    assert r.status_code == 400


def test_join_links_are_admin_only(real):
    admin = sign_in(real)
    invited = real.post("/users/invite", json={"name": "Bea", "email": "bea@example.org"}, headers=admin).json()
    bea_token = real.post(
        "/auth/redeem", json={"token": invited["token"], "password": "battery staple", "device_id": "phone-b"}
    ).json()["token"]
    bea = {"Authorization": f"Bearer {bea_token}"}
    assert real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE}, headers=bea).status_code == 403
    assert real.get("/join-links", headers=bea).status_code == 403
    assert real.post("/join-links/nope/revoke", headers=bea).status_code == 403
    assert real.post("/join-links/nope/label", json={"label": "Cubs"}, headers=bea).status_code == 403


def test_a_made_up_join_link_is_refused(real):
    r = real.post("/join", json=join_body("nope"))
    assert r.status_code == 401
    assert r.json()["message"] == "this link is not valid"


def test_an_email_already_in_use_gets_a_conflict_that_points_at_sign_in(real):
    admin = sign_in(real)
    made = real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE}, headers=admin).json()
    r = real.post("/join", json=join_body(made["token"], name="Someone", email="alex@example.org"))
    assert r.status_code == 409
    assert "sign in instead" in r.json()["message"]


def test_join_is_rate_limited_per_address_and_in_all(real):
    admin = sign_in(real)
    made = real.post("/join-links", json={"link": JOIN_LINK_TEMPLATE}, headers=admin).json()

    def attempt(n):
        return real.post("/join", json=join_body(made["token"], name=f"Person {n}", email=f"person{n}@example.org"))

    for n in range(5):
        assert attempt(n).status_code in (200, 409)
    refused = attempt(5)
    assert refused.status_code == 429
    assert refused.json()["error"] == "rate_limited"


# --- the built client ------------------------------------------------------------------


@pytest.fixture
def site(db_path, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<html><head><title>Gear Tracker</title>"
        '<meta name="apple-mobile-web-app-title" content="Gear" /></head>'
        "<body><h1>app</h1></body></html>"
    )
    manifest = {"name": "Gear Tracker", "short_name": "Gear", "display": "standalone"}
    (dist / "manifest.webmanifest").write_text(json.dumps(manifest))
    (dist / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.txt").write_text("no")
    return TestClient(create_app(db_path, authenticate=authenticate, static=dist))


def test_client_files_are_served_and_unknown_paths_fall_back_to_index(site):
    assert "<h1>app</h1>" in site.get("/").text
    assert site.get("/assets/app.js").text == "console.log(1)"
    assert "<h1>app</h1>" in site.get("/some/client/route").text


def test_client_serving_does_not_escape_its_directory(site):
    assert "<h1>app</h1>" in site.get("/../secret.txt").text
    assert "<h1>app</h1>" in site.get("/%2e%2e/secret.txt").text


def test_the_manifest_carries_the_group_name(site, db_path):
    # No group set yet: the build's own names stand.
    r = site.get("/manifest.webmanifest")
    assert r.headers["content-type"] == "application/manifest+json"
    assert r.headers["cache-control"] == "no-cache"
    assert r.json()["name"] == "Gear Tracker"

    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "setting", "group", "created", {"name": "10th Richmond"})

    body = site.get("/manifest.webmanifest").json()
    assert body["name"] == "10th Richmond Gear"
    assert body["short_name"] == "10th Richmond Gear"
    # Everything else the build wrote is untouched.
    assert body["display"] == "standalone"


def test_index_carries_the_group_name(site, db_path):
    # No group set yet: the build's own names stand.
    r = site.get("/")
    assert 'content="Gear"' in r.text
    assert "<title>Gear Tracker</title>" in r.text

    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "setting", "group", "created", {"name": "10th Richmond"})

    for path in ("/", "/some/client/route"):
        r = site.get(path)
        assert r.headers["cache-control"] == "no-cache"
        assert 'content="10th Richmond Gear"' in r.text
        assert "<title>10th Richmond · Gear Tracker</title>" in r.text


def test_api_routes_win_over_the_client(site):
    assert site.get("/sync/bootstrap").status_code == 401
    assert site.get("/sync/pull?since=0", headers={"X-Test-User": "u", "X-Test-Device": "d"}).status_code == 200


# --- codes ------------------------------------------------------------------------------


@pytest.fixture
def admin(db_path):
    """The header authenticator, with an Admin's headers ready to send."""
    return {"X-Test-User": "alice", "X-Test-Device": "phone-a", "X-Test-Role": "admin"}


def test_sheets_are_for_admins(client):
    r = client.post("/codes/sheets", json={"sheets": 1}, headers=as_alice())
    assert r.status_code == 403


def test_sheets_need_the_group_setting(client, admin, db_path):
    r = client.post("/codes/sheets", json={}, headers=admin)
    assert r.status_code == 409
    assert r.json()["message"] == "set the group name, site address and contact in Settings first"

    # Name and URL alone are not enough: a sticker is a public page, and it needs a way back to us.
    with open_db(db_path) as conn:
        events.append_server(
            conn, "alice", "setting", "group", "created", {"name": "10th Richmond", "code_url": "https://example.org"}
        )
    assert client.post("/codes/sheets", json={}, headers=admin).status_code == 409


def test_sheets_body_is_validated(client, admin):
    assert client.post("/codes/sheets", json={"sheets": 0}, headers=admin).status_code == 400
    assert client.post("/codes/sheets", json={"sheets": 11}, headers=admin).status_code == 400
    assert client.post("/codes/sheets", json={"sheets": "1"}, headers=admin).status_code == 400
    assert client.post("/codes/sheets", json={"layout": "round"}, headers=admin).status_code == 400


def test_a_sheet_of_codes(client, admin, db_path):
    with open_db(db_path) as conn:
        events.append_server(
            conn,
            "alice",
            "setting",
            "group",
            "created",
            {"name": "10th Richmond", "code_url": "https://example.org", "contact": "gear@example.org"},
        )

    r = client.post("/codes/sheets", json={}, headers=admin)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == 'attachment; filename="codes.pdf"'
    assert r.content.startswith(b"%PDF")

    with open_db(db_path) as conn:
        made = derived.snapshot(conn)["code"]
        actors = {row[0] for row in conn.execute("SELECT actor_id FROM events WHERE entity_type = 'code'")}
    assert len(made) == 32
    assert actors == {"alice"}
    code = next(iter(made))

    found = client.get(f"/codes/{code}", headers=as_alice())
    assert found.status_code == 200
    assert found.json()["code"] == code
    assert found.json()["item_id"] is None
    assert "server_time" in found.json()


def test_a_cards_sheet_makes_twelve_codes(client, admin, db_path):
    with open_db(db_path) as conn:
        events.append_server(
            conn,
            "alice",
            "setting",
            "group",
            "created",
            {"name": "10th Richmond", "code_url": "https://example.org", "contact": "gear@example.org"},
        )
    r = client.post("/codes/sheets", json={"sheets": 2, "layout": "cards"}, headers=admin)
    assert r.status_code == 200, r.text
    with open_db(db_path) as conn:
        assert len(derived.snapshot(conn)["code"]) == 24


def test_looking_up_a_code(client):
    assert client.get("/codes/ABCDEFGH23").status_code == 401
    assert client.get("/codes/not-a-code", headers=as_alice()).status_code == 400
    assert client.get("/codes/ABCDEFGH23", headers=as_alice()).status_code == 404


def test_releasing_a_code_makes_it_unassigned_and_reusable(client, db_path):
    """FR-TAG-14: scanning it again after a release finds it unassigned, and it can go on something else."""
    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "code", "ABCDEFGH23", "created", {})
    client.post(
        "/sync/push",
        json=push_body(
            event(entity_type="item", entity_id="item-1", type="created", payload={"name": "Tent"}),
            event(entity_type="item", entity_id="item-2", type="created", payload={"name": "Tarp"}, device_seq=2),
            event(
                entity_type="code",
                entity_id="ABCDEFGH23",
                type="code_bound",
                payload={"item_id": "item-1"},
                device_seq=3,
            ),
        ),
        headers=as_alice(),
    )
    assert client.get("/codes/ABCDEFGH23", headers=as_alice()).json()["item_id"] == "item-1"

    released = client.post(
        "/sync/push",
        json=push_body(
            event(entity_type="code", entity_id="ABCDEFGH23", type="code_released", payload={}, device_seq=4)
        ),
        headers=as_alice(),
    )
    assert released.json()["accepted"], released.json()
    assert client.get("/codes/ABCDEFGH23", headers=as_alice()).json()["item_id"] is None

    rebound = client.post(
        "/sync/push",
        json=push_body(
            event(
                entity_type="code",
                entity_id="ABCDEFGH23",
                type="code_bound",
                payload={"item_id": "item-2"},
                device_seq=5,
            )
        ),
        headers=as_alice(),
    )
    assert rebound.json()["accepted"], rebound.json()
    assert client.get("/codes/ABCDEFGH23", headers=as_alice()).json()["item_id"] == "item-2"


# --- inventory CSV ------------------------------------------------------------------------


def test_export_is_a_csv_for_any_signed_in_active_person(client):
    client.post("/sync/push", json=push_body(event(type="created", payload={"name": "Tent"})), headers=as_alice())

    r = client.get("/inventory.csv", headers=as_alice())

    assert r.status_code == 200
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    first_line = r.text.removeprefix("﻿").splitlines()[0]
    assert first_line.split(",") == inventory_csv.COLUMNS


def test_import_routes_are_for_admins(client, admin):
    body = "id,home\r\n"
    assert client.post("/inventory/import/preview", content=body, headers=as_alice()).status_code == 403
    assert client.post("/inventory/import", content=body, headers=as_alice()).status_code == 403
    assert client.post("/inventory/import/preview", content=body, headers=admin).status_code == 200
    assert client.post("/inventory/import", content=body, headers=admin).status_code == 200


def test_an_import_shows_up_in_the_next_bootstrap(client, admin):
    client.post("/sync/push", json=push_body(event(type="created", payload={"name": "Tent"})), headers=as_alice())

    body = "id,description\r\ntent-1,patched fly\r\n"
    r = client.post("/inventory/import", content=body, headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == 1

    booted = client.get("/sync/bootstrap", headers=as_alice()).json()
    assert booted["snapshot"]["item"]["tent-1"]["description"] == "patched fly"


# --- public -----------------------------------------------------------------------------


@pytest.fixture
def public(client, db_path):
    """A tent with a sticker on it, and a group that says how to reach it."""
    with open_db(db_path) as conn:
        events.append_server(
            conn,
            "alice",
            "setting",
            "group",
            "created",
            {"name": "10th Richmond", "code_url": "https://example.org", "contact": "gear@example.org"},
        )
        for code in ("AAAAAAAAAA", "BBBBBBBBBB"):
            events.append_server(conn, "alice", "code", code, "created", {})
    client.post(
        "/sync/push",
        json=push_body(
            event(
                entity_type="item",
                entity_id="item-1",
                type="created",
                payload={"name": "Tent 4", "description": "green, patched fly"},
            ),
            event(
                entity_type="code",
                entity_id="AAAAAAAAAA",
                type="code_bound",
                payload={"item_id": "item-1"},
                device_seq=2,
            ),
        ),
        headers=as_alice(),
    )
    return client


def test_a_stranger_sees_the_group_and_a_way_to_reach_us(public):
    r = public.get("/public/codes/AAAAAAAAAA")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["group"] == {"name": "10th Richmond", "contact": "gear@example.org"}


def test_the_public_page_carries_nothing_else(public):
    """The item is never named: scanning a sticker must not tell a stranger what it is (FR-PUB-01, NFR-SEC-03)."""
    r = public.get("/public/codes/AAAAAAAAAA")
    assert set(r.json()) == {"group", "server_time"}
    assert "Tent 4" not in r.text
    assert "patched fly" not in r.text


def test_a_printed_but_unbound_code_still_answers(public):
    r = public.get("/public/codes/BBBBBBBBBB")
    assert r.status_code == 200
    assert r.json()["group"]["name"] == "10th Richmond"


def test_the_public_route_refuses_a_code_that_is_not_ours(public):
    assert public.get("/public/codes/not-a-code").status_code == 400
    assert public.get("/public/codes/ZZZZZZZZZZ").status_code == 404


# --- found gear ------------------------------------------------------------------------------


def _request_from(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "client": peer, "headers": headers})


def test_client_address_ignores_a_forwarded_header_from_an_untrusted_peer():
    """A public peer, or one we cannot even parse, could put anything in the header (FR-PUB-04).

    8.8.8.8 is a real, globally-routable address, unlike the 203.0.113.0/24
    example range used elsewhere in this file for a "stranger's" address:
    that range is documentation-only, and Python's ipaddress module counts
    it as not globally reachable, the same bucket as our own proxy.
    """
    assert client_address(_request_from(("8.8.8.8", 1), "1.2.3.4, 5.6.7.8")) == "8.8.8.8"
    # "testclient" is what TestClient calls itself; it is not a parseable address either.
    assert client_address(_request_from(("testclient", 1), "1.2.3.4, 5.6.7.8")) == "testclient"


def test_client_address_trusts_the_last_hop_from_a_private_peer():
    """A peer this close is presumed to be our own proxy, so its header is believed (deploy.md)."""
    assert client_address(_request_from(("127.0.0.1", 1234), "1.2.3.4, 5.6.7.8")) == "5.6.7.8"


def report(client, code="AAAAAAAAAA", **body):
    return client.post(f"/public/codes/{code}/found", json={"note": "by the gate at Camp Byng", **body})


def client_at(client, address):
    """The same app, called as if from a different address.

    The rate limiters live in the app's own memory, so this has to be the
    same app object as `client` uses, not a fresh one from create_app - a
    fresh app would have fresh, untouched limiters and prove nothing. Its
    X-Forwarded-For is ignored (the peer here is public, not our proxy), so
    this is the only way a test can make a report land on a different
    address than the default client's.
    """
    return TestClient(client.app, client=(address, 50000))


def found_reports(public):
    snapshot = public.get("/sync/bootstrap", headers=as_alice()).json()["snapshot"]
    return list(snapshot.get("found_report", {}).values())


def test_a_found_report_lands_on_the_log_under_the_public_actor(public, db_path):
    r = report(public, contact="  finder@example.org ")
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"server_time"}

    [found] = found_reports(public)
    assert found["code"] == "AAAAAAAAAA"
    assert found["item_id"] == "item-1"
    assert found["note"] == "by the gate at Camp Byng"
    assert found["contact"] == "finder@example.org"
    with open_db(db_path) as conn:
        [stored] = [e for e in events.in_replay_order(conn) if e.entity_type == "found_report"]
    assert stored.actor_id == "public"
    assert stored.device_id == "server"


def test_a_found_reports_finder_is_not_a_person_to_filter_the_audit_by(public):
    assert report(public).status_code == 200
    assert "public" not in public.get("/audit", headers=as_admin()).json()["actors"]


def test_a_report_on_a_sticker_not_yet_on_anything_has_no_item(public):
    assert report(public, code="BBBBBBBBBB").status_code == 200
    [found] = found_reports(public)
    assert found["item_id"] is None


def test_a_report_needs_one_of_our_codes_and_a_note(public):
    assert report(public, code="not-a-code").status_code == 400
    assert report(public, code="ZZZZZZZZZZ").status_code == 404
    r = report(public, note="   ")
    assert r.status_code == 400
    assert r.json()["message"].startswith("note:")
    assert found_reports(public) == []


def test_a_filled_honeypot_is_thanked_and_dropped(public):
    assert report(public, website="http://spam.example").status_code == 200
    assert found_reports(public) == []


def test_one_address_gets_five_an_hour(public):
    for n in range(5):
        assert report(public, code="BBBBBBBBBB" if n % 2 else "AAAAAAAAAA").status_code == 200, n
    refused = report(public)
    assert refused.status_code == 429
    assert refused.json()["error"] == "rate_limited"
    assert refused.json()["message"] == "too many reports; try again later"
    # Someone else, at a different address, is not the same someone.
    assert report(client_at(public, "198.51.100.7"), code="BBBBBBBBBB").status_code == 200
    assert len(found_reports(public)) == 6


def test_one_sticker_gets_three_a_day(public):
    for n in range(3):
        assert report(client_at(public, f"203.0.113.{n}"), code="AAAAAAAAAA").status_code == 200
    assert report(client_at(public, "203.0.113.9"), code="AAAAAAAAAA").status_code == 429
    assert report(client_at(public, "203.0.113.9"), code="BBBBBBBBBB").status_code == 200


def test_a_report_refused_by_the_code_limit_does_not_spend_the_address_budget(public):
    """The three limiters used to be checked with `and`, which records as it goes; a report a
    later limiter refused had already spent the reporter's own address budget for nothing."""
    for n in range(3):
        assert report(client_at(public, f"203.0.113.{n}"), code="AAAAAAAAAA").status_code == 200
    fresh = client_at(public, "198.51.100.50")
    assert report(fresh, code="AAAAAAAAAA").status_code == 429, "the code's own limit, not this address's"
    assert report(fresh, code="BBBBBBBBBB").status_code == 200, "so this address still has its budget"


# --- the access log (docs/deploy.md) ----------------------------------------------------------


LINE = re.compile(r'^(?P<at>\S+) (?P<address>\S+) "(?P<request>[^"]+)" (?P<status>\d+) (?P<took>\d+)ms (?P<email>\S+)$')


@pytest.fixture
def access_log(caplog):
    """`gear_tracker.access` sets `propagate = False` so its lines only ever go to its own stdout
    handler (deploy.md); caplog's handler is attached to the root logger, so it never sees them
    without being attached here too."""
    logger = logging.getLogger("gear_tracker.access")
    caplog.set_level(logging.INFO, logger="gear_tracker.access")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


def access_lines(access_log):
    """Only the access logger's records: caplog also catches whatever else the app logs."""
    return [r.getMessage() for r in access_log.records if r.name == "gear_tracker.access"]


def one_line(access_log):
    """The single line written, with the two fields no test can predict checked and dropped.

    The time and the duration are asserted here, once, so every other test can
    compare a whole line against a string.
    """
    [line] = access_lines(access_log)
    fields = LINE.match(line)
    assert fields, line
    assert datetime.fromisoformat(fields["at"]).tzinfo is not None, "a local time, with its offset"
    return f'{fields["address"]} "{fields["request"]}" {fields["status"]} {fields["email"]}'


def test_a_signed_in_request_is_logged_with_the_callers_email(real, access_log):
    auth = sign_in(real)
    access_log.clear()  # sign_in is itself a public request; start clean for the one under test

    real.get("/sync/bootstrap", headers=auth)

    assert one_line(access_log) == 'testclient "GET /sync/bootstrap" 200 alex@example.org'


def test_an_unauthenticated_request_is_logged_with_a_dash_for_email(real, access_log):
    real.get("/sync/bootstrap")

    assert one_line(access_log) == 'testclient "GET /sync/bootstrap" 401 -'


def test_a_public_request_is_logged_with_a_dash_for_email(real, access_log):
    real.get("/public/codes/AAAAAAAAAA")

    assert one_line(access_log) == 'testclient "GET /public/codes/AAAAAAAAAA" 404 -'


def test_a_caller_with_no_account_row_still_gets_a_log_line(client, access_log):
    """The fake Principal `authenticate` (above) returns has no row in `accounts`; the log line
    still gets written, with `-` standing in for the email that could not be found."""
    client.get("/sync/bootstrap", headers=as_alice())

    assert one_line(access_log) == 'testclient "GET /sync/bootstrap" 200 -'


def test_the_time_is_local_and_the_duration_is_milliseconds(real, access_log):
    real.get("/sync/bootstrap")

    [line] = access_lines(access_log)
    fields = LINE.match(line)
    assert fields, line
    at = datetime.fromisoformat(fields["at"])
    assert at.utcoffset() == datetime.now().astimezone().utcoffset(), "this machine's offset, not UTC"
    assert abs((at - datetime.now().astimezone()).total_seconds()) < 60, "when the request happened"
    assert int(fields["took"]) < 10_000, "how long it took, in ms"


def test_the_query_string_is_logged(client, access_log):
    """Uvicorn's own line had it, and `since` is what tells a first pull from a later one."""
    client.get("/sync/pull?since=0", headers=as_alice())

    assert one_line(access_log) == 'testclient "GET /sync/pull?since=0" 200 -'


@pytest.mark.parametrize("key", ["token", "link"])
def test_a_secret_in_the_query_string_is_kept_out_of_the_log(client, access_log, key):
    """An invite or reset link is /join?token=... and a standing one /join?link=... (FR-USR-12,
    FR-USR-19). Both are client routes this server answers, and either value sets a password."""
    client.get(f"/join?{key}=SECRET-TOKEN")

    logged = one_line(access_log)
    assert f"{key}=[redacted]" in logged
    assert "SECRET-TOKEN" not in logged


def test_a_request_that_crashes_is_still_logged(db_path, access_log):
    """An unhandled exception reaches no exception handler, so the middleware has to write the
    line on the way out or the requests most worth reading about are the only ones missing."""
    app = create_app(db_path, authenticate)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("kaboom")

    crashing = TestClient(app, raise_server_exceptions=False)
    assert crashing.get("/boom", headers=as_alice()).status_code == 500

    assert one_line(access_log) == 'testclient "GET /boom" 500 -'


def test_the_health_check_is_not_logged(real, access_log):
    """The container asks once a minute, forever (Dockerfile); logging it would bury the rest."""
    assert real.get("/health").json() == {"ok": True}

    assert access_lines(access_log) == []


def test_the_assistants_calls_name_the_person_behind_them(real, access_log):
    """/mcp authenticates itself rather than through the `principal` dependency, so it has to set
    the email itself; every assistant write is recorded as a person (FR-MCP-01)."""
    auth = sign_in(real)
    made = real.post("/assistant/connect", headers=auth).json()
    access_log.clear()

    with real as connected:
        rpc = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        rpc["Authorization"] = f"Bearer {made['token']}"
        answered = connected.post("/mcp", headers=rpc, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert answered.status_code == 200

    assert one_line(access_log) == 'testclient "POST /mcp" 200 alex@example.org'


# --- the log files (NFR-OPS-06) ---------------------------------------------------------------


@pytest.fixture
def output():
    """Standing in for stderr, which under pytest is a capture that closes between phases."""
    return io.StringIO()


@pytest.fixture
def log_files(db_path, output):
    """The handlers main() installs, taken off again so one test's lines do not reach the next."""
    before = list(access_logger.handlers), list(logging.getLogger().handlers)
    log_to_files(db_path, output)
    yield db_path.parent / "logs"
    for logger, kept in zip((access_logger, logging.getLogger()), before, strict=True):
        for handler in [h for h in logger.handlers if h not in kept]:
            logger.removeHandler(handler)
            handler.close()


def test_the_access_log_is_written_to_a_file_as_well_as_the_output(log_files, client, access_log):
    client.get("/sync/bootstrap", headers=as_alice())

    [line] = (log_files / ACCESS_LOG).read_text().splitlines()
    assert [line] == access_lines(access_log), "the same line, not a second shape of one"
    assert '"GET /sync/bootstrap" 200' in line


def test_a_crash_puts_the_traceback_and_the_request_in_the_error_log(log_files, db_path):
    """The access line says a request 500ed. This says why, which is the part worth keeping."""
    app = create_app(db_path, authenticate)

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("kaboom")

    TestClient(app, raise_server_exceptions=False).get("/boom", headers=as_alice())

    errors = (log_files / ERROR_LOG).read_text()
    assert "GET /boom crashed" in errors
    assert "RuntimeError: kaboom" in errors
    assert "Traceback (most recent call last)" in errors


def test_a_warning_from_any_module_reaches_the_error_log(log_files):
    """Nothing configures the root logger otherwise, so these fall back to stderr with no time."""
    logging.getLogger("gear_tracker.calendars").warning("calendar feed %s could not be fetched", "feed-1")

    [line] = (log_files / ERROR_LOG).read_text().splitlines()
    at, level, name, message = line.split(" ", 3)
    assert datetime.fromisoformat(at).tzinfo is not None, "a local time, with its offset"
    assert (level, name, message) == ("WARNING", "gear_tracker.calendars", "calendar feed feed-1 could not be fetched")


def test_a_warning_still_reaches_the_output_so_docker_logs_keep_it(log_files, output):
    logging.getLogger("gear_tracker.somewhere").warning("the feed at %s did not answer", "example.org")

    [line] = output.getvalue().splitlines()
    assert line.endswith("WARNING gear_tracker.somewhere the feed at example.org did not answer")
    assert [line] == (log_files / ERROR_LOG).read_text().splitlines(), "the same line in both"


def test_a_librarys_chatter_stays_out_of_the_error_log(log_files):
    """The libraries under us log at INFO, and a record that passed its own logger reaches the
    root handler whatever root is set to. The file is for what went wrong."""
    logging.getLogger("mcp.server.streamable_http_manager").info("session manager started")

    assert (log_files / ERROR_LOG).read_text() == ""


def test_the_access_log_stays_out_of_the_error_log(log_files, client):
    """`gear_tracker.access` does not propagate, or every request would be an error line too."""
    client.get("/sync/bootstrap", headers=as_alice())

    assert (log_files / ERROR_LOG).read_text() == ""


def test_the_files_roll_over_daily_and_keep_a_month(log_files):
    """Rotation is the handler's, not ours. This pins the settings it was given."""
    ours = [h for h in logging.getLogger().handlers + access_logger.handlers if isinstance(h, DailyLog)]
    assert sorted(Path(h.baseFilename).name for h in ours) == [ACCESS_LOG, ERROR_LOG]
    for handler in ours:
        assert (handler.when, handler.backupCount) == ("MIDNIGHT", 30)


# --- guessing passwords (NFR-SEC-12, NFR-SEC-18, FR-USR-29) ----------------------------------------


def wrong(client, email="alex@example.org"):
    return client.post("/auth/sign-in", json={"email": email, "password": "wrong guess", "device_id": "phone-a"})


def test_a_locked_account_is_a_429_the_client_can_tell_apart(real):
    codes = [wrong(real).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 401, 429]
    r = real.post("/auth/sign-in", json={"email": "alex@example.org", "password": "correct horse", "device_id": "p"})
    assert r.status_code == 429
    assert r.json()["error"] == "locked"
    assert r.json()["message"] == "Too many attempts. Try again in 15 minutes."


def test_one_address_gets_thirty_attempts_in_fifteen_minutes(real):
    # A different email each time, so no lock gets in the way: this is the address's limit.
    codes = [wrong(real, f"guess{n}@example.org").status_code for n in range(31)]
    assert codes[:30] == [401] * 30
    assert codes[30] == 429
    assert wrong(client_at(real, "203.0.113.9"), "guess@example.org").status_code == 401


def test_the_address_limit_is_checked_before_any_hashing(real, counting):
    for n in range(30):
        wrong(real, f"guess{n}@example.org")
    before = counting.verified
    r = sign_in_raw(real)
    assert counting.verified == before
    assert r.status_code == 429
    assert r.json()["error"] == "rate_limited"
    assert r.json()["message"] == "Too many attempts from this network. Try again in 15 minutes."


def test_right_passwords_do_not_count_toward_the_address_limit(real):
    """A hall full of people on one Wi-Fi all signing in."""
    assert [sign_in_raw(real).status_code for _ in range(35)] == [200] * 35
    assert [wrong(real, f"guess{n}@example.org").status_code for n in range(31)] == [401] * 30 + [429]


def sign_in_raw(client, email="alex@example.org", password="correct horse"):
    return client.post("/auth/sign-in", json={"email": email, "password": password, "device_id": "phone-a"})


def test_a_long_password_is_refused_before_it_is_hashed(real):
    r = sign_in_raw(real, password="x" * 257)
    assert r.status_code == 400
    assert r.json()["message"].startswith("password:")


def test_an_admin_unlocks_an_account_and_the_list_shows_it(real):
    auth = sign_in(real)
    invited = real.post("/users/invite", headers=auth, json={"name": "Bea", "email": "bea@example.org"}).json()
    for _ in range(5):
        wrong(real, "bea@example.org")
    bea = next(u for u in real.get("/users", headers=auth).json()["users"] if u["id"] == invited["user_id"])
    assert bea["locked_until"] is not None

    r = real.post(f"/users/{invited['user_id']}/unlock", headers=auth)
    assert r.status_code == 200, r.text
    bea = next(u for u in real.get("/users", headers=auth).json()["users"] if u["id"] == invited["user_id"])
    assert bea["locked_until"] is None


def test_only_an_admin_unlocks(client):
    assert client.post("/users/someone/unlock", headers=as_alice()).status_code == 403


def test_a_common_password_is_refused_with_its_own_code(real):
    auth = sign_in(real)
    invited = real.post("/users/invite", headers=auth, json={"name": "Bea", "email": "bea@example.org"}).json()
    r = real.post("/auth/redeem", json={"token": invited["token"], "password": "password123", "device_id": "p"})
    assert r.status_code == 400
    assert r.json()["error"] == "common_password"


# --- the failed sign-in log (NFR-SEC-11) ------------------------------------------------------


@pytest.fixture
def failures(db_path):
    """Where a refused sign-in is written: under logs/, as it is in the data directory."""
    return db_path.parent / "logs" / "failed-sign-ins.log"


def lines_in(path):
    return path.read_text().splitlines() if path.exists() else []


def test_a_wrong_password_is_recorded_with_the_address_and_the_email(real, failures):
    real.post("/auth/sign-in", json={"email": "alex@example.org", "password": "wrong", "device_id": "phone-a"})

    [line] = lines_in(failures)
    at, address, email, reason = line.split(" ")
    assert datetime.fromisoformat(at).tzinfo is not None, "a local time, with its offset"
    assert (address, email, reason) == ("testclient", "alex@example.org", "unauthorized")


def test_an_email_with_no_account_is_recorded_too(real, failures):
    """Spraying addresses that do not exist is the shape of an attack that a per-account count
    would miss, so the attempt is recorded whether or not the account is real."""
    real.post("/auth/sign-in", json={"email": "nobody@example.org", "password": "guess", "device_id": "phone-a"})

    assert [line.split(" ")[2:] for line in lines_in(failures)] == [["nobody@example.org", "unauthorized"]]


def test_the_email_is_recorded_lowercased(real, failures):
    real.post("/auth/sign-in", json={"email": "Alex@Example.ORG", "password": "wrong", "device_id": "phone-a"})

    assert lines_in(failures)[0].split(" ")[2] == "alex@example.org"


def test_a_deactivated_account_says_so_rather_than_wrong_password(real, db_path, failures):
    """The password was right. Reading it as a guess would send an Admin looking for an attacker."""
    with open_db(db_path) as conn:
        sam = accounts.install_admin(conn, "Sam", "sam@example.org", "also correct")
    real.post(f"/users/{sam}/deactivate", headers=sign_in(real))

    real.post("/auth/sign-in", json={"email": "sam@example.org", "password": "also correct", "device_id": "phone-b"})

    assert lines_in(failures)[0].split(" ")[3] == "deactivated"


def test_a_sign_in_that_works_writes_nothing(real, failures):
    sign_in(real)

    assert lines_in(failures) == []


def test_every_attempt_is_kept_not_just_the_last(real, failures):
    for n in range(3):
        real.post("/auth/sign-in", json={"email": "alex@example.org", "password": f"no{n}", "device_id": "phone-a"})

    assert len(lines_in(failures)) == 3


def test_the_client_address_is_the_one_the_rate_limits_use(real, failures):
    """A proxy's X-Forwarded-For, trusted the same way as everywhere else (FR-PUB-04), or the log
    would name the proxy on every line once this is deployed behind one."""
    behind = client_at(real, "127.0.0.1")
    behind.post(
        "/auth/sign-in",
        json={"email": "alex@example.org", "password": "wrong", "device_id": "phone-a"},
        headers={"X-Forwarded-For": "203.0.113.9"},
    )

    assert lines_in(failures)[0].split(" ")[1] == "203.0.113.9"


def test_the_file_turns_over_at_midnight(db_path, failures):
    """A day-old file is moved aside under its date when the next attempt arrives, and today's starts fresh."""
    with open_db(db_path) as conn:
        accounts.create_admin(conn, "Alex", "alex@example.org", "correct horse")
    failures.parent.mkdir(parents=True, exist_ok=True)
    failures.write_text("yesterday's line\n")
    yesterday = datetime.combine(date.today() - timedelta(days=1), datetime.min.time().replace(hour=12)).timestamp()  # noqa: DTZ011
    os.utime(failures, (yesterday, yesterday))

    TestClient(create_app(db_path)).post(
        "/auth/sign-in", json={"email": "alex@example.org", "password": "wrong", "device_id": "phone-a"}
    )

    [rolled] = [p for p in failures.parent.iterdir() if p != failures]
    assert rolled.name == f"{failures.name}.{datetime.fromtimestamp(yesterday):%Y-%m-%d}"  # noqa: DTZ006
    assert lines_in(rolled) == ["yesterday's line"]
    assert len(lines_in(failures)) == 1
    log = FailedSignIns(failures)
    assert (log.when, log.backupCount) == ("MIDNIGHT", 30)


@pytest.fixture
def vancouver(monkeypatch):
    monkeypatch.setenv("TZ", "America/Vancouver")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def local(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-11-01 00:30", "2026-11-02 00:00"),
        ("2026-11-01 01:30", "2026-11-02 00:00"),
        ("2026-11-01 10:00", "2026-11-02 00:00"),
        ("2027-03-14 01:30", "2027-03-15 00:00"),
        ("2027-03-14 10:00", "2027-03-15 00:00"),
        ("2026-06-10 10:00", "2026-06-11 00:00"),
    ],
)
def test_the_log_turns_over_at_local_midnight_across_a_clock_change(vancouver, tmp_path, now, expected):
    log = DailyLog(tmp_path / "x.log", delay=True)

    assert log.computeRollover(int(local(now))) == local(expected)


@pytest.mark.parametrize(
    ("written", "rolled_on", "named"),
    [
        ("2026-10-31 10:00", "2026-11-01 10:00", "2026-10-31"),
        ("2026-11-01 10:00", "2026-11-02 10:00", "2026-11-01"),
        ("2027-03-14 10:00", "2027-03-15 10:00", "2027-03-14"),
    ],
)
def test_a_rolled_log_is_named_for_the_day_it_covers(vancouver, monkeypatch, tmp_path, written, rolled_on, named):
    path = tmp_path / "x.log"
    path.write_text("line\n")
    os.utime(path, (local(written), local(written)))
    log = DailyLog(path)
    monkeypatch.setattr(time, "time", lambda: local(rolled_on))

    log.doRollover()
    log.close()

    assert (tmp_path / f"x.log.{named}").read_text() == "line\n"


def test_a_rolled_log_is_named_for_its_day_where_the_clock_skips_midnight(monkeypatch, tmp_path):
    monkeypatch.setenv("TZ", "America/Santiago")
    time.tzset()
    try:
        zone = ZoneInfo("America/Santiago")
        day = date(2026, 8, 1)
        while datetime.fromtimestamp(datetime.combine(day, datetime.min.time(), zone).timestamp(), zone).hour == 0:
            day += timedelta(days=1)
        before = day - timedelta(days=1)
        path = tmp_path / "x.log"
        path.write_text("line\n")
        written = datetime.combine(before, datetime.min.time().replace(hour=12)).timestamp()
        os.utime(path, (written, written))
        log = DailyLog(path)
        monkeypatch.setattr(time, "time", lambda: written + 86_400)

        log.doRollover()
        log.close()

        assert (tmp_path / f"x.log.{before:%Y-%m-%d}").exists()
    finally:
        monkeypatch.undo()
        time.tzset()


def test_old_rolled_logs_are_deleted_past_the_keep_limit(tmp_path):
    path = tmp_path / "x.log"
    path.write_text("line\n")
    start = date(2026, 1, 1)
    days = [start + timedelta(days=n) for n in range(KEEP_LOG_DAYS + 1)]
    for day in days:
        (tmp_path / f"x.log.{day:%Y-%m-%d}").write_text("old\n")
    log = DailyLog(path)

    log.doRollover()
    log.close()

    kept = sorted(p.name for p in tmp_path.glob("x.log.*"))
    assert len(kept) == KEEP_LOG_DAYS
    assert f"x.log.{days[0]:%Y-%m-%d}" not in kept
    assert f"x.log.{days[1]:%Y-%m-%d}" not in kept


def test_a_log_that_cannot_be_written_does_not_break_signing_in(real, db_path, failures):
    """A full disk, or a read-only mount. The sign-in was refused and stays refused."""
    failures.mkdir()  # a directory where the file goes: opening it to append raises OSError

    refused = real.post(
        "/auth/sign-in", json={"email": "alex@example.org", "password": "wrong", "device_id": "phone-a"}
    )

    assert refused.status_code == 401


# --- the privacy policy (FR-PUB-07) -----------------------------------------------------------


def set_group(db_path, name):
    with open_db(db_path) as conn:
        events.append_server(conn, "alice", "setting", "group", "created", {"name": name})


def test_the_privacy_policy_opens_signed_out_and_names_the_group_and_its_mail(site, db_path):
    """Served by the server, ahead of the client's catch-all: an outside link has no script to run it."""
    set_group(db_path, "10th Richmond")
    with open_db(db_path) as conn:
        mail.save(conn, mail.MailSettings(host="smtp.example.org", from_address="gear@example.org"))

    page = site.get("/privacy")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "<h1>app</h1>" not in page.text
    assert "10th Richmond uses Gear Tracker" in page.text
    assert 'href="mailto:gear@example.org"' in page.text


def test_with_no_mail_set_up_the_policy_says_to_ask_the_leaders(site, db_path):
    """The group's own contact (FR-PUB-01) is not used: the policy names only the mail address."""
    with open_db(db_path) as conn:
        events.append_server(
            conn, "alice", "setting", "group", "created", {"name": "10th Richmond", "contact": "604-555-0100"}
        )

    page = site.get("/privacy").text

    assert "mailto:" not in page
    assert "contact the group's leaders" in page


def test_the_policy_reads_without_a_group_name_and_escapes_one(site, db_path):
    assert "The group uses Gear Tracker" in site.get("/privacy").text

    set_group(db_path, "<b>Scouts</b>")

    assert "&lt;b&gt;Scouts&lt;/b&gt; uses Gear Tracker" in site.get("/privacy").text


def test_a_lock_is_recorded_as_locked(real, failures):
    for _ in range(6):
        wrong(real)

    reasons = [line.split(" ")[3] for line in lines_in(failures)]
    assert reasons == ["unauthorized"] * 4 + ["locked"] * 2
