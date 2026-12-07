"""The log, against the real database."""

from __future__ import annotations

import sqlite3

import pytest

from gear_tracker.db import connect
from gear_tracker.events import (
    ENTITY_TYPES,
    Rejected,
    append,
    append_server,
    get,
    in_replay_order,
    is_https,
    since,
    validate,
)
from gear_tracker.ulid import new_ulid
from tests.factories import T0, incoming


def test_seq_is_assigned_on_insert_and_climbs(db):
    a = append(db, incoming(device_seq=1), received_at=T0)
    b = append(db, incoming(device_seq=2), received_at=T0)
    assert (a.seq, b.seq) == (1, 2)


def test_append_is_idempotent_on_id(db):
    e = incoming()
    first = append(db, e, received_at=T0)
    again = append(db, e, received_at=T0 + 60_000)

    assert again == first
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_a_retry_after_a_conflicting_device_seq_still_finds_its_row(db):
    """Idempotency is checked before device_seq, so a replayed batch never rejects its own events."""
    e1 = incoming(device_seq=1)
    e2 = incoming(device_seq=2)
    append(db, e1, received_at=T0)
    append(db, e2, received_at=T0)

    assert append(db, e1, received_at=T0).id == e1["id"]


def test_device_seq_must_climb(db):
    append(db, incoming(device_seq=5), received_at=T0)

    with pytest.raises(Rejected, match="not above the last seen, 5"):
        append(db, incoming(device_seq=5), received_at=T0)
    with pytest.raises(Rejected, match="not above"):
        append(db, incoming(device_seq=4), received_at=T0)
    # Gaps are allowed: a rejected event must not wedge the ones behind it (NFR-DATA-01).
    assert append(db, incoming(device_seq=9), received_at=T0).device_seq == 9


def test_device_seq_is_per_device(db):
    append(db, incoming(device_id="phone-a", device_seq=1), received_at=T0)
    assert append(db, incoming(device_id="phone-b", device_seq=1), received_at=T0).device_seq == 1


def test_a_rejection_leaves_the_database_untouched(db):
    with pytest.raises(Rejected):
        append(db, incoming(entity_type="spaceship"), received_at=T0)
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    assert not db.in_transaction


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("id", "not-a-ulid", "ULID"),
        ("entity_type", "spaceship", "entity_type"),
        ("entity_id", "", "entity_id"),
        ("type", "teleported", "does not match any of the expected tags"),
        ("actor_id", "", "actor_id"),
        ("device_id", None, "device_id"),
        ("device_seq", 0, "device_seq"),
        ("device_seq", "1", "device_seq"),
        ("device_seq", True, "device_seq"),
        ("occurred_at", "2025-09-01", "occurred_at"),
        ("clock_offset", 1.5, "clock_offset"),
        ("payload", [], "payload"),
    ],
)
def test_rejects_malformed_events(db, field, value, reason):
    with pytest.raises(Rejected, match=reason):
        append(db, incoming(**{field: value}), received_at=T0)


def test_movement_events_apply_only_to_items(db):
    with pytest.raises(Rejected, match="only to items"):
        append(
            db,
            incoming(entity_type="user", entity_id="alice", type="checked_out", payload={"holder_id": "bob"}),
            received_at=T0,
        )


def test_every_entity_type_is_on_the_log(db):
    # A note is the one event every entity takes; a field change is judged per entity.
    for n, entity_type in enumerate(sorted(ENTITY_TYPES), start=1):
        e = incoming(entity_type=entity_type, entity_id=f"{entity_type}-1", device_seq=n)
        e.update(type="note_added", payload={"text": "hello"})
        append(db, e, received_at=T0)
    types = {r["entity_type"] for r in db.execute("SELECT entity_type FROM events")}
    assert types == ENTITY_TYPES


def test_a_category_is_created_like_a_location():
    """A device may write one, as with a location (FR-SET-07)."""
    validate(incoming(entity_type="category", entity_id="cat-1", type="created", payload={"name": "Tents"}))


