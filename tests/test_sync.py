"""push, pull and bootstrap against the real database. HTTP is tested separately in test_app."""

from __future__ import annotations

import gzip

import pytest

from gear_tracker import backup, cli, derived, events
from gear_tracker.db import connect, open_db
from gear_tracker.derived import snapshot
from gear_tracker.errors import LateEvent
from gear_tracker.flags import list_flags
from gear_tracker.sync import (
    DRIFT_THRESHOLD_MS,
    RETENTION_MS,
    BadRequest,
    Deactivated,
    Forbidden,
    Principal,
    Rebootstrap,
    Unavailable,
    bootstrap,
    log_id,
    pull,
    push,
)
from gear_tracker.ulid import new_ulid
from tests.factories import T0, incoming

HOUR = 3_600_000
DAY = 24 * HOUR

ALICE = Principal(user_id="alice", device_id="phone-a")
BOB = Principal(user_id="bob", device_id="phone-b")
CAROL = Principal(user_id="carol", device_id="phone-c")


def batch(principal: Principal, *events: dict, client_time: int = T0, round_trip_ms: int | None = None) -> dict:
    body = {"device_id": principal.device_id, "client_time": client_time, "events": list(events)}
    if round_trip_ms is not None:
        body["round_trip_ms"] = round_trip_ms
    return body


def own(principal: Principal, **overrides) -> dict:
    return incoming(**{"actor_id": principal.user_id, "device_id": principal.device_id, **overrides})


def stored(db, event: dict) -> events.Event:
    found = events.get(db, event["id"])
    assert found is not None
    return found


# --- push ---------------------------------------------------------------------


def test_push_accepts_and_rejects_per_event(db):
    good = own(ALICE, device_seq=1)
    bad = own(ALICE, device_seq=2, entity_type="spaceship")

    result = push(db, ALICE, batch(ALICE, good, bad), now=T0)

    assert result["accepted"] == [good["id"]]
    [rejection] = result["rejected"]
    assert rejection["id"] == bad["id"]
    assert rejection["reason"].startswith("entity_type: Input should be 'item', 'user'")
    assert result["server_time"] == T0


def test_a_user_cannot_push_a_category_name_that_is_not_text(db):
    bad = own(ALICE, device_seq=1, entity_type="category", entity_id="cat-1", type="created", payload={"name": 5})

    result = push(db, ALICE, batch(ALICE, bad), now=T0)

    assert result["accepted"] == []
    [rejection] = result["rejected"]
    assert rejection["id"] == bad["id"]
    assert rejection["reason"].startswith("name: Input should be a valid string")
    assert derived.get_entity(db, "category", "cat-1") is None


def test_a_rejection_is_logged_at_warning_level(db, caplog):
    bad = own(ALICE, device_seq=1, entity_type="spaceship")

    with caplog.at_level("WARNING"):
        push(db, ALICE, batch(ALICE, bad), now=T0)

    [record] = caplog.records
    assert record.levelname == "WARNING"
    message = record.getMessage()
    assert bad["id"] in message
    assert "spaceship" in message
    assert "tent-1" in message
    assert ALICE.device_id in message
    assert "entity_type: Input should be 'item', 'user'" in message


def test_a_rejection_does_not_block_the_events_behind_it(db):
    bad = own(ALICE, device_seq=1, type="teleported")
    good = own(ALICE, device_seq=2)

    result = push(db, ALICE, batch(ALICE, bad, good), now=T0)
    assert result["accepted"] == [good["id"]]


def test_a_rejection_inside_a_callers_transaction_leaves_it_open(db):
    bad = own(ALICE, device_seq=1, entity_type="location", entity_id="loc-1", type="created", payload={"name": "Hut"})
    good = own(ALICE, device_seq=2)

    db.execute("BEGIN IMMEDIATE")
    result = push(db, ALICE, batch(ALICE, bad, good), now=T0)
    assert db.in_transaction
    db.execute("ROLLBACK")

    assert result["accepted"] == [good["id"]]
    assert [r["reason"] for r in result["rejected"]] == ["locations are an Admin's job"]
    assert events.get(db, good["id"]) is None


def test_the_same_push_replayed_twice_changes_nothing(db):
    body = batch(ALICE, own(ALICE, device_seq=1, type="created", payload={"name": "Tent"}), own(ALICE, device_seq=2))

    first = push(db, ALICE, body, now=T0)
    count = db.execute("SELECT count(*) FROM events").fetchone()[0]
    state = snapshot(db)

    second = push(db, ALICE, body, now=T0 + 1000)
    assert second["accepted"] == first["accepted"]
    assert second["rejected"] == []
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == count
    assert snapshot(db) == state
    assert list_flags(db) == []


def test_a_locked_database_fails_the_push_and_the_resend_lands(db, db_path):
    stored = own(ALICE, device_seq=1, occurred_at=T0, clock_offset=0)
    drifted = T0 + 2 * HOUR
    push(db, ALICE, batch(ALICE, stored, client_time=drifted), now=T0)
    assert len(list_flags(db)) == 1
    waiting = own(ALICE, device_seq=2)
    body = batch(ALICE, stored, waiting, client_time=drifted)

    holder = connect(db_path)
    holder.execute("BEGIN IMMEDIATE")
    db.execute("PRAGMA busy_timeout = 0")
    try:
        with pytest.raises(Unavailable):
            push(db, ALICE, body, now=T0)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert events.get(db, waiting["id"]) is None

    result = push(db, ALICE, body, now=T0 + 1000)
    assert result["accepted"] == [stored["id"], waiting["id"]]
    assert result["rejected"] == []
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 2
    assert [f["event_id"] for f in list_flags(db)].count(stored["id"]) == 1


def test_a_write_conflict_with_an_extended_code_fails_the_push(db, db_path):
    other = connect(db_path)
    db.execute("BEGIN")
    db.execute("SELECT count(*) FROM events").fetchone()
    push(other, ALICE, batch(ALICE, own(ALICE, device_seq=1)), now=T0)
    other.close()
    try:
        with pytest.raises(Unavailable):
            push(db, ALICE, batch(ALICE, own(ALICE, device_seq=2)), now=T0)
    finally:
        db.rollback()


def test_an_unexpected_database_error_rejects_only_that_event(db):
    db.execute("CREATE TRIGGER refuse_events BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'refused'); END")
    event = own(ALICE, device_seq=1)

    result = push(db, ALICE, batch(ALICE, event), now=T0)

    assert result["accepted"] == []
    assert [r["id"] for r in result["rejected"]] == [event["id"]]


def test_a_failure_after_the_store_does_not_refuse_the_event(db, caplog):
    db.execute("CREATE TRIGGER refuse_flags BEFORE INSERT ON flags BEGIN SELECT RAISE(ABORT, 'refused'); END")
    event = own(ALICE, occurred_at=T0, clock_offset=0)

    with caplog.at_level("ERROR"):
        result = push(db, ALICE, batch(ALICE, event, client_time=T0 + 2 * HOUR), now=T0)

    assert result["accepted"] == [event["id"]]
    assert result["rejected"] == []
    assert events.get(db, event["id"]) is not None
    assert any(r.levelname == "ERROR" for r in caplog.records)


def _lock_after_the_first_commit(db, holder) -> None:
    """From the first statement after `db` commits, `holder` holds the write lock."""
    committed: list[bool] = []

    def trace(statement: str) -> None:
        if committed and not holder.in_transaction:
            holder.execute("BEGIN IMMEDIATE")
        elif statement == "COMMIT":
            committed.append(True)

    db.set_trace_callback(trace)


def test_a_writer_after_the_store_cannot_leave_the_drift_flag_unwritten(db, db_path):
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    db.execute("PRAGMA busy_timeout = 0")
    holder = connect(db_path)
    holder.execute("PRAGMA busy_timeout = 0")
    _lock_after_the_first_commit(db, holder)
    try:
        result = push(db, ALICE, batch(ALICE, event, client_time=T0 + 2 * HOUR), now=T0)
    finally:
        db.set_trace_callback(None)
        locked = holder.in_transaction
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert locked, "the other writer never took the lock"
    assert result["accepted"] == [event["id"]]
    assert [f["event_id"] for f in list_flags(db, "clock_drift")] == [event["id"]]


def test_a_full_disk_in_the_follow_up_stores_nothing_and_the_resend_lands_with_its_flag(db):
    db.execute("CREATE TABLE pad (b BLOB)")
    db.execute("CREATE TRIGGER fill_disk BEFORE INSERT ON flags BEGIN INSERT INTO pad VALUES (zeroblob(1000000)); END")
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    body = batch(ALICE, event, client_time=T0 + 2 * HOUR)
    db.execute(f"PRAGMA max_page_count = {db.execute('PRAGMA page_count').fetchone()[0] + 20}")

    with pytest.raises(Unavailable):
        push(db, ALICE, body, now=T0)

    assert events.get(db, event["id"]) is None
    db.execute("DROP TRIGGER fill_disk")
    result = push(db, ALICE, body, now=T0)
    assert result["accepted"] == [event["id"]]
    assert [f["event_id"] for f in list_flags(db, "clock_drift")] == [event["id"]]


def test_two_devices_binding_one_code_at_once_store_one_binding(db, db_path):
    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    mine = own(ALICE, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"})
    theirs = own(BOB, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-2"})
    other = connect(db_path)
    raced: list[dict] = []

    def interleave(statement: str) -> None:
        if statement.startswith("BEGIN") and not raced:
            raced.append(push(other, BOB, batch(BOB, theirs), now=T0))

    db.set_trace_callback(interleave)
    try:
        result = push(db, ALICE, batch(ALICE, mine), now=T0)
    finally:
        db.set_trace_callback(None)
        other.close()

    assert len(raced) == 1
    assert raced[0]["accepted"] == [theirs["id"]]
    assert result["accepted"] == []
    assert [r["reason"] for r in result["rejected"]] == ["this code is already on an item"]
    assert events.get(db, mine["id"]) is None
    code = derived.get_entity(db, "code", "ABCDEFGH23")
    assert code is not None
    assert code["item_id"] == "tent-2"


def test_a_resend_racing_its_first_send_is_accepted(db, db_path):
    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    bind = own(ALICE, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"})
    other = connect(db_path)
    raced: list[dict] = []

    def interleave(statement: str) -> None:
        if statement.startswith("BEGIN") and not raced:
            raced.append(push(other, ALICE, batch(ALICE, bind), now=T0))

    db.set_trace_callback(interleave)
    try:
        result = push(db, ALICE, batch(ALICE, bind), now=T0)
    finally:
        db.set_trace_callback(None)
        other.close()

    for r in (raced[0], result):
        assert r["accepted"] == [bind["id"]]
        assert r["rejected"] == []
    assert db.execute("SELECT count(*) FROM events WHERE id = ?", (bind["id"],)).fetchone()[0] == 1


def test_a_resend_of_a_stored_event_does_not_wait_for_the_write_lock(db, db_path):
    event = own(ALICE)
    push(db, ALICE, batch(ALICE, event), now=T0)
    other = connect(db_path)
    other.execute("BEGIN IMMEDIATE")
    try:
        result = push(db, ALICE, batch(ALICE, event), now=T0)
    finally:
        other.execute("ROLLBACK")
        other.close()

    assert result["accepted"] == [event["id"]]


REFUSED_RESEND = "another device already sent a record with this id"


def test_a_stored_id_from_another_device_is_refused(db):
    theirs = own(ALICE)
    push(db, ALICE, batch(ALICE, theirs), now=T0)
    mine = own(BOB, id=theirs["id"])

    result = push(db, BOB, batch(BOB, mine), now=T0)

    assert result["accepted"] == []
    assert result["rejected"] == [{"id": theirs["id"], "reason": REFUSED_RESEND}]
    assert stored(db, theirs).device_id == "phone-a"
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_an_id_the_server_recorded_is_refused(db):
    made = events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)

    result = push(db, ALICE, batch(ALICE, own(ALICE, id=made.id)), now=T0)

    assert result["accepted"] == []
    assert [r["reason"] for r in result["rejected"]] == [REFUSED_RESEND]


def test_a_resend_after_someone_else_signs_in_on_the_device_is_accepted(db):
    event = own(ALICE)
    push(db, ALICE, batch(ALICE, event), now=T0)
    bob_on_a = Principal(user_id="bob", device_id="phone-a")

    result = push(db, bob_on_a, batch(bob_on_a, event), now=T0 + 1000)

    assert result["accepted"] == [event["id"]]
    assert result["rejected"] == []
    assert stored(db, event).actor_id == "alice"
    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def test_another_devices_id_racing_the_push_is_refused(db, db_path):
    theirs = own(BOB)
    mine = own(ALICE, id=theirs["id"])
    other = connect(db_path)
    raced: list[dict] = []

    def interleave(statement: str) -> None:
        if statement.startswith("BEGIN") and not raced:
            raced.append(push(other, BOB, batch(BOB, theirs), now=T0))

    db.set_trace_callback(interleave)
    try:
        result = push(db, ALICE, batch(ALICE, mine), now=T0)
    finally:
        db.set_trace_callback(None)
        other.close()

    assert raced[0]["accepted"] == [theirs["id"]]
    assert result["accepted"] == []
    assert [r["reason"] for r in result["rejected"]] == [REFUSED_RESEND]
    assert stored(db, theirs).device_id == "phone-b"
    assert not db.in_transaction


def test_events_are_attributed_to_the_credential_not_the_payload(db):
    forged_actor = own(ALICE, device_seq=1, actor_id="bob")
    forged_device = own(ALICE, device_seq=2, device_id="phone-b")

    result = push(db, ALICE, batch(ALICE, forged_actor, forged_device), now=T0)

    assert result["accepted"] == [forged_actor["id"]]
    assert stored(db, forged_actor).actor_id == "alice"
    assert [r["reason"] for r in result["rejected"]] == ["device_id must be this device"]


def test_what_someone_else_left_on_the_device_goes_up_as_the_signed_in_user(db):
    bowls = own(ALICE, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
    taken = own(ALICE, device_seq=2, actor_id="bob", type="checked_out", payload={"holder_id": "bob", "count": 5})
    returned = own(ALICE, device_seq=3, actor_id="bob", type="checked_in", payload={"count": 2})

    result = push(db, ALICE, batch(ALICE, bowls, taken, returned), now=T0)

    assert result["accepted"] == [bowls["id"], taken["id"], returned["id"]]
    assert stored(db, taken).actor_id == "alice"
    assert stored(db, returned).actor_id == "alice"
    assert stored(db, returned).payload["holder_id"] == "bob"
    assert snapshot(db)["item"]["tent-1"]["pool_out"] == {"bob": 3}


def test_a_pool_event_naming_its_holder_keeps_it(db):
    bowls = own(ALICE, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
    out = own(ALICE, device_seq=2, type="checked_out", payload={"holder_id": "carol", "count": 4})
    back = own(ALICE, device_seq=3, actor_id="bob", type="checked_in", payload={"holder_id": "carol", "count": 1})
    tent = own(ALICE, device_seq=4, entity_id="tent-2", type="created", payload={"name": "Tent"})
    tent_out = own(ALICE, device_seq=5, entity_id="tent-2", type="checked_out", payload={"holder_id": "bob"})
    tent_in = own(ALICE, device_seq=6, actor_id="bob", entity_id="tent-2", type="checked_in", payload={})

    result = push(db, ALICE, batch(ALICE, bowls, out, back, tent, tent_out, tent_in), now=T0)

    assert result["rejected"] == []
    assert stored(db, back).payload["holder_id"] == "carol"
    assert stored(db, tent_in).payload["holder_id"] is None


def test_a_re_attributed_event_is_checked_against_the_signed_in_users_role(db):
    tent = own(BOB, type="created", payload={"name": "Tent"})
    push(db, BOB, batch(BOB, tent), now=T0)
    gone = own(
        BOB,
        device_seq=2,
        actor_id="alice",
        type="field_changed",
        payload={"field": "deleted", "value": True, "old": None},
    )
    mine = own(BOB, device_seq=3, type="field_changed", payload={"field": "name", "value": "Big tent", "old": "Tent"})

    result = push(db, BOB, batch(BOB, gone, mine), now=T0)

    assert result["accepted"] == [mine["id"]]
    assert [r["reason"] for r in result["rejected"]] == ["items are deleted by an Admin"]


def test_push_from_the_wrong_device_is_refused_whole(db):
    with pytest.raises(Forbidden, match="device_id"):
        push(db, ALICE, batch(BOB, own(ALICE)), now=T0)


def test_push_from_an_assistant_session_is_refused(db):
    assistant = Principal(user_id="alice", device_id="mcp-01ABC")

    with pytest.raises(Forbidden, match="assistant"):
        push(db, assistant, batch(assistant, own(assistant)), now=T0)

    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 0


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {"device_id": "phone-a", "events": []},
        {"device_id": "phone-a", "client_time": "now", "events": []},
        {"device_id": "phone-a", "client_time": T0, "events": {}},
    ],
)
def test_push_rejects_a_malformed_body(db, body):
    with pytest.raises((BadRequest, Forbidden)):
        push(db, ALICE, body, now=T0)


def test_a_non_object_event_is_rejected_not_fatal(db):
    result = push(db, ALICE, batch(ALICE, "not an event", own(ALICE)), now=T0)  # ty: ignore[invalid-argument-type]
    assert len(result["accepted"]) == 1
    assert result["rejected"] == [{"id": None, "reason": "event must be a JSON object"}]


def test_two_devices_offline_on_one_item_lose_nothing(db):
    """FR-OFF-05. Both phones append; both land; replay orders them."""
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=1, type="created", payload={"name": "Tent"})), now=T0)

    a_out = own(ALICE, device_seq=2, type="checked_out", payload={"holder_id": "alice"}, occurred_at=T0 + HOUR)
    b_in = own(BOB, device_seq=1, type="checked_in", payload={}, occurred_at=T0 + 2 * HOUR)
    b_note = own(BOB, device_seq=2, type="note_added", payload={"text": "muddy"}, occurred_at=T0 + 2 * HOUR)

    # Bob syncs first even though his events happened later.
    push(db, BOB, batch(BOB, b_in, b_note), now=T0 + 3 * HOUR)
    push(db, ALICE, batch(ALICE, a_out), now=T0 + 4 * HOUR)

    assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 4
    tent = snapshot(db)["item"]["tent-1"]
    assert tent["status"] == "in"
    assert [n["text"] for n in tent["notes"]] == ["muddy"]