def test_stored_row_round_trips(db):
    e = incoming(payload={"field": "name", "value": "Tent, 4 person", "old": "Tent", "note": None})
    stored = append(db, e, received_at=T0 + 5)

    assert get(db, e["id"]) == stored
    assert stored.payload == e["payload"]
    assert stored.received_at == T0 + 5
    assert stored.occurred_at == T0


# --- clamp wiring -----------------------------------------------------------


def test_effective_at_is_clamped_to_arrival(db):
    stored = append(db, incoming(occurred_at=T0 + 10_000), received_at=T0)
    assert stored.effective_at == T0
    assert stored.occurred_at == T0 + 10_000, "the raw reading is kept"


def test_effective_at_applies_the_offset(db):
    stored = append(db, incoming(occurred_at=T0, clock_offset=-3_000), received_at=T0)
    assert stored.effective_at == T0 - 3_000


def test_effective_at_never_precedes_the_devices_previous_event(db):
    first = append(db, incoming(device_seq=1, occurred_at=T0 + 1_000), received_at=T0 + 1_000)
    second = append(db, incoming(device_seq=2, occurred_at=T0), received_at=T0 + 2_000)

    assert second.effective_at == first.effective_at
    assert second.occurred_at == T0


def test_the_floor_is_the_same_devices_event_not_another_devices(db):
    append(db, incoming(device_id="phone-a", device_seq=1, occurred_at=T0 + 5_000), received_at=T0 + 5_000)
    other = append(db, incoming(device_id="phone-b", device_seq=1, occurred_at=T0), received_at=T0 + 5_000)
    assert other.effective_at == T0


# --- append-only -------------------------------------------------------------


def test_no_update_path_exists(db):
    append(db, incoming(), received_at=T0)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("UPDATE events SET payload = '{}'")


def test_no_delete_path_exists(db):
    append(db, incoming(), received_at=T0)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM events")
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_seq_is_never_reused_even_if_a_row_could_vanish(db_path):
    """AUTOINCREMENT: the cursor outlives whatever happens to the rows."""
    with connect(db_path) as conn:
        assert "AUTOINCREMENT" in conn.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0]


# --- reading it back ----------------------------------------------------------


def test_replay_order_is_effective_at_then_device_then_device_seq(db):
    # Arrival order is deliberately not replay order.
    append(db, incoming(device_id="b", device_seq=1, occurred_at=T0 + 2), received_at=T0 + 10)
    append(db, incoming(device_id="a", device_seq=1, occurred_at=T0 + 2), received_at=T0 + 10)
    append(db, incoming(device_id="a", device_seq=2, occurred_at=T0 + 2), received_at=T0 + 10)
    append(db, incoming(device_id="c", device_seq=1, occurred_at=T0 + 1), received_at=T0 + 10)

    keys = [(e.device_id, e.device_seq) for e in in_replay_order(db)]
    assert keys == [("c", 1), ("a", 1), ("a", 2), ("b", 1)]


def test_replay_order_can_be_sliced_to_one_entity(db):
    append(db, incoming(entity_id="tent-1", device_seq=1), received_at=T0)
    append(db, incoming(entity_id="tent-2", device_seq=2), received_at=T0)
    append(db, incoming(entity_id="tent-1", device_seq=3), received_at=T0)

    assert [e.device_seq for e in in_replay_order(db, "item", "tent-1")] == [1, 3]


def test_since_is_a_cursor_over_seq(db):
    for n in range(1, 6):
        append(db, incoming(device_seq=n), received_at=T0)

    page = since(db, cursor=2, limit=2)
    assert [e.seq for e in page] == [3, 4]
    assert [e.seq for e in since(db, cursor=4)] == [5]
    assert since(db, cursor=5) == []


def test_seq_order_is_commit_order_not_time_order(db):
    """An event that arrives late with an early timestamp still lands after the cursor."""
    append(db, incoming(device_id="a", device_seq=1, occurred_at=T0 + 100), received_at=T0 + 100)
    late = append(db, incoming(device_id="b", device_seq=1, occurred_at=T0), received_at=T0 + 200)

    assert late.seq == 2
    assert [e.seq for e in since(db, cursor=1)] == [2]
    assert [e.seq for e in in_replay_order(db)] == [2, 1]


# --- shaped payloads: repairs, reservations, found reports -----------------------------------


def created(entity_type: str, payload: dict) -> dict:
    return incoming(entity_type=entity_type, entity_id=f"{entity_type}-1", type="created", payload=payload)


def test_a_repair_ticket_names_its_item_and_the_fault():
    validate(created("repair", {"item_id": "tent-1", "description": "zipper broken"}))
    with pytest.raises(Rejected, match="item_id: Field required"):
        validate(created("repair", {"description": "zipper broken"}))
    with pytest.raises(Rejected, match="description: must not be blank"):
        validate(created("repair", {"item_id": "tent-1", "description": ""}))


def test_a_repair_state_is_one_of_four():
    change = incoming(entity_type="repair", entity_id="rep-1", payload={"field": "state", "value": "open", "old": None})
    validate(change)
    change["payload"]["value"] = "fixed"
    with pytest.raises(Rejected, match="state must be one of open, in_progress, resolved, wont_fix"):
        validate(change)


def test_a_reservation_has_an_event_and_days_in_order():
    base = {"event": "Fall Camp", "starts": "2026-10-02", "ends": "2026-10-04"}
    validate(created("reservation", base))
    validate(created("reservation", {**base, "items": ["tent-1"], "generics": [{"item_id": "t", "quantity": 2}]}))
    with pytest.raises(Rejected, match="ends before it starts"):
        validate(created("reservation", {**base, "ends": "2026-10-01"}))
    with pytest.raises(Rejected, match="starts: String should match pattern"):
        validate(created("reservation", {**base, "starts": "Oct 2"}))
    with pytest.raises(Rejected, match=r"generics\.0\.quantity"):
        validate(created("reservation", {**base, "generics": [{"item_id": "t", "quantity": 0}]}))


def test_an_edit_keeps_an_event_name():
    edit = {"field": "event", "value": "Spring Camp", "old": "Fall Camp"}
    validate(incoming(entity_type="reservation", entity_id="res-1", payload=edit))
    for blank in ("", "   "):
        with pytest.raises(Rejected, match="event: must not be blank"):
            validate(incoming(entity_type="reservation", entity_id="res-1", payload={**edit, "value": blank}))


def test_an_edit_keeps_a_ticket_description():
    edit = {"field": "description", "value": "zipper broken", "old": "torn"}
    validate(incoming(entity_type="repair", entity_id="rep-1", payload=edit))
    for blank in ("", "   "):
        with pytest.raises(Rejected, match="description: must not be blank"):
            validate(incoming(entity_type="repair", entity_id="rep-1", payload={**edit, "value": blank}))


def test_a_reservations_gear_list_is_edited_one_line_at_a_time():
    """A whole-list write would drop the extra the other phone added (FR-RES-07)."""
    line = incoming(entity_type="reservation", entity_id="res-1", type="item_added", payload={"item_id": "tent-1"})
    validate(line)
    validate({**line, "type": "item_removed"})
    validate({**line, "type": "quantity_changed", "payload": {"item_id": "tarp", "quantity": 0}})

    with pytest.raises(Rejected, match="the gear list is edited one line at a time"):
        validate(
            incoming(
                entity_type="reservation", entity_id="res-1", payload={"field": "items", "value": [], "old": ["t"]}
            )
        )
    with pytest.raises(Rejected, match="the gear list is edited one line at a time"):
        validate(
            incoming(
                entity_type="reservation", entity_id="res-1", payload={"field": "generics", "value": [], "old": []}
            )
        )
    with pytest.raises(Rejected, match="item_added applies only to reservations"):
        validate({**line, "entity_type": "item"})
    with pytest.raises(Rejected, match="quantity: Input should be greater than or equal to 0"):
        validate({**line, "type": "quantity_changed", "payload": {"item_id": "tarp", "quantity": -1}})