def test_two_check_outs_from_different_devices_are_queued_not_guessed(db):
    """FR-OFF-10."""
    a = own(ALICE, device_seq=1, type="checked_out", payload={"holder_id": "alice"}, occurred_at=T0)
    b = own(BOB, device_seq=1, type="checked_out", payload={"holder_id": "bob"}, occurred_at=T0 + 1)
    push(db, ALICE, batch(ALICE, a), now=T0 + HOUR)
    push(db, BOB, batch(BOB, b), now=T0 + HOUR)

    tent = snapshot(db)["item"]["tent-1"]
    assert tent["holder_id"] == "bob"
    assert [c["kind"] for c in tent["conflicts"]] == ["double_checkout"]
    assert [e["id"] for e in tent["conflicts"][0]["events"]] == [a["id"], b["id"]]


# --- clocks -------------------------------------------------------------------


def test_a_device_three_hours_fast_syncing_two_days_later_records_the_right_time(db):
    """NFR-DATA-13. The offset was measured at sign-in and stamped on the event; the clamp alone could not fix this."""
    friday = T0
    fast = 3 * HOUR
    sunday = friday + 2 * DAY

    # The phone reads friday + 3h and knows it is 3h fast.
    event = own(ALICE, occurred_at=friday + fast, clock_offset=-fast)
    result = push(db, ALICE, batch(ALICE, event, client_time=sunday + fast), now=sunday)

    assert result["accepted"] == [event["id"]]
    stored = db.execute("SELECT occurred_at, effective_at FROM events").fetchone()
    assert stored["effective_at"] == friday
    assert stored["occurred_at"] == friday + fast, "the raw reading is kept"
    assert list_flags(db) == [], "the clock did not move, so nothing is suspect"


def test_a_clock_that_moved_since_recording_flags_the_events(db):
    # Recorded believing the clock was right; by sync time it is two hours off.
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    push(db, ALICE, batch(ALICE, event, client_time=T0 + DAY + 2 * HOUR), now=T0 + DAY)

    [flag] = list_flags(db, "clock_drift")
    assert flag["event_id"] == event["id"]
    assert flag["detail"] == {"recorded_offset": 0, "measured_offset": -2 * HOUR, "drift": -2 * HOUR}


def test_drift_within_the_threshold_is_not_flagged(db):
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    push(db, ALICE, batch(ALICE, event, client_time=T0 + DRIFT_THRESHOLD_MS), now=T0)
    assert list_flags(db) == []


def test_a_replayed_push_does_not_flag_twice(db):
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    body = batch(ALICE, event, client_time=T0 + 2 * HOUR)
    push(db, ALICE, body, now=T0)
    push(db, ALICE, body, now=T0)
    assert len(list_flags(db)) == 1


def test_a_slow_push_does_not_flag_when_the_round_trip_is_reported(db):
    """The client's own offset already allows for half a round trip; the server's should too."""
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    body = batch(ALICE, event, client_time=T0 - 90_000, round_trip_ms=180_000)
    push(db, ALICE, body, now=T0)
    assert list_flags(db) == []


def test_the_same_lag_with_no_round_trip_reported_flags_it(db):
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    body = batch(ALICE, event, client_time=T0 - 90_000)
    push(db, ALICE, body, now=T0)
    [flag] = list_flags(db, "clock_drift")
    assert flag["detail"]["measured_offset"] == 90_000


def test_a_negative_round_trip_is_a_bad_request(db):
    event = own(ALICE, occurred_at=T0, clock_offset=0)
    body = batch(ALICE, event, client_time=T0, round_trip_ms=-1)
    with pytest.raises(BadRequest):
        push(db, ALICE, body, now=T0)


# --- pull -----------------------------------------------------------------------


def test_pull_is_an_exclusive_cursor_over_seq(db):
    push(db, ALICE, batch(ALICE, *[own(ALICE, device_seq=n) for n in range(1, 6)]), now=T0)

    page = pull(db, ALICE, cursor=2, now=T0)
    assert [e["seq"] for e in page["events"]] == [3, 4, 5]
    assert page["cursor"] == 5
    assert page["server_time"] == T0

    empty = pull(db, ALICE, cursor=5, now=T0)
    assert empty["events"] == []
    assert empty["cursor"] == 5


def test_pull_returns_whole_events(db):
    [event] = push(db, ALICE, batch(ALICE, own(ALICE)), now=T0 + 7)["accepted"]

    [pulled] = pull(db, ALICE, cursor=0, now=T0 + 7)["events"]
    assert pulled["id"] == event
    assert pulled["received_at"] == T0 + 7
    assert pulled["payload"] == {"field": "name", "value": "Tent", "old": None}


def test_an_event_committing_out_of_time_order_is_still_delivered(db):
    push(db, ALICE, batch(ALICE, own(ALICE, occurred_at=T0 + HOUR)), now=T0 + HOUR)
    cursor = pull(db, BOB, cursor=0, now=T0 + HOUR)["cursor"]

    # Bob's event happened earlier but arrives later. A time cursor would skip it.
    late = own(BOB, occurred_at=T0)
    push(db, BOB, batch(BOB, late), now=T0 + 2 * HOUR)

    page = pull(db, ALICE, cursor=cursor, now=T0 + 2 * HOUR)
    assert [e["id"] for e in page["events"]] == [late["id"]]


def test_an_older_edit_landing_behind_a_snapshot_is_a_late_event(db):
    """FR-OFF-05. Bob's snapshot holds Saturday's name; his phone cannot replay Friday's beneath it."""
    newer = own(BOB, payload={"field": "name", "value": "New", "old": "Tent"}, occurred_at=T0 + 2 * HOUR)
    push(db, BOB, batch(BOB, newer, client_time=T0 + 2 * HOUR), now=T0 + 2 * HOUR)
    snap = bootstrap(db, BOB, now=T0 + 2 * HOUR)
    assert snap["snapshot"]["item"]["tent-1"]["name"] == "New"

    older = own(ALICE, payload={"field": "name", "value": "Old", "old": "Tent"}, occurred_at=T0 + HOUR)
    push(db, ALICE, batch(ALICE, older, client_time=T0 + 3 * HOUR), now=T0 + 3 * HOUR)
    assert snapshot(db)["item"]["tent-1"]["name"] == "New", "the server keeps the newer name"

    with pytest.raises(LateEvent, match="older record"):
        pull(db, BOB, cursor=snap["cursor"], snapshot=snap["cursor"], now=T0 + 3 * HOUR)

    again = bootstrap(db, BOB, now=T0 + 3 * HOUR)
    assert again["snapshot"]["item"]["tent-1"]["name"] == "New"
    assert pull(db, BOB, cursor=again["cursor"], snapshot=again["cursor"], now=T0 + 3 * HOUR)["events"] == []


def test_without_a_snapshot_cursor_an_older_edit_is_delivered_as_before(db):
    newer = own(BOB, payload={"field": "name", "value": "New", "old": "Tent"}, occurred_at=T0 + 2 * HOUR)
    push(db, BOB, batch(BOB, newer, client_time=T0 + 2 * HOUR), now=T0 + 2 * HOUR)
    snap = bootstrap(db, BOB, now=T0 + 2 * HOUR)
    older = own(ALICE, payload={"field": "name", "value": "Old", "old": "Tent"}, occurred_at=T0 + HOUR)
    push(db, ALICE, batch(ALICE, older, client_time=T0 + 3 * HOUR), now=T0 + 3 * HOUR)

    page = pull(db, BOB, cursor=snap["cursor"], now=T0 + 3 * HOUR)
    assert [e["id"] for e in page["events"]] == [older["id"]]


def test_an_older_edit_behind_events_held_past_the_snapshot_is_delivered(db):
    push(db, ALICE, batch(ALICE, own(ALICE, entity_id="tent-2", device_seq=1)), now=T0)
    snap = bootstrap(db, BOB, now=T0)["cursor"]
    push(db, BOB, batch(BOB, own(BOB, occurred_at=T0 + 2 * HOUR)), now=T0 + 2 * HOUR)
    held = pull(db, BOB, cursor=snap, snapshot=snap, now=T0 + 2 * HOUR)["cursor"]
    older = own(ALICE, device_seq=2, occurred_at=T0 + HOUR)
    push(db, ALICE, batch(ALICE, older), now=T0 + 3 * HOUR)

    page = pull(db, BOB, cursor=held, snapshot=snap, now=T0 + 3 * HOUR)
    assert [e["id"] for e in page["events"]] == [older["id"]]