def test_a_movements_event_is_corrected_by_naming_it():
    """The same shape as a note correction (FR-RES-17, FR-OUT-16)."""
    fix = incoming(type="event_corrected", payload={"movement_id": new_ulid(), "event": "Fall Camp"})
    validate(fix)
    validate({**fix, "payload": {**fix["payload"], "event": None}})
    with pytest.raises(Rejected, match="movement_id: not a ULID"):
        validate({**fix, "payload": {"movement_id": "nope", "event": "Fall Camp"}})
    with pytest.raises(Rejected, match="event: Field required"):
        validate({**fix, "payload": {"movement_id": new_ulid()}})
    with pytest.raises(Rejected, match="event_corrected applies only to items"):
        validate({**fix, "entity_type": "reservation", "entity_id": "res-1"})


def test_a_found_report_can_only_be_resolved():
    validate(created("found_report", {"code": "AAAAAAAAAA", "item_id": None, "note": "by the gate"}))
    ok = incoming(
        entity_type="found_report", entity_id="f-1", payload={"field": "resolved", "value": True, "old": None}
    )
    validate(ok)
    for payload in (
        {"field": "note", "value": "edited", "old": "by the gate"},
        {"field": "resolved", "value": "yes", "old": None},
    ):
        with pytest.raises(Rejected, match="can only be resolved"):
            validate(incoming(entity_type="found_report", entity_id="f-1", payload=payload))


# The same table is in client/src/lib/install.test.ts: one rule, two languages.
HTTPS_LINKS = (
    "https://apps.example.com/app/id1",
    "HTTPS://apps.example.com/x",
    "https://a.example.com?x=1",
    "https://a",
)
NOT_HTTPS_LINKS = (
    "https:///apps.example.com/x",
    "https://a b.example.com",
    "https://a.example.com/x y",
    "https://a.example.com\n",
    "https:",
    "https:/",
    "https://",
    "https:apps.example.com/x",
    "https:/apps.example.com/x",
    "http://apps.example.com/x",
    " https://apps.example.com/x",
)


@pytest.mark.parametrize("link", HTTPS_LINKS)
def test_an_https_link(link):
    assert is_https(link)


@pytest.mark.parametrize("link", NOT_HTTPS_LINKS)
def test_not_an_https_link(link):
    assert not is_https(link)


def test_the_iphone_app_link_is_an_https_address():
    """Members' phones open it (NFR-DEP-12). An older app sends a group setting without it, which still passes."""
    validate(created("setting", {"name": "10th Richmond", "code_url": "https://example.org/gear"}))
    validate(created("setting", {"iphone_app_url": "https://apps.example.com/app/id1"}))
    with pytest.raises(Rejected, match="iphone_app_url: must be an https:// address"):
        validate(created("setting", {"iphone_app_url": "javascript:alert(1)"}))

    def change(value):
        payload = {"field": "iphone_app_url", "value": value, "old": None}
        return incoming(entity_type="setting", entity_id="group", payload=payload)

    validate(change("https://apps.example.com/app/id1"))
    validate(change("HTTPS://apps.example.com/app/id1"))
    validate(change(None))
    bad_links = ("http://apps.example.com/app/id1", "https:apps.example.com/x", "https:/apps.example.com/x", "https://")
    for bad in (*bad_links, "", 7):
        with pytest.raises(Rejected, match="iphone_app_url: "):
            validate(change(bad))
    for bad in bad_links:
        with pytest.raises(Rejected, match="iphone_app_url: must be an https:// address"):
            validate(created("setting", {"iphone_app_url": bad}))