def test_the_earliest_of_an_entitys_events_in_a_page_is_compared(db):
    newer = own(BOB, payload={"field": "name", "value": "New", "old": "Tent"}, occurred_at=T0 + 2 * HOUR)
    push(db, BOB, batch(BOB, newer, client_time=T0 + 2 * HOUR), now=T0 + 2 * HOUR)
    push(db, CAROL, batch(CAROL, own(CAROL, occurred_at=T0 + 3 * HOUR)), now=T0 + 3 * HOUR)
    push(db, ALICE, batch(ALICE, own(ALICE, occurred_at=T0 + HOUR)), now=T0 + 3 * HOUR)

    with pytest.raises(LateEvent):
        pull(db, BOB, cursor=1, snapshot=1, now=T0 + 3 * HOUR)


def test_an_older_edit_after_the_cursor_comes_with_the_newer(db):
    push(db, ALICE, batch(ALICE, own(ALICE, entity_id="tent-2", device_seq=1)), now=T0)
    push(db, BOB, batch(BOB, own(BOB, occurred_at=T0 + 2 * HOUR)), now=T0 + 2 * HOUR)
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=2, occurred_at=T0 + HOUR)), now=T0 + 3 * HOUR)

    page = pull(db, ALICE, cursor=1, snapshot=1, now=T0 + 3 * HOUR)
    assert [e["seq"] for e in page["events"]] == [2, 3]


def test_a_cursor_ahead_of_the_log_means_re_bootstrap(db):
    """The database was restored from backup and the device knows more than the server."""
    push(db, ALICE, batch(ALICE, own(ALICE)), now=T0)
    with pytest.raises(Rebootstrap, match="restored"):
        pull(db, ALICE, cursor=99, now=T0)


def test_a_cursor_older_than_retention_means_re_bootstrap(db):
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=1)), now=T0)
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=2)), now=T0 + RETENTION_MS)

    with pytest.raises(Rebootstrap, match="retention"):
        pull(db, ALICE, cursor=1, now=T0 + RETENTION_MS + 1)
    with pytest.raises(Rebootstrap, match="retention"):
        pull(db, ALICE, cursor=0, now=T0 + RETENTION_MS + 1)
    # The recent one is fine.
    assert pull(db, ALICE, cursor=2, now=T0 + RETENTION_MS + 1)["events"] == []


def test_a_cursor_equal_to_the_last_event_never_needs_retention(db):
    """A device that has missed nothing should not be told to re-bootstrap just because it has been quiet."""
    push(db, ALICE, batch(ALICE, own(ALICE)), now=T0)

    page = pull(db, ALICE, cursor=1, now=T0 + RETENTION_MS + 1)
    assert page["events"] == []
    assert page["cursor"] == 1


def test_a_cursor_from_a_different_log_means_re_bootstrap(db):
    """The server database was replaced, and its new log has grown past the device's cursor."""
    push(db, ALICE, batch(ALICE, own(ALICE)), now=T0)

    with pytest.raises(Rebootstrap, match="different database"):
        pull(db, ALICE, cursor=0, now=T0, log="not-this-log")


def test_a_cursor_from_this_log_is_honoured(db):
    push(db, ALICE, batch(ALICE, own(ALICE)), now=T0)
    mine = log_id(db)

    assert len(pull(db, ALICE, cursor=0, now=T0, log=mine)["events"]) == 1
    # A device that has not learned the log id yet is still served.
    assert len(pull(db, ALICE, cursor=0, now=T0)["events"]) == 1


def test_a_restored_log_turns_away_a_cursor_its_new_writes_caught_up_with(db, db_path, tmp_path):
    """A cursor from the history a restore threw away must not be served the new history's tail."""
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=1)), now=T0)
    archive = backup.backup(db_path, tmp_path / "backups")
    lost = {"field": "name", "value": "Lost", "old": None}
    push(db, ALICE, batch(ALICE, own(ALICE, device_seq=2, payload=lost)), now=T0)
    seen = pull(db, BOB, cursor=0, now=T0)
    assert seen["cursor"] == 2

    restored = tmp_path / "restored.db"
    with gzip.open(archive, "rb") as raw:
        restored.write_bytes(raw.read())
    assert cli.main(["--db", str(restored), "new-log"]) == 0

    with open_db(restored) as conn:
        tarp = {"field": "name", "value": "Tarp", "old": None}
        push(conn, ALICE, batch(ALICE, own(ALICE, device_seq=3, payload=tarp)), now=T0)
        assert conn.execute("SELECT max(seq) FROM events").fetchone()[0] == seen["cursor"]
        with pytest.raises(Rebootstrap, match="different database"):
            pull(conn, BOB, cursor=seen["cursor"], now=T0, log=seen["log_id"])


def test_every_sync_result_carries_the_log_id(db):
    mine = log_id(db)

    assert bootstrap(db, ALICE, now=T0)["log_id"] == mine
    assert push(db, ALICE, batch(ALICE, own(ALICE)), now=T0)["log_id"] == mine
    assert pull(db, ALICE, cursor=0, now=T0)["log_id"] == mine


def test_an_empty_log_honours_any_zero_cursor(db):
    assert pull(db, ALICE, cursor=0, now=T0)["events"] == []


def test_pull_rejects_a_bad_cursor(db):
    with pytest.raises(BadRequest):
        pull(db, ALICE, cursor=-1, now=T0)
    with pytest.raises(BadRequest):
        pull(db, ALICE, cursor=0, snapshot=-1, now=T0)


# --- bootstrap -----------------------------------------------------------------


def test_bootstrap_is_the_snapshot_and_the_cursor_it_was_true_at(db):
    push(db, ALICE, batch(ALICE, own(ALICE, type="created", payload={"name": "Tent"})), now=T0)

    result = bootstrap(db, ALICE, now=T0)
    assert result["snapshot"] == snapshot(db)
    assert result["cursor"] == 1
    assert result["server_time"] == T0


def test_bootstrap_includes_an_item_last_touched_two_years_ago(db):
    """FR-OFF-14: replaying 90 days could never produce this; the snapshot does."""
    two_years = 730 * DAY
    push(db, ALICE, batch(ALICE, own(ALICE, entity_id="old-tent", type="created", payload={"name": "Old"})), now=T0)
    push(
        db,
        ALICE,
        batch(ALICE, own(ALICE, device_seq=2, entity_id="new-tent", type="created", payload={"name": "New"})),
        now=T0 + two_years,
    )

    result = bootstrap(db, ALICE, now=T0 + two_years)
    assert set(result["snapshot"]["item"]) == {"old-tent", "new-tent"}
    assert result["cursor"] == 2


# --- deactivated accounts ------------------------------------------------------


def test_a_deactivated_account_can_still_push_and_is_attributed(db):
    """FR-OFF-06."""
    gone = Principal(user_id="alice", device_id="phone-a", active=False)
    event = own(gone)

    result = push(db, gone, batch(gone, event), now=T0)

    assert result["accepted"] == [event["id"]]
    assert db.execute("SELECT actor_id FROM events").fetchone()[0] == "alice"


def test_a_deactivated_account_can_do_nothing_else(db):
    gone = Principal(user_id="alice", device_id="phone-a", active=False)
    with pytest.raises(Deactivated):
        pull(db, gone, cursor=0, now=T0)
    with pytest.raises(Deactivated):
        bootstrap(db, gone, now=T0)


# --- what a device may not do -----------------------------------------------------------

USER = Principal("alice", "phone-a")
ADMIN = Principal("alice", "phone-a", role="admin")


def reasons(db, principal, *events_):
    result = push(db, principal, {"device_id": "phone-a", "client_time": T0, "events": list(events_)}, now=T0)
    return [r["reason"] for r in result["rejected"]]


def test_settings_take_an_admin(db):
    change = own(USER, entity_type="setting", entity_id="group", type="created", payload={"name": "10th Richmond"})
    assert reasons(db, USER, change) == ["settings are changed by an Admin"]
    assert reasons(db, ADMIN, {**change, "id": new_ulid()}) == []


def test_locations_take_an_admin(db):
    made = own(USER, entity_type="location", entity_id="loc-1", type="created", payload={"name": "Shed"})
    assert reasons(db, USER, made) == ["locations are an Admin's job"]
    assert reasons(db, ADMIN, {**made, "id": new_ulid()}) == []


def test_anyone_may_create_a_category_but_only_an_admin_changes_one(db):
    made = own(USER, entity_type="category", entity_id="cat-1", type="created", payload={"name": "Tents"})
    assert reasons(db, USER, made) == []

    renamed = own(
        USER,
        entity_type="category",
        entity_id="cat-1",
        payload={"field": "name", "value": "Tarps", "old": "Tents"},
        device_seq=2,
    )
    assert reasons(db, USER, renamed) == ["categories are renamed and deleted by an Admin"]
    assert reasons(db, ADMIN, {**renamed, "id": new_ulid()}) == []


def test_items_are_merged_by_an_admin(db):
    push(
        db,
        USER,
        batch(
            USER,
            own(USER, type="created", payload={"name": "Tent"}, device_seq=1),
            own(USER, entity_id="tent-2", type="created", payload={"name": "Tent"}, device_seq=2),
        ),
        now=T0,
    )
    merge = own(USER, payload={"field": "merged_into", "value": "tent-2", "old": None}, device_seq=3)
    assert reasons(db, USER, merge) == ["items are merged by an Admin"]
    assert reasons(db, ADMIN, {**merge, "id": new_ulid()}) == []


def test_anyone_folds_one_thing_into_a_new_shape(db):
    """A fold changes an item's kind (FR-INV-33, FR-INV-34, FR-INV-39, FR-INV-40); a merge says two
    records are one (FR-INV-13). Both write `merged_into`, and only the merge takes an Admin."""
    push(
        db,
        USER,
        batch(
            USER,
            own(USER, type="created", payload={"name": "Bowl"}, device_seq=1),
            own(
                USER,
                entity_id="bowls",
                type="created",
                payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 12},
                device_seq=2,
            ),
            own(USER, entity_id="tents", type="created", payload={"name": "Tent", "generic": True}, device_seq=3),
            own(USER, entity_id="tent-2", type="created", payload={"name": "Tent"}, device_seq=4),
            own(USER, entity_id="tarps", type="created", payload={"name": "Tarp", "generic": True}, device_seq=5),
            own(
                USER,
                entity_id="tarp-1",
                type="created",
                payload={"name": "Tarp", "parent_id": "tarps", "number": "1"},
                device_seq=6,
            ),
        ),
        now=T0,
    )

    def fold(source: str, target: str, seq: int) -> dict:
        return own(
            USER, entity_id=source, payload={"field": "merged_into", "value": target, "old": None}, device_seq=seq
        )

    # A single item becomes a counted pool (FR-INV-34).
    assert reasons(db, USER, fold("tent-1", "bowls", 7)) == []
    # A generic with nothing under it becomes a single item (FR-INV-39).
    assert reasons(db, USER, fold("tents", "tent-2", 8)) == []
    # A generic that still has a unit is not folded: that would be two records of one thing.
    assert reasons(db, USER, fold("tarps", "tent-2", 9)) == ["items are merged by an Admin"]
    # Nor is one single item into another.
    assert reasons(db, USER, fold("tent-2", "tarp-1", 10)) == ["items are merged by an Admin"]
    # A deleted unit is not under it any more, as on every list (FR-INV-32).
    events.append_server(
        db, "alice", "item", "tarp-1", "field_changed", {"field": "deleted", "value": True, "old": None}, now=T0
    )
    assert reasons(db, USER, fold("tarps", "tent-2", 11)) == []


def test_a_unit_that_is_out_or_a_generic_with_units_does_not_join_a_stack(db):
    """A device folds a generic's units, then the generic, into a stack (FR-INV-40); a phone that
    checked a unit out meanwhile keeps it out, and its generic with it."""
    push(
        db,
        USER,
        batch(
            USER,
            own(
                USER,
                entity_id="bowls",
                type="created",
                payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 12},
                device_seq=1,
            ),
            own(USER, entity_id="tarps", type="created", payload={"name": "Tarp", "generic": True}, device_seq=2),
            own(
                USER,
                entity_id="tarp-1",
                type="created",
                payload={"name": "Tarp", "parent_id": "tarps", "number": "1"},
                device_seq=3,
            ),
            own(
                USER,
                entity_id="tarp-2",
                type="created",
                payload={"name": "Tarp", "parent_id": "tarps", "number": "2"},
                device_seq=4,
            ),
            own(USER, device_seq=5, entity_id="tarp-2", type="checked_out", payload={"holder_id": "bob"}),
        ),
        now=T0,
    )

    def fold(source: str, seq: int) -> dict:
        return own(
            USER, entity_id=source, payload={"field": "merged_into", "value": "bowls", "old": None}, device_seq=seq
        )

    assert reasons(db, USER, fold("tarp-1", 6)) == []
    assert reasons(db, USER, fold("tarp-2", 7)) == ["return it first"]
    assert reasons(db, USER, fold("tarps", 8)) == ["its units are not all in the stack"]
    assert reasons(db, ADMIN, {**fold("tarps", 8), "id": new_ulid()}) == ["its units are not all in the stack"]

    back = own(USER, device_seq=9, entity_id="tarp-2", type="checked_in", payload={})
    assert reasons(db, USER, back) == []
    assert reasons(db, USER, fold("tarp-2", 10)) == []
    assert reasons(db, USER, fold("tarps", 11)) == []


def test_a_missing_unit_does_not_join_a_stack(db):
    push(
        db,
        USER,
        batch(
            USER,
            own(
                USER,
                entity_id="bowls",
                type="created",
                payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 12},
                device_seq=1,
            ),
            own(USER, entity_id="tarps", type="created", payload={"name": "Tarp", "generic": True}, device_seq=2),
            own(
                USER,
                entity_id="tarp-1",
                type="created",
                payload={"name": "Tarp", "parent_id": "tarps", "number": "1"},
                device_seq=3,
            ),
            own(USER, entity_id="tarp-1", payload={"field": "missing", "value": True, "old": None}, device_seq=4),
        ),
        now=T0,
    )
    fold = own(USER, entity_id="tarp-1", payload={"field": "merged_into", "value": "bowls", "old": None}, device_seq=5)
    assert reasons(db, USER, fold) == ["it is missing or retired"]