def test_a_photo_goes_on_an_item_or_a_ticket_and_nothing_else():
    photo = {"photo_id": "01000000000000000000000AAA", "content_type": "image/jpeg", "size": 10}
    validate(incoming(type="photo_added", payload=photo))
    validate(incoming(entity_type="repair", entity_id="rep-1", type="photo_added", payload=photo))
    validate(incoming(type="photo_removed", payload={"photo_id": "01000000000000000000000AAA"}))
    with pytest.raises(Rejected, match="applies only to items and repair tickets"):
        validate(incoming(entity_type="location", entity_id="loc-1", type="photo_added", payload=photo))
    with pytest.raises(Rejected, match="content_type"):
        validate(incoming(type="photo_added", payload={**photo, "content_type": "image/gif"}))
    with pytest.raises(Rejected, match="photo_id: not a ULID"):
        validate(incoming(type="photo_removed", payload={"photo_id": "nope"}))


# --- pools (FR-INV-34) ------------------------------------------------------------------------


def test_a_pools_created_payload_is_shape_checked():
    validate(created("item", {"name": "Bowls", "generic": True, "pool": True, "quantity": 20}))
    validate(created("item", {"name": "Tent"}))  # an ordinary item: pool and quantity are both absent
    with pytest.raises(Rejected, match="quantity: Input should be greater than or equal to 0"):
        validate(created("item", {"name": "Bowls", "generic": True, "pool": True, "quantity": -1}))
    with pytest.raises(Rejected, match="pool: Input should be a valid boolean"):
        validate(created("item", {"name": "Bowls", "pool": "yes"}))


def test_a_pool_needs_a_quantity():
    with pytest.raises(Rejected, match="a pool needs a quantity"):
        validate(created("item", {"name": "Bowls", "generic": True, "pool": True, "quantity": None}))
    with pytest.raises(Rejected, match="a pool needs a quantity"):
        validate(created("item", {"name": "Bowls", "generic": True, "pool": True}))


def test_quantity_is_only_for_a_pool():
    with pytest.raises(Rejected, match="quantity is only for a pool"):
        validate(created("item", {"name": "Tent", "quantity": 3}))


def test_pool_in_and_pool_out_are_derived_not_set():
    with pytest.raises(Rejected, match="pool_in is set by the system, not by created"):
        validate(created("item", {"name": "Bowls", "pool_in": 5}))
    with pytest.raises(Rejected, match="pool_out is set by the system, not by created"):
        validate(created("item", {"name": "Bowls", "pool_out": {}}))
    with pytest.raises(Rejected, match="is derived from movements, not set directly"):
        validate(incoming(payload={"field": "pool_in", "value": 5, "old": 0}))


def test_a_check_out_takes_a_count_for_a_pool():
    out = incoming(type="checked_out", payload={"holder_id": "bob", "count": 3})
    validate(out)
    validate(incoming(type="checked_out", payload={"holder_id": "bob"}))  # count is optional: not every item is a pool
    with pytest.raises(Rejected, match="count: Input should be greater than or equal to 1"):
        validate({**out, "payload": {"holder_id": "bob", "count": 0}})
    with pytest.raises(Rejected, match="count: Input should be a valid integer"):
        validate({**out, "payload": {"holder_id": "bob", "count": "3"}})


def test_a_check_in_carries_an_optional_holder_and_count_for_a_pool():
    validate(incoming(type="checked_in", payload={}))
    validate(incoming(type="checked_in", payload={"holder_id": "bob", "count": 2}))
    with pytest.raises(Rejected, match="count: Input should be greater than or equal to 1"):
        validate(incoming(type="checked_in", payload={"count": 0}))
    with pytest.raises(Rejected, match="holder_id: String should have at least 1 character"):
        validate(incoming(type="checked_in", payload={"holder_id": "", "count": 1}))