def test_devices_bind_codes_but_do_not_make_them(db):
    made = own(ADMIN, entity_type="code", entity_id="ABCDEFGH23", type="created", payload={})
    assert reasons(db, ADMIN, made) == ["codes come from printed sheets"]

    bind = own(ADMIN, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"})
    assert reasons(db, ADMIN, bind) == ["not one of our codes"]

    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    assert reasons(db, ADMIN, {**bind, "id": new_ulid(), "device_seq": 2}) == []
    again = own(ADMIN, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-2"})
    assert reasons(db, ADMIN, {**again, "device_seq": 3}) == ["this code is already on an item"]


def test_any_signed_in_user_may_release_a_bound_code(db):
    unmade = own(USER, entity_type="code", entity_id="ZZZZZZZZZZ", type="code_released", payload={})
    assert reasons(db, USER, unmade) == ["not one of our codes"]

    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0 - 1)
    release = own(USER, entity_type="code", entity_id="ABCDEFGH23", type="code_released", payload={}, device_seq=2)
    assert reasons(db, USER, release) == ["this code is not on anything"]

    events.append_server(db, "alice", "code", "ABCDEFGH23", "code_bound", {"item_id": "tent-1"}, now=T0 - 1)
    assert reasons(db, USER, {**release, "device_seq": 3}) == []


REFUSED_LATE = "someone else changed this sticker after you did"


def _code_event(principal, type, at, seq, **payload):
    return own(
        principal,
        entity_type="code",
        entity_id="ABCDEFGH23",
        type=type,
        payload=payload,
        device_seq=seq,
        occurred_at=at,
    )


def _push_at(db, principal, now, *events_):
    return push(db, principal, batch(principal, *events_, client_time=now), now=now)


def test_a_late_bind_behind_a_newer_bind_and_release_is_refused(db):
    events.append_server(db, "server", "code", "ABCDEFGH23", "created", {}, now=T0)
    _push_at(db, BOB, T0 + 2 * HOUR, _code_event(BOB, "code_bound", T0 + 2 * HOUR, 1, item_id="p"))
    _push_at(db, BOB, T0 + 4 * HOUR, _code_event(BOB, "code_released", T0 + 4 * HOUR, 2))

    late = _code_event(ALICE, "code_bound", T0 + 3 * HOUR, 1, item_id="tent-1")
    result = _push_at(db, ALICE, T0 + 5 * HOUR, late)

    assert result["accepted"] == []
    assert [r["reason"] for r in result["rejected"]] == [REFUSED_LATE]
    assert events.get(db, late["id"]) is None
    assert (derived.get_entity(db, "code", "ABCDEFGH23") or {}).get("item_id") is None


def test_a_late_release_behind_a_rebind_is_refused(db):
    events.append_server(db, "server", "code", "ABCDEFGH23", "created", {}, now=T0)
    events.append_server(db, "server", "code", "ABCDEFGH23", "code_bound", {"item_id": "p"}, now=T0 + HOUR)
    _push_at(db, BOB, T0 + 2 * HOUR, _code_event(BOB, "code_released", T0 + 2 * HOUR, 1))
    _push_at(db, BOB, T0 + 4 * HOUR, _code_event(BOB, "code_bound", T0 + 4 * HOUR, 2, item_id="q"))

    late = _code_event(ALICE, "code_released", T0 + 3 * HOUR, 1)
    result = _push_at(db, ALICE, T0 + 5 * HOUR, late)

    assert result["accepted"] == []
    assert [r["reason"] for r in result["rejected"]] == [REFUSED_LATE]
    assert events.get(db, late["id"]) is None
    assert (derived.get_entity(db, "code", "ABCDEFGH23") or {}).get("item_id") == "q"


def test_a_bind_pushed_late_with_nothing_newer_on_its_code_is_accepted(db):
    events.append_server(db, "server", "code", "ABCDEFGH23", "created", {}, now=T0)
    events.append_server(db, "server", "code", "BCDEFGHJ34", "created", {}, now=T0)
    other = _code_event(BOB, "code_bound", T0 + 2 * HOUR, 1, item_id="p")
    other["entity_id"] = "BCDEFGHJ34"
    _push_at(db, BOB, T0 + 2 * HOUR, other)

    late = _code_event(ALICE, "code_bound", T0 + HOUR, 1, item_id="tent-1")
    result = _push_at(db, ALICE, T0 + DAY, late)

    assert result["accepted"] == [late["id"]]
    assert result["rejected"] == []
    assert (derived.get_entity(db, "code", "ABCDEFGH23") or {}).get("item_id") == "tent-1"
    assert (derived.get_entity(db, "code", "BCDEFGHJ34") or {}).get("item_id") == "p"


def test_two_devices_at_the_same_time_sort_by_device_id(db):
    for code in ("ABCDEFGH23", "BCDEFGHJ34"):
        events.append_server(db, "server", "code", code, "created", {}, now=T0)
    at = T0 + HOUR

    first = _code_event(ALICE, "code_bound", at, 1, item_id="p")
    second = _code_event(BOB, "code_released", at, 1)
    assert _push_at(db, ALICE, at, first)["rejected"] == []
    assert _push_at(db, BOB, at, second)["rejected"] == []

    other = {"entity_id": "BCDEFGHJ34"}
    behind = {**_code_event(ALICE, "code_released", at, 2), **other}
    ahead = {**_code_event(BOB, "code_bound", at, 2, item_id="q"), **other}
    assert _push_at(db, BOB, at, ahead)["rejected"] == []
    result = _push_at(db, ALICE, at, behind)
    assert [r["reason"] for r in result["rejected"]] == [REFUSED_LATE]


def test_release_then_rebind_in_one_push_is_accepted(db):
    events.append_server(db, "server", "code", "ABCDEFGH23", "created", {}, now=T0)
    events.append_server(db, "server", "code", "ABCDEFGH23", "code_bound", {"item_id": "tent-1"}, now=T0)

    release = _code_event(ALICE, "code_released", T0 + HOUR, 1)
    rebind = _code_event(ALICE, "code_bound", T0 + HOUR, 2, item_id="tent-2")
    result = _push_at(db, ALICE, T0 + 2 * HOUR, release, rebind)

    assert result["accepted"] == [release["id"], rebind["id"]]
    assert result["rejected"] == []
    assert (derived.get_entity(db, "code", "ABCDEFGH23") or {}).get("item_id") == "tent-2"


def test_created_may_not_set_system_fields(db):
    made = own(USER, type="created", payload={"name": "Tent", "added_at": 1})
    assert reasons(db, USER, made) == ["payload: added_at is set by the system, not by created"]


def test_an_item_created_may_not_carry_item_id(db):
    """item_id is plain data on a ticket or a found report, but an item has no such field of its own."""
    made = own(USER, type="created", payload={"name": "Tent", "item_id": "tent-1"})
    assert reasons(db, USER, made) == ["payload: item_id is set by the system, not by created"]


def test_retired_items_cannot_be_checked_out(db):
    push(
        db,
        USER,
        {
            "device_id": "phone-a",
            "client_time": T0,
            "events": [
                own(USER, type="created", payload={"name": "Tent"}, device_seq=1),
                own(USER, payload={"field": "retired", "value": True, "old": None}, device_seq=2),
            ],
        },
        now=T0,
    )
    out = own(USER, type="checked_out", payload={"holder_id": "alice"}, device_seq=3)
    assert reasons(db, USER, out) == ["retired items cannot be checked out"]


def test_a_ticket_is_deleted_by_its_raiser_until_someone_else_touches_it(db):
    """FR-REP-12, FR-REP-13. After a delete, nothing more lands on the ticket, but a resend still stands."""
    raise_ = {"entity_type": "repair", "type": "created", "payload": {"item_id": "tent-1", "description": "zip"}}
    gone = {"entity_type": "repair", "payload": {"field": "deleted", "value": True, "old": None}}
    bob = Principal("bob", "phone-a")

    assert reasons(db, USER, own(USER, entity_id="t1", device_seq=1, **raise_)) == []
    comment = {"type": "note_added", "payload": {"text": "mine"}}
    assert reasons(db, USER, own(USER, entity_type="repair", entity_id="t1", device_seq=2, **comment)) == []
    assert reasons(db, bob, own(bob, entity_id="t1", device_seq=3, **gone)) == [
        "only an Admin can delete someone else's ticket"
    ]
    deleted = own(USER, entity_id="t1", device_seq=4, **gone)
    assert reasons(db, USER, deleted) == []
    assert (derived.get_entity(db, "repair", "t1") or {}).get("state") == "wont_fix"
    assert reasons(db, USER, deleted) == []
    late = own(USER, entity_type="repair", entity_id="t1", device_seq=5, **comment)
    assert reasons(db, USER, late) == ["this ticket was deleted"]

    assert reasons(db, USER, own(USER, entity_id="t2", device_seq=6, **raise_)) == []
    moved = {"field": "state", "value": "in_progress", "old": "open"}
    assert reasons(db, bob, own(bob, entity_type="repair", entity_id="t2", device_seq=7, payload=moved)) == []
    assert reasons(db, USER, own(USER, entity_id="t2", device_seq=8, **gone)) == [
        "someone else has worked on this ticket; ask an Admin to delete it"
    ]
    assert reasons(db, ADMIN, own(ADMIN, entity_id="t2", device_seq=9, **gone)) == []


def test_items_are_deleted_by_an_admin_and_then_cannot_move(db):
    """A record made in error goes for good; only an Admin writes the field (FR-INV-32)."""
    made = own(USER, type="created", payload={"name": "Tent"}, device_seq=1)
    assert reasons(db, USER, made) == []

    gone = own(USER, payload={"field": "deleted", "value": True, "old": None}, device_seq=2)
    assert reasons(db, USER, gone) == ["items are deleted by an Admin"]
    assert reasons(db, ADMIN, {**gone, "id": new_ulid()}) == []

    out = own(ADMIN, type="checked_out", payload={"holder_id": "alice"}, device_seq=3)
    assert reasons(db, ADMIN, out) == ["this item was deleted"]
    back = own(ADMIN, type="checked_in", payload={}, device_seq=4)
    assert reasons(db, ADMIN, back) == ["this item was deleted"]
    for seq, kind in ((5, "pool_missing"), (6, "pool_found"), (7, "pool_written_off")):
        late = own(ADMIN, type=kind, payload={"count": 1}, device_seq=seq)
        assert reasons(db, ADMIN, late) == ["this item was deleted"]

    # Deleting released its codes; a phone that missed that does not bind one back on.
    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    bind = own(ADMIN, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"})
    assert reasons(db, ADMIN, {**bind, "device_seq": 5}) == ["this item was deleted"]


def test_a_device_cannot_file_a_found_report(db):
    forged = own(
        ALICE,
        device_seq=1,
        entity_type="found_report",
        entity_id="f-1",
        type="created",
        payload={"code": "AAAAAAAAAA", "item_id": None, "note": "by the gate"},
    )
    result = push(db, ALICE, batch(ALICE, forged), now=T0)
    assert result["rejected"][0]["reason"] == "found reports come from the public page"


def test_a_device_cannot_say_a_photo_was_stored(db):
    """The server writes photo_added itself, after it has the file. A device only removes."""
    forged = own(
        ALICE,
        device_seq=1,
        type="photo_added",
        payload={"photo_id": "01000000000000000000000AAA", "content_type": "image/jpeg", "size": 10},
    )
    removed = own(ALICE, device_seq=2, type="photo_removed", payload={"photo_id": "01000000000000000000000AAA"})
    result = push(db, ALICE, batch(ALICE, forged, removed), now=T0)
    assert result["rejected"][0]["reason"] == "photos are uploaded, not pushed"
    assert result["accepted"] == [removed["id"]]


def test_merged_items_cannot_be_checked_out(db):
    push(
        db,
        ADMIN,
        {
            "device_id": "phone-a",
            "client_time": T0,
            "events": [
                own(ADMIN, type="created", payload={"name": "Tent"}, device_seq=1),
                own(ADMIN, payload={"field": "merged_into", "value": "tent-2", "old": None}, device_seq=2),
            ],
        },
        now=T0,
    )
    out = own(USER, type="checked_out", payload={"holder_id": "alice"}, device_seq=3)
    assert reasons(db, USER, out) == ["this item was merged into another"]


def test_a_generic_item_does_not_move(db):
    """One entity kind, two guards: a generic takes no movement and no code (FR-INV-21)."""
    push(
        db,
        USER,
        batch(USER, own(USER, type="created", payload={"name": "4-person tent", "generic": True}, device_seq=1)),
        now=T0,
    )
    out = own(USER, type="checked_out", payload={"holder_id": "alice"}, device_seq=2)
    back = own(USER, type="checked_in", payload={}, device_seq=3)
    assert reasons(db, USER, out) == ["a generic item does not move; its units do"]
    assert reasons(db, USER, back) == ["a generic item does not move; its units do"]


def test_a_generic_item_takes_no_code(db):
    push(
        db,
        USER,
        batch(USER, own(USER, type="created", payload={"name": "4-person tent", "generic": True}, device_seq=1)),
        now=T0,
    )
    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    bind = own(USER, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"})
    refused = ["a generic item takes no code; put it on a unit"]
    assert reasons(db, USER, {**bind, "device_seq": 2}) == refused

    # Its unit does take one.
    unit = own(USER, entity_id="tent-1-1", type="created", payload={"parent_id": "tent-1", "number": "1"}, device_seq=3)
    assert reasons(db, USER, unit) == []
    on_unit = own(
        USER,
        entity_type="code",
        entity_id="ABCDEFGH23",
        type="code_bound",
        payload={"item_id": "tent-1-1"},
        device_seq=4,
    )
    assert reasons(db, USER, on_unit) == []


def test_a_unit_may_take_the_number_another_phone_used(db):
    """Numbers are picked on the device. The offline collision is accepted; both units land (FR-INV-23)."""
    push(
        db,
        USER,
        batch(USER, own(USER, type="created", payload={"name": "3x3 tarp", "generic": True}, device_seq=1)),
        now=T0,
    )
    mine = own(USER, entity_id="tarp-a", type="created", payload={"parent_id": "tent-1", "number": "2"}, device_seq=2)
    theirs = own(BOB, entity_id="tarp-b", type="created", payload={"parent_id": "tent-1", "number": "2"}, device_seq=1)
    assert reasons(db, USER, mine) == []
    result = push(db, BOB, {"device_id": "phone-b", "client_time": T0, "events": [theirs]}, now=T0)
    assert result["accepted"] == [theirs["id"]]
    assert snapshot(db)["item"]["tarp-a"]["number"] == "2"
    assert snapshot(db)["item"]["tarp-b"]["number"] == "2"


# --- pools (FR-INV-34) -----------------------------------------------------------------------


def test_a_pool_must_be_generic(db):
    ok = own(USER, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
    assert reasons(db, USER, ok) == []
    bad = own(USER, entity_id="tent-2", type="created", payload={"name": "Cups", "pool": True, "quantity": 20})
    assert reasons(db, USER, bad) == ["a pool must be generic"]


def test_pool_and_quantity_are_set_only_at_creation(db):
    """Flipping either afterwards would drop outstanding stock or turn a checked-out item into a pool."""
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    for field, value in (("pool", True), ("quantity", 5)):
        change = own(USER, payload={"field": field, "value": value, "old": None}, device_seq=2)
        assert reasons(db, USER, change) == ["pool and quantity are set when the item is created"]


def test_a_pool_has_no_units(db):
    push(
        db,
        USER,
        batch(
            USER, own(USER, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
        ),
        now=T0,
    )
    unit = own(USER, entity_id="bowl-1", type="created", payload={"parent_id": "tent-1", "number": "1"}, device_seq=2)
    assert reasons(db, USER, unit) == ["a pool has no units"]

    push(
        db,
        USER,
        batch(USER, own(USER, entity_id="tent-2", type="created", payload={"name": "Stray"}, device_seq=2)),
        now=T0,
    )
    move = own(USER, entity_id="tent-2", payload={"field": "parent_id", "value": "tent-1", "old": None}, device_seq=3)
    assert reasons(db, USER, move) == ["a pool has no units"]


def test_a_pool_moves_by_count(db):
    """Not blocked by the "generic item does not move" rule that applies to every other generic (FR-INV-21)."""
    push(
        db,
        USER,
        batch(
            USER, own(USER, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
        ),
        now=T0,
    )
    no_count = own(USER, type="checked_out", payload={"holder_id": "alice"}, device_seq=2)
    assert reasons(db, USER, no_count) == ["a pool moves by count"]
    with_count = own(USER, type="checked_out", payload={"holder_id": "alice", "count": 3}, device_seq=2)
    assert reasons(db, USER, with_count) == []


def test_pool_overdraw_is_accepted_not_blocked(db):
    """A device refuses taking more than are in; the server still accepts it, for offline merges (FR-OUT-24)."""
    push(
        db,
        USER,
        batch(USER, own(USER, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 3})),
        now=T0,
    )
    out = own(USER, type="checked_out", payload={"holder_id": "alice", "count": 10}, device_seq=2)
    assert reasons(db, USER, out) == []


def test_count_is_refused_off_a_pool(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    out = own(USER, type="checked_out", payload={"holder_id": "alice", "count": 1}, device_seq=2)
    assert reasons(db, USER, out) == ["count is only for a pool"]


def test_a_pool_may_take_a_code(db):
    """The code goes on the container, not a labelled unit — a pool has none (FR-TAG-15)."""
    push(
        db,
        USER,
        batch(
            USER, own(USER, type="created", payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20})
        ),
        now=T0,
    )
    events.append_server(db, "alice", "code", "ABCDEFGH23", "created", {}, now=T0)
    bind = own(
        USER, entity_type="code", entity_id="ABCDEFGH23", type="code_bound", payload={"item_id": "tent-1"}, device_seq=2
    )
    assert reasons(db, USER, bind) == []


def test_recount_is_only_for_a_pool(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    bad = own(USER, type="recounted", payload={"count": 5, "reason": "shelf check"}, device_seq=2)
    assert reasons(db, USER, bad) == ["recount is only for a pool"]

    push(
        db,
        USER,
        batch(
            USER,
            own(
                USER,
                entity_id="bowls",
                type="created",
                payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20},
                device_seq=2,
            ),
        ),
        now=T0,
    )
    ok = own(USER, entity_id="bowls", type="recounted", payload={"count": 15, "reason": "shelf check"}, device_seq=3)
    assert reasons(db, USER, ok) == []


def test_missing_and_found_counts_are_only_for_a_pool(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    missing = own(USER, type="pool_missing", payload={"count": 1}, device_seq=2)
    assert reasons(db, USER, missing) == ["a stack marks a count missing, a unit uses Missing"]
    found = own(USER, type="pool_found", payload={"count": 1}, device_seq=2)
    assert reasons(db, USER, found) == ["only a stack marks a count found"]

    off = own(USER, type="pool_written_off", payload={"count": 1}, device_seq=2)
    assert reasons(db, USER, off) == ["only a stack writes off a count"]

    push(
        db,
        USER,
        batch(
            USER,
            own(
                USER,
                entity_id="bowls",
                type="created",
                payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20},
                device_seq=2,
            ),
        ),
        now=T0,
    )
    for seq, kind in ((3, "pool_missing"), (4, "pool_found"), (5, "pool_written_off")):
        ok = own(USER, entity_id="bowls", type=kind, payload={"count": 1}, device_seq=seq)
        assert reasons(db, USER, ok) == []


def test_a_single_item_goes_home_without_a_count_and_a_pool_with_one(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    out = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    single = own(USER, type="cleaning_started", payload={"cleaner": "Smith", "movement_id": out}, device_seq=2)
    assert reasons(db, USER, single) == []
    unnamed = own(USER, type="cleaning_started", payload={"cleaner": "Smith"}, device_seq=2)
    assert reasons(db, USER, unnamed) == ["a single item says which check-out it goes home from"]
    counted = own(USER, type="cleaning_started", payload={"cleaner": "Smith", "count": 1}, device_seq=2)
    assert reasons(db, USER, counted) == ["a pool goes home by count, a single item without one"]

    created = {"name": "Bowls", "generic": True, "pool": True, "quantity": 20}
    push(db, USER, batch(USER, own(USER, entity_id="bowls", type="created", payload=created, device_seq=3)), now=T0)
    bare = own(USER, entity_id="bowls", type="cleaning_started", payload={"cleaner": "Smith"}, device_seq=4)
    assert reasons(db, USER, bare) == ["a pool goes home by count, a single item without one"]


def test_weighing_is_not_for_a_generic(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tank"})), now=T0)
    ok = own(USER, type="weighed", payload={"value": 20, "unit": "lb"}, device_seq=2)
    assert reasons(db, USER, ok) == []
    push(
        db,
        USER,
        batch(
            USER,
            own(
                USER,
                entity_id="tanks",
                type="created",
                payload={"name": "Tanks", "generic": True},
                device_seq=3,
            ),
        ),
        now=T0,
    )
    for kind, payload in (("weighed", {"value": None}), ("refilled", {})):
        bad = own(USER, entity_id="tanks", type=kind, payload=payload, device_seq=4)
        assert reasons(db, USER, bad) == ["only a unit or a single item is weighed"]


def test_a_device_cannot_write_a_user(db):
    user = own(USER, entity_type="user", entity_id="carol", type="created", payload={"name": "Carol"})
    refused = ["user changes go through the accounts API"]
    assert reasons(db, USER, user) == refused
    assert reasons(db, ADMIN, {**user, "id": new_ulid()}) == refused
    assert derived.get_entity(db, "user", "carol") is None


def test_a_merge_into_something_that_is_not_an_id_is_not_a_fold(db):
    generic = {"name": "Tents", "generic": True}
    push(db, USER, batch(USER, own(USER, entity_id="tents", type="created", payload=generic)), now=T0)
    merge = own(USER, entity_id="tents", payload={"field": "merged_into", "value": 5, "old": None}, device_seq=2)
    assert reasons(db, USER, merge) == ["items are merged by an Admin"]
    assert events.get(db, merge["id"]) is None


def test_an_item_created_with_a_payload_that_is_not_an_object_is_rejected(db):
    bad = own(USER, type="created", payload="Tent")
    assert reasons(db, USER, bad) == ["payload: Input should be a valid dictionary"]
    assert events.get(db, bad["id"]) is None


def test_a_single_item_return_does_not_name_a_cleaner(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    back = own(USER, type="checked_in", payload={"cleaner": "Smith"}, device_seq=2)
    assert reasons(db, USER, back) == ["a cleaner names whose lot a pool return comes from"]
    assert events.get(db, back["id"]) is None

    created = {"name": "Bowls", "generic": True, "pool": True, "quantity": 20}
    push(db, USER, batch(USER, own(USER, entity_id="bowls", type="created", payload=created, device_seq=3)), now=T0)
    pool = own(USER, entity_id="bowls", type="checked_in", payload={"count": 2, "cleaner": "Smith"}, device_seq=4)
    assert reasons(db, USER, pool) == []


def test_cleaning_ends_by_count_for_a_pool_and_without_one_for_a_single_item(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tent"})), now=T0)
    created = {"name": "Bowls", "generic": True, "pool": True, "quantity": 20}
    push(db, USER, batch(USER, own(USER, entity_id="bowls", type="created", payload=created, device_seq=2)), now=T0)
    mismatch = "a pool ends cleaning by count, a single item without one"

    bare_pool = own(USER, entity_id="bowls", type="cleaning_ended", payload={"cleaner": "Smith"}, device_seq=3)
    assert reasons(db, USER, bare_pool) == [mismatch]
    counted = own(USER, type="cleaning_ended", payload={"cleaner": "Smith", "count": 1}, device_seq=3)
    assert reasons(db, USER, counted) == [mismatch]
    unnamed = own(USER, entity_id="bowls", type="cleaning_ended", payload={"count": 1}, device_seq=3)
    assert reasons(db, USER, unnamed) == ["a pool says whose lots are back"]
    for rejected in (bare_pool, counted, unnamed):
        assert events.get(db, rejected["id"]) is None

    single = own(USER, type="cleaning_ended", payload={}, device_seq=3)
    assert reasons(db, USER, single) == []
    pool = own(USER, entity_id="bowls", type="cleaning_ended", payload={"cleaner": "Smith", "count": 1}, device_seq=4)
    assert reasons(db, USER, pool) == []


def test_a_deleted_item_is_not_weighed_or_refilled(db):
    push(db, USER, batch(USER, own(USER, type="created", payload={"name": "Tank"})), now=T0)
    gone = own(ADMIN, payload={"field": "deleted", "value": True, "old": None}, device_seq=2)
    assert reasons(db, ADMIN, gone) == []
    for seq, kind, payload in ((3, "weighed", {"value": 20, "unit": "lb"}), (4, "refilled", {})):
        late = own(USER, type=kind, payload=payload, device_seq=seq)
        assert reasons(db, USER, late) == ["this item was deleted"]
        assert events.get(db, late["id"]) is None


def test_a_stack_with_gear_out_is_not_deleted(db):
    bowls = own(
        USER,
        entity_id="bowls",
        type="created",
        payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20},
    )
    taken = own(USER, entity_id="bowls", type="checked_out", payload={"holder_id": "bob", "count": 2}, device_seq=2)
    push(db, USER, batch(USER, bowls, taken), now=T0)
    gone = own(ADMIN, entity_id="bowls", payload={"field": "deleted", "value": True, "old": None}, device_seq=3)
    assert reasons(db, ADMIN, gone) == ["return it before deleting it"]
    assert events.get(db, gone["id"]) is None

    back = own(USER, entity_id="bowls", type="checked_in", payload={"holder_id": "bob", "count": 2}, device_seq=4)
    push(db, USER, batch(USER, back), now=T0)
    again = own(ADMIN, entity_id="bowls", payload={"field": "deleted", "value": True, "old": None}, device_seq=5)
    assert reasons(db, ADMIN, again) == []
    assert (derived.get_entity(db, "item", "bowls") or {}).get("deleted") is True


def test_a_stack_with_a_missing_count_is_not_deleted(db):
    bowls = own(
        USER,
        entity_id="bowls",
        type="created",
        payload={"name": "Bowls", "generic": True, "pool": True, "quantity": 20},
    )
    taken = own(USER, entity_id="bowls", type="checked_out", payload={"holder_id": "bob", "count": 2}, device_seq=2)
    lost = own(USER, entity_id="bowls", type="pool_missing", payload={"holder_id": "bob", "count": 2}, device_seq=3)
    push(db, USER, batch(USER, bowls, taken, lost), now=T0)
    gone = own(ADMIN, entity_id="bowls", payload={"field": "deleted", "value": True, "old": None}, device_seq=4)
    assert reasons(db, ADMIN, gone) == ["mark it found or write it off before deleting it"]


def test_a_generic_with_units_is_not_deleted(db):
    generic = own(USER, entity_id="tents", type="created", payload={"name": "Tents", "generic": True})
    unit = own(USER, entity_id="t1", type="created", payload={"parent_id": "tents", "number": "1"}, device_seq=2)
    push(db, USER, batch(USER, generic, unit), now=T0)
    gone = own(ADMIN, entity_id="tents", payload={"field": "deleted", "value": True, "old": None}, device_seq=3)
    assert reasons(db, ADMIN, gone) == ["delete its units before deleting it"]


def test_a_single_item_out_is_not_deleted(db):
    tent = own(USER, type="created", payload={"name": "Tent"})
    taken = own(USER, type="checked_out", payload={"holder_id": "bob"}, device_seq=2)
    push(db, USER, batch(USER, tent, taken), now=T0)
    gone = own(ADMIN, payload={"field": "deleted", "value": True, "old": None}, device_seq=3)
    assert reasons(db, ADMIN, gone) == ["return it before deleting it"]


def test_a_writer_after_the_store_cannot_leave_a_deleted_ticket_open(db, db_path):
    raised = own(
        USER,
        entity_type="repair",
        entity_id="t1",
        type="created",
        payload={"item_id": "tent-1", "description": "zip"},
        device_seq=1,
    )
    assert reasons(db, USER, raised) == []
    gone = own(
        USER,
        entity_type="repair",
        entity_id="t1",
        payload={"field": "deleted", "value": True, "old": None},
        device_seq=2,
    )
    db.execute("PRAGMA busy_timeout = 0")
    holder = connect(db_path)
    holder.execute("PRAGMA busy_timeout = 0")
    _lock_after_the_first_commit(db, holder)
    try:
        assert reasons(db, USER, gone) == []
    finally:
        db.set_trace_callback(None)
        locked = holder.in_transaction
        if holder.in_transaction:
            holder.execute("ROLLBACK")
        holder.close()

    assert locked, "the other writer never took the lock"
    assert (derived.get_entity(db, "repair", "t1") or {}).get("state") == "wont_fix"


def test_the_server_close_of_a_deleted_ticket_carries_the_push_time(db):
    ticket = {"entity_type": "repair", "entity_id": "t1"}
    raise_ = own(USER, type="created", payload={"item_id": "tent-1", "description": "zip"}, **ticket)
    gone = own(USER, device_seq=2, payload={"field": "deleted", "value": True, "old": None}, **ticket)
    pushed_at = T0 + 12_345
    body = batch(USER, raise_, gone, client_time=pushed_at)
    assert push(db, USER, body, now=pushed_at)["rejected"] == []
    close = db.execute(
        "SELECT occurred_at, received_at FROM events WHERE entity_id = 't1' AND device_id = ?", (events.SERVER_DEVICE,)
    ).fetchone()
    assert (close["occurred_at"], close["received_at"]) == (pushed_at, pushed_at)


def test_deleting_a_ticket_that_is_already_closed_leaves_its_state(db):
    raised = {"entity_type": "repair", "type": "created", "payload": {"item_id": "tent-1", "description": "zip"}}
    closed = {"field": "state", "value": "resolved", "old": "open"}
    gone = {"field": "deleted", "value": True, "old": None}
    assert reasons(db, USER, own(USER, entity_id="t1", device_seq=1, **raised)) == []
    assert reasons(db, USER, own(USER, entity_type="repair", entity_id="t1", device_seq=2, payload=closed)) == []
    assert reasons(db, USER, own(USER, entity_type="repair", entity_id="t1", device_seq=3, payload=gone)) == []
    assert (derived.get_entity(db, "repair", "t1") or {}).get("state") == "resolved"


def test_an_event_the_database_cannot_hold_is_rejected_and_the_rest_of_the_batch_stores(db, caplog):
    before = own(ALICE, entity_id="tent-1", device_seq=1)
    too_big = own(ALICE, entity_id="tent-2", device_seq=2, occurred_at=2**70)
    after = own(ALICE, entity_id="tent-3", device_seq=3)

    with caplog.at_level("WARNING"):
        result = push(db, ALICE, batch(ALICE, before, too_big, after), now=T0)

    assert result["accepted"] == [before["id"], after["id"]]
    assert result["rejected"] == [{"id": too_big["id"], "reason": "the server could not store this event"}]
    assert events.get(db, too_big["id"]) is None
    assert events.get(db, before["id"]) and events.get(db, after["id"])
    [record] = caplog.records
    assert record.levelname == "ERROR"
    assert record.exc_info is not None
    assert too_big["id"] in record.getMessage()