def test_a_missing_or_found_count_is_at_least_one():
    validate(incoming(type="pool_missing", payload={"count": 1}))
    validate(incoming(type="pool_missing", payload={"count": 2, "holder_id": "bob", "cleaner": "Smith"}))
    validate(incoming(type="pool_found", payload={"count": 1}))
    for kind in ("pool_missing", "pool_found"):
        with pytest.raises(Rejected, match="count: Input should be greater than or equal to 1"):
            validate(incoming(type=kind, payload={"count": 0}))
        with pytest.raises(Rejected, match=f"{kind} applies only to items"):
            validate(incoming(entity_type="reservation", entity_id="res-1", type=kind, payload={"count": 1}))
    with pytest.raises(Rejected, match="holder_id: String should have at least 1 character"):
        validate(incoming(type="pool_missing", payload={"count": 1, "holder_id": ""}))


def test_a_write_off_is_at_least_one_and_may_give_a_reason():
    validate(incoming(type="pool_written_off", payload={"count": 1}))
    event = validate(incoming(type="pool_written_off", payload={"count": 2, "reason": "  "}))
    assert event.payload_dict()["reason"] is None
    with pytest.raises(Rejected, match="count: Input should be greater than or equal to 1"):
        validate(incoming(type="pool_written_off", payload={"count": 0}))
    with pytest.raises(Rejected, match="pool_written_off applies only to items"):
        validate(incoming(entity_type="reservation", entity_id="res-1", type="pool_written_off", payload={"count": 1}))


def test_a_recount_names_a_count_and_may_give_a_reason():
    validate(incoming(type="recounted", payload={"count": 5, "reason": "shelf check"}))
    with pytest.raises(Rejected, match="count: Input should be greater than or equal to 0"):
        validate(incoming(type="recounted", payload={"count": -1, "reason": "shelf check"}))
    for payload in ({"count": 5}, {"count": 5, "reason": ""}, {"count": 5, "reason": "  "}):
        assert validate(incoming(type="recounted", payload=payload)).payload_dict()["reason"] is None
    with pytest.raises(Rejected, match="recounted applies only to items"):
        validate(
            incoming(
                entity_type="reservation", entity_id="res-1", type="recounted", payload={"count": 5, "reason": "x"}
            )
        )


@pytest.mark.parametrize("payload", [{"holder_id": "alice", "cleaner": "  "}, {"holder_id": "alice", "cleaner": ""}])
def test_a_cleaner_name_cannot_be_blank(payload):
    with pytest.raises(Rejected):
        validate(incoming(entity_type="item", type="checked_out", payload=payload))


def test_a_cleaner_name_is_kept_as_typed():
    event = validate(
        incoming(entity_type="item", type="checked_out", payload={"holder_id": "alice", "cleaner": " Smith "})
    )
    assert event.payload.cleaner == " Smith "


def test_a_weighing_is_a_number_with_a_unit_or_unknown():
    validate(incoming(type="weighed", payload={"value": 12.5, "unit": "kg"}))
    validate(incoming(type="weighed", payload={"value": 0, "unit": "lb"}))
    validate(incoming(type="weighed", payload={"value": None}))
    for payload in (
        {"value": -1, "unit": "lb"},
        {"value": 5},
        {"value": 5, "unit": "stone"},
        {"value": "5", "unit": "lb"},
        {"value": float("nan"), "unit": "lb"},
    ):
        with pytest.raises(Rejected):
            validate(incoming(type="weighed", payload=payload))
    with pytest.raises(Rejected, match="weighed applies only to items"):
        validate(incoming(entity_type="reservation", entity_id="res-1", type="weighed", payload={"value": None}))


def test_refilled_takes_no_detail_and_only_items():
    validate(incoming(type="refilled", payload={}))
    with pytest.raises(Rejected, match="refilled applies only to items"):
        validate(incoming(entity_type="reservation", entity_id="res-1", type="refilled", payload={}))


def test_an_empty_weight_and_capacity_are_weights_or_null():
    def change(field, value):
        return incoming(type="field_changed", payload={"field": field, "value": value, "old": None})

    validate(change("empty_weight", {"value": 18, "unit": "lb"}))
    validate(change("capacity", {"value": 9, "unit": "kg"}))
    validate(change("capacity", None))
    for field, value in (
        ("empty_weight", {"value": 18}),
        ("empty_weight", {"value": 18, "unit": "oz"}),
        ("empty_weight", 18),
        ("capacity", {"value": -2, "unit": "lb"}),
        ("capacity", {"value": 0, "unit": "lb"}),
    ):
        with pytest.raises(Rejected):
            validate(change(field, value))


def test_a_device_cannot_set_the_reading_directly():
    with pytest.raises(Rejected, match="derived"):
        validate(incoming(type="field_changed", payload={"field": "reading", "value": None, "old": None}))


def test_an_item_created_with_weights_is_checked_like_a_field_change():
    created = {"name": "Tank", "empty_weight": {"value": 18, "unit": "lb"}, "capacity": {"value": 9, "unit": "kg"}}
    validate(incoming(type="created", payload=created))
    for bad in (
        {"empty_weight": {"value": 18}},
        {"empty_weight": {"value": 18, "unit": "oz"}},
        {"empty_weight": {"value": -1, "unit": "lb"}},
        {"empty_weight": 18},
        {"capacity": {"value": 0, "unit": "lb"}},
        {"capacity": {"value": True, "unit": "lb"}},
        {"capacity": {"value": float("inf"), "unit": "lb"}},
    ):
        with pytest.raises(Rejected):
            validate(incoming(type="created", payload={"name": "Tank", **bad}))


# --- known field types ------------------------------------------------------------------------


def change(entity_type, field, value, old=None):
    return incoming(
        entity_type=entity_type, entity_id=f"{entity_type}-1", payload={"field": field, "value": value, "old": old}
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", 5),
        ("name", {"en": "Tent"}),
        ("description", 7),
        ("sub_location", 4),
        ("nickname", []),
        ("number", 3),
        ("purchase_date", 2021),
        ("home_location_id", 5),
        ("parent_id", 1),
        ("merged_into", True),
        ("reviewed_movement", 1),
        ("category_ids", None),
        ("category_ids", "cat-1"),
        ("category_ids", [1]),
        ("generic", "true"),
        ("retired", "yes"),
        ("missing", 1),
        ("deleted", 0),
    ],
)
def test_an_item_field_change_must_have_the_type_readers_expect(field, value):
    with pytest.raises(Rejected, match=f"^{field}"):
        validate(change("item", field, value))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Tent"),
        ("name", None),
        ("description", None),
        ("sub_location", None),
        ("nickname", None),
        ("number", "3b"),
        ("number", None),
        ("purchase_date", "2021-05-01"),
        ("purchase_date", None),
        ("home_location_id", None),
        ("home_user_id", "bob"),
        ("parent_id", None),
        ("merged_into", None),
        ("reviewed_movement", "01ARZ3NDEKTSV4RRFFQ69G5FAV"),
        ("category_ids", []),
        ("category_ids", ["cat-1", "cat-2"]),
        ("retired", False),
        ("missing", True),
        ("deleted", True),
    ],
)
def test_an_item_field_change_takes_what_the_app_and_assistant_send(field, value):
    validate(change("item", field, value))


def test_an_unknown_field_takes_any_value():
    validate(change("item", "colour", 5))
    validate(change("category", "colour", {"r": 1}))
    validate(created("item", {"name": "Tent", "colour": 5}))


def test_the_old_value_is_not_checked():
    validate(change("item", "name", "Tent", old=5))


def test_an_item_created_with_a_wrong_type_is_refused():
    with pytest.raises(Rejected, match=r"^name: Input should be a valid string"):
        validate(created("item", {"name": 5}))
    with pytest.raises(Rejected, match=r"^category_ids"):
        validate(created("item", {"name": "Tent", "category_ids": None}))
    with pytest.raises(Rejected, match=r"^retired"):
        validate(created("item", {"name": "Tent", "retired": "yes"}))
    validate(
        created(
            "item",
            {"name": "Tent", "generic": True, "home_location_id": None, "purchase_date": None, "category_ids": []},
        )
    )


@pytest.mark.parametrize("entity_type", ["location", "category"])
def test_a_location_or_category_name_is_text(entity_type):
    validate(created(entity_type, {"name": "Tents"}))
    with pytest.raises(Rejected, match=r"^name: Field required"):
        validate(created(entity_type, {}))
    with pytest.raises(Rejected, match=r"^name: Input should be a valid string"):
        validate(created(entity_type, {"name": 5}))
    with pytest.raises(Rejected, match=r"^name"):
        validate(change(entity_type, "name", None))
    with pytest.raises(Rejected, match=r"^name"):
        validate(change(entity_type, "name", 5))
    validate(change(entity_type, "deleted", True))
    with pytest.raises(Rejected, match=r"^deleted"):
        validate(change(entity_type, "deleted", "yes"))


def test_a_reservation_field_change_keeps_the_created_types():
    with pytest.raises(Rejected, match=r"^event"):
        validate(change("reservation", "event", 5))
    validate(change("reservation", "event", "Spring Camp"))
    with pytest.raises(Rejected, match=r"^starts"):
        validate(change("reservation", "starts", "next week"))
    validate(change("reservation", "ends", "2026-12-01"))
    with pytest.raises(Rejected, match=r"^cancelled"):
        validate(change("reservation", "cancelled", "yes"))
    validate(change("reservation", "cancelled", True))


def test_a_repair_description_is_text():
    with pytest.raises(Rejected, match=r"^description"):
        validate(change("repair", "description", 5))
    validate(change("repair", "deleted", True))


def test_id_names_the_record_not_a_field():
    with pytest.raises(Rejected, match="id names the record"):
        validate(created("item", {"name": "Tent", "id": "other"}))
    with pytest.raises(Rejected, match="id names the record"):
        validate(change("item", "id", "other"))
    with pytest.raises(Rejected, match="id names the record"):
        validate(change("category", "id", "other"))


def test_server_events_racing_for_a_number_are_both_stored(db, db_path):
    other = connect(db_path)
    raced = []

    def cut_in(statement: str) -> None:
        if statement.startswith("BEGIN") and not raced:
            raced.append(append_server(other, new_ulid(), "location", new_ulid(), "created", {"name": "Hut"}))

    db.set_trace_callback(cut_in)
    try:
        first = append_server(db, new_ulid(), "location", new_ulid(), "created", {"name": "Shed"})
    finally:
        db.set_trace_callback(None)
        other.close()
    assert len(raced) == 1
    assert (raced[0].device_seq, first.device_seq) == (1, 2)
    assert get(db, first.id) is not None
    assert get(db, raced[0].id) is not None


def test_a_server_event_rolls_back_with_its_callers_transaction(db):
    db.execute("BEGIN IMMEDIATE")
    gone = append_server(db, new_ulid(), "location", new_ulid(), "created", {"name": "Shed"})
    db.execute("ROLLBACK")
    assert get(db, gone.id) is None
    assert append_server(db, new_ulid(), "location", new_ulid(), "created", {"name": "Hut"}).device_seq == 1


def test_an_items_category_change_names_what_was_added_and_removed():
    edit = {"field": "category_ids", "value": ["b"], "old": ["a"]}
    validate(incoming(payload=edit))
    validate(incoming(payload={**edit, "added": ["b"], "removed": ["a"]}))
    with pytest.raises(Rejected, match="added and removed go together"):
        validate(incoming(payload={**edit, "added": ["b"]}))
    with pytest.raises(Rejected, match="added must be a list of category ids"):
        validate(incoming(payload={**edit, "added": "b", "removed": []}))
    with pytest.raises(Rejected, match="adds or removes something"):
        validate(incoming(payload={**edit, "added": [], "removed": []}))
