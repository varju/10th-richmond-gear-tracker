"""The three sync operations, with no HTTP in them. app.py puts HTTP in front.

See docs/architecture.md, "Sync". Every result carries server_time so the
device can re-measure its clock offset (NFR-DATA-13).
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
from dataclasses import asdict, dataclass
from functools import partial
from typing import Annotated, Any

from pydantic import Field, ValidationError

from gear_tracker import calendars, derived, events, notify, views
from gear_tracker.errors import ApiError, BadRequest, Deactivated, Forbidden, LateEvent, Rebootstrap, Unavailable
from gear_tracker.events import NonEmpty, Rejected, Strict, now_ms
from gear_tracker.flags import add_flag

logger = logging.getLogger(__name__)

SyncError = ApiError

RETENTION_MS = 90 * 24 * 3_600_000
"""How far back a device keeps history (NFR-DATA-03). A cursor older than this re-bootstraps instead."""

DRIFT_THRESHOLD_MS = 60_000
"""A stored clock offset this far from a fresh measurement means the device clock moved. Flag, do not trust."""

PAGE_SIZE = 1000


@dataclass(frozen=True)
class Principal:
    """Who is calling. M4 builds one from a credential; until then tests build them directly."""

    user_id: str
    device_id: str
    active: bool = True
    role: str = "user"


class PushBody(Strict):
    device_id: NonEmpty
    client_time: int
    events: list[Any]
    """Each event is judged on its own, so a bad one is a rejection, not a 400."""
    round_trip_ms: Annotated[int, Field(ge=0)] | None = None
    """The device's last measured round trip (client/src/lib/clock.ts measureOffset halves this to
    get its own offset). Omitted by an older client, or before the device has ever synced."""


def _require_active(principal: Principal) -> None:
    if not principal.active:
        raise Deactivated("this account has been deactivated")


def log_id(conn: sqlite3.Connection) -> str:
    """This log's identity, set when the database was created (migration 0007).

    A restore replaces it (`new_log_id`). A device holds the one its snapshot came from. A different one means a
    different log, whatever the cursor says.
    """
    return str(conn.execute("SELECT value FROM meta WHERE key = 'log_id'").fetchone()[0])


def new_log_id(conn: sqlite3.Connection) -> str:
    """A restored log hands out again sequence numbers devices already hold."""
    new = secrets.token_hex(16)
    conn.execute("UPDATE meta SET value = ? WHERE key = 'log_id'", (new,))
    return new


def bootstrap(conn: sqlite3.Connection, principal: Principal, now: int | None = None) -> dict[str, Any]:
    """Current state and the cursor it was true at, read in one transaction (FR-OFF-14)."""
    _require_active(principal)
    now = now_ms() if now is None else now
    conn.execute("BEGIN")
    try:
        snapshot = derived.snapshot(conn)
        cursor = derived.cursor(conn)
    finally:
        conn.execute("COMMIT")
    return {
        "snapshot": snapshot,
        "cursor": cursor,
        "log_id": log_id(conn),
        "server_time": now,
        # Reference data the server owns, not part of the log (FR-RES-20). Every device gets the
        # current list, so the reservation form and a scanning session can suggest it offline.
        "calendar_events": calendars.upcoming_events(conn),
    }


# Primary result codes; sqlite_errorcode carries extended ones, so it is masked before the lookup.
_RETRYABLE = {
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_FULL,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_READONLY,
    sqlite3.SQLITE_CANTOPEN,
}

BUSY = "the server is busy; try again shortly"


def retryable(exc: BaseException) -> bool:
    """A lock held past the busy timeout, or the disk: nothing is wrong with the write itself."""
    return (
        isinstance(exc, sqlite3.OperationalError)
        and exc.sqlite_errorcode is not None
        and exc.sqlite_errorcode & 0xFF in _RETRYABLE
    )


def push(conn: sqlite3.Connection, principal: Principal, body: Any, now: int | None = None) -> dict[str, Any]:
    """`accept` for a device's own sync. An assistant's events arrive through `accept` from its endpoint."""
    if principal.device_id.startswith(events.ASSISTANT_PREFIX):
        raise Forbidden("an assistant writes through its own endpoint")
    return accept(conn, principal, body, now)


def accept(conn: sqlite3.Connection, principal: Principal, body: Any, now: int | None = None) -> dict[str, Any]:
    """Take a batch of events from one device. Idempotent on event id, so a resend after a 503 is safe.

    A deactivated account is still allowed here, and only here (FR-OFF-06).
    Every event is recorded as the signed-in user's, whatever its actor_id says,
    so what one person left unsent goes up under whoever signs in on that device
    next. An event naming another device is refused.
    """
    now = now_ms() if now is None else now
    try:
        batch = PushBody.model_validate(body)
    except ValidationError as exc:
        raise BadRequest(Rejected.from_validation(exc).reason) from None
    if batch.device_id != principal.device_id:
        raise Forbidden("device_id does not match the credential")

    # The client's own offset is a round trip halved, so its recorded clock_offset already allows
    # for half the latency of the sync that measured it. A one-way `now - client_time` here has no
    # such allowance and overstates the offset by the full latency of this push; halving the round
    # trip this push took (as last measured) puts the two on the same footing.
    half_trip = batch.round_trip_ms // 2 if batch.round_trip_ms is not None else 0
    measured_offset = now - batch.client_time - half_trip
    accepted: list[str] = []
    rejected: list[dict[str, Any]] = []
    owned = conn.in_transaction
    for incoming in batch.events:
        if not isinstance(incoming, dict):
            rejected.append({"id": None, "reason": "event must be a JSON object"})
            continue
        try:
            incoming = _as_signed_in(incoming, principal.user_id)
            if incoming.get("device_id") != principal.device_id:
                raise Rejected("device_id must be this device")
            stored, fresh = _check_and_store(conn, principal, incoming, now, measured_offset)
            accepted.append(stored.id)
            if fresh:
                _notify(conn, stored)
        except Rejected as exc:
            rejected.append({"id": incoming.get("id"), "reason": exc.reason})
            logger.warning(
                "rejected event %s (%s on %s/%s) from device %s: %s",
                incoming.get("id"),
                incoming.get("type"),
                incoming.get("entity_type"),
                incoming.get("entity_id"),
                principal.device_id,
                exc.reason,
            )
        except Unavailable:
            raise
        except Exception as exc:
            if retryable(exc):
                # Locked past the busy timeout, or the disk: nothing is wrong with the event. Events
                # stored earlier in this batch are found by id when the device sends it again.
                logger.warning("push from device %s deferred: %s", principal.device_id, exc)
                raise Unavailable(BUSY) from None
            # A bad one is a rejection, not a 500 for the whole batch. _check_and_store rolls back
            # its own work on the way out, so the connection is clean for the next event.
            rejected.append({"id": incoming.get("id"), "reason": "the server could not store this event"})
            logger.exception(
                "event %s (%s on %s/%s) from device %s could not be stored",
                incoming.get("id"),
                incoming.get("type"),
                incoming.get("entity_type"),
                incoming.get("entity_id"),
                principal.device_id,
            )
        if owned and not conn.in_transaction:
            # A disk error ended the caller's transaction, so what it holds is gone.
            logger.warning("push from device %s deferred: the transaction was lost", principal.device_id)
            raise Unavailable(BUSY)
    return {"accepted": accepted, "rejected": rejected, "log_id": log_id(conn), "server_time": now}


def _stored(conn: sqlite3.Connection, incoming: dict[str, Any]) -> events.Event | None:
    return events.get(conn, incoming["id"]) if isinstance(incoming.get("id"), str) else None


def _resent(principal: Principal, seen: events.Event) -> events.Event:
    """A stored id is a resend only from the device that sent it. The actor may differ: unsent work
    goes up under whoever signs in next."""
    if seen.device_id != principal.device_id:
        raise Rejected("another device already sent a record with this id")
    return seen


def _check_and_store(
    conn: sqlite3.Connection, principal: Principal, incoming: dict[str, Any], received_at: int, measured_offset: int
) -> tuple[events.Event, bool]:
    """The stored event, and whether this call stored it.

    A resend of what this device already stored stands, whatever has happened since, and takes no lock.
    The same id from another device is refused.
    Otherwise the resend check, the entity rules, the append and the code-order check share one write lock,
    so two pushes cannot both pass a check only one may.
    The drift flag and a deleted ticket's close are written under the same lock.
    """
    if (seen := _stored(conn, incoming)) is not None:
        return _resent(principal, seen), False
    nested = conn.in_transaction
    conn.execute("SAVEPOINT push_event" if nested else "BEGIN IMMEDIATE")
    try:
        if (seen := _stored(conn, incoming)) is not None:
            seen = _resent(principal, seen)
            conn.execute("RELEASE push_event" if nested else "COMMIT")
            return seen, False
        _check_entity_rules(conn, principal, incoming)
        stored = events.append(conn, incoming, received_at=received_at)
        _check_code_is_newest(conn, stored)
        _follow_up(conn, stored, measured_offset, received_at)
        conn.execute("RELEASE push_event" if nested else "COMMIT")
        return stored, True
    except BaseException:
        # A disk error can end the whole transaction, leaving nothing to roll back to.
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO push_event")
                conn.execute("RELEASE push_event")
            else:
                conn.execute("ROLLBACK")
        raise


def _is_pool(conn: sqlite3.Connection, item_id: Any) -> bool:
    """Whether an id, if it names anything, names a pool (FR-INV-34). A missing or non-item id is not one."""
    if not isinstance(item_id, str):
        return False
    item = derived.get_entity(conn, "item", item_id)
    return bool(item and item.get("pool"))


def _has_units(conn: sqlite3.Connection, generic_id: str) -> bool:
    """As views.units_of and unitsOf: a deleted unit, or one merged into another record, is not under it."""
    row = conn.execute(
        "SELECT 1 FROM entities WHERE entity_type = 'item' AND json_extract(state, '$.parent_id') = ?"
        " AND NOT coalesce(json_extract(state, '$.deleted'), 0) AND json_extract(state, '$.merged_into') IS NULL"
        " LIMIT 1",
        (generic_id,),
    ).fetchone()
    return row is not None


def _check_deletable(conn: sqlite3.Connection, item_id: str) -> None:
    """FR-INV-32 and FR-INV-84 for a device whose state is out of date, an older build included."""
    it = derived.get_entity(conn, "item", item_id)
    if it is None:
        return
    if it.get("pool"):
        if any(count > 0 for count in (it.get("pool_out") or {}).values()):
            raise Rejected("return it before deleting it")
        if (it.get("pool_missing") or 0) > 0:
            raise Rejected("mark it found or write it off before deleting it")
    elif it.get("generic"):
        if _has_units(conn, item_id):
            raise Rejected("delete its units before deleting it")
    elif it.get("status") == "out":
        raise Rejected("return it before deleting it")


def _check_joins_pool(conn: sqlite3.Connection, item_id: str) -> None:
    """A device folds a generic's units, then the generic, into a stack (FR-INV-40), checked against its own state.
    A unit another phone checked out meanwhile stays out, and its generic stays with it."""
    it = derived.get_entity(conn, "item", item_id) or {}
    if it.get("pool"):
        return
    if it.get("status") == "out":
        raise Rejected("return it first")
    if it.get("missing") or it.get("retired"):
        raise Rejected("it is missing or retired")
    if it.get("generic") and _has_units(conn, item_id):
        raise Rejected("its units are not all in the stack")


def _is_fold(conn: sqlite3.Connection, source_id: Any, target_id: Any) -> bool:
    """Whether a merge only reshapes one thing, which anyone may do, rather than saying two records
    are one thing, which an Admin does (FR-INV-13).

    A fold is what the device writes to change an item's kind: a single item becomes a pool
    (FR-INV-34), or a generic with nothing left under it becomes a single item or a pool
    (FR-INV-33, FR-INV-39, FR-INV-40). The generic's last unit has already left it by the time its
    `merged_into` arrives, so "nothing under it" is the whole test for a generic.
    """
    if not isinstance(source_id, str) or not isinstance(target_id, str):
        return False
    source = derived.get_entity(conn, "item", source_id) or {}
    if source.get("generic"):
        return not _has_units(conn, source_id)
    target = derived.get_entity(conn, "item", target_id) or {}
    return bool(target.get("pool"))


# Pool events that mean the actor's own lots when they name no holder (replay.py).
_HOLDER_DEFAULTS_TO_ACTOR = frozenset({"checked_in", "pool_missing", "cleaning_started", "cleaning_ended"})


def _as_signed_in(incoming: dict[str, Any], user_id: str) -> dict[str, Any]:
    """The event as `user_id`'s. A pool event that meant its recorder's own lots names them instead."""
    actor = incoming.get("actor_id")
    if actor == user_id:
        return incoming
    event = {**incoming, "actor_id": user_id}
    payload = incoming.get("payload")
    if (
        isinstance(actor, str)
        and actor
        and incoming.get("type") in _HOLDER_DEFAULTS_TO_ACTOR
        and isinstance(payload, dict)
        and payload.get("count") is not None
        and payload.get("holder_id") is None
    ):
        event["payload"] = {**payload, "holder_id": actor}
    return event


def _check_entity_rules(conn: sqlite3.Connection, principal: Principal, incoming: dict[str, Any]) -> None:
    """What a device may not do, whatever it says. Field checks happen later, in events.validate."""
    entity_type, kind = incoming.get("entity_type"), incoming.get("type")
    if entity_type == "user":
        raise Rejected("user changes go through the accounts API")
    if entity_type == "setting" and principal.role != "admin":
        raise Rejected("settings are changed by an Admin")
    if entity_type == "location" and principal.role != "admin":
        raise Rejected("locations are an Admin's job")
    if entity_type == "category" and principal.role != "admin" and kind != "created":
        # Anyone signed in may add a category, same as the item editor (see assistant.add_category).
        raise Rejected("categories are renamed and deleted by an Admin")
    if entity_type == "item" and kind == "field_changed":
        payload = incoming.get("payload")
        field = payload.get("field") if isinstance(payload, dict) else None
        # Deleting takes a record off every list for good (FR-INV-32), so it stays with an Admin.
        if field == "deleted" and principal.role != "admin":
            raise Rejected("items are deleted by an Admin")
        value = payload.get("value") if isinstance(payload, dict) else None
        if field == "deleted" and value:
            _check_deletable(conn, str(incoming.get("entity_id")))
        # A pool has no units (FR-INV-34): moving one under a pool is refused, whether at creation or later.
        if field == "parent_id" and _is_pool(conn, value):
            raise Rejected("a pool has no units")
        if field == "merged_into" and _is_pool(conn, value):
            _check_joins_pool(conn, str(incoming.get("entity_id")))
        if (
            field == "merged_into"
            and principal.role != "admin"
            and not _is_fold(conn, incoming.get("entity_id"), value)
        ):
            raise Rejected("items are merged by an Admin")
    if entity_type == "item" and kind == "created":
        payload = incoming.get("payload")
        if isinstance(payload, dict):
            if payload.get("pool") and not payload.get("generic"):
                raise Rejected("a pool must be generic")
            if _is_pool(conn, payload.get("parent_id")):
                raise Rejected("a pool has no units")
    if entity_type == "item" and kind in ("checked_out", "checked_in"):
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        if item.get("deleted"):
            raise Rejected("this item was deleted")
        is_pool = bool(item.get("pool"))
        if item.get("generic") and not is_pool:
            raise Rejected("a generic item does not move; its units do")
        payload = incoming.get("payload")
        has_count = isinstance(payload, dict) and payload.get("count") is not None
        if is_pool and not has_count:
            raise Rejected("a pool moves by count")
        if not is_pool and has_count:
            raise Rejected("count is only for a pool")
        if kind == "checked_in" and not is_pool and isinstance(payload, dict) and payload.get("cleaner"):
            raise Rejected("a cleaner names whose lot a pool return comes from")
        if kind == "checked_out":
            if item.get("retired"):
                raise Rejected("retired items cannot be checked out")
            if item.get("merged_into"):
                raise Rejected("this item was merged into another")
    if entity_type == "item" and kind == "cleaning_ended":
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        payload = incoming.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if bool(item.get("pool")) != (payload.get("count") is not None):
            raise Rejected("a pool ends cleaning by count, a single item without one")
        if payload.get("count") is not None and not payload.get("cleaner"):
            raise Rejected("a pool says whose lots are back")
    if entity_type == "item" and kind == "cleaning_started":
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        payload = incoming.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if bool(item.get("pool")) != (payload.get("count") is not None):
            raise Rejected("a pool goes home by count, a single item without one")
        if not item.get("pool") and not payload.get("movement_id"):
            raise Rejected("a single item says which check-out it goes home from")
    if entity_type == "item" and kind == "recounted":
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        if not item.get("pool"):
            raise Rejected("recount is only for a pool")
    if entity_type == "item" and kind in ("pool_missing", "pool_found", "pool_written_off"):
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        if item.get("deleted"):
            raise Rejected("this item was deleted")
        if not item.get("pool"):
            if kind == "pool_missing":
                raise Rejected("a stack marks a count missing, a unit uses Missing")
            if kind == "pool_written_off":
                raise Rejected("only a stack writes off a count")
            raise Rejected("only a stack marks a count found")
    if entity_type == "item" and kind in ("weighed", "refilled"):
        item = derived.get_entity(conn, "item", str(incoming.get("entity_id"))) or {}
        if item.get("deleted"):
            raise Rejected("this item was deleted")
        if item.get("generic"):
            raise Rejected("only a unit or a single item is weighed")
    if entity_type == "repair" and kind != "created":
        ticket_id = str(incoming.get("entity_id"))
        ticket = derived.get_entity(conn, "repair", ticket_id) or {}
        if ticket.get("deleted"):
            raise Rejected("this ticket was deleted")
        payload = incoming.get("payload")
        field = payload.get("field") if isinstance(payload, dict) else None
        if kind == "field_changed" and field == "deleted" and principal.role != "admin":
            _check_own_untouched_ticket(conn, principal, ticket_id)
    if entity_type == "found_report" and kind == "created":
        raise Rejected("found reports come from the public page")
    if kind == "photo_added":
        raise Rejected("photos are uploaded, not pushed")
    if entity_type == "code":
        if kind == "created":
            raise Rejected("codes come from printed sheets")
        if kind == "code_bound":
            code = derived.get_entity(conn, "code", str(incoming.get("entity_id")))
            if code is None:
                raise Rejected("not one of our codes")
            if code.get("item_id") is not None:
                raise Rejected("this code is already on an item")
            payload = incoming.get("payload")
            named = payload.get("item_id") if isinstance(payload, dict) else None
            target = derived.get_entity(conn, "item", str(named)) or {}
            # A pool takes a code on its container (FR-TAG-15); a generic with units still does not (FR-INV-21).
            if target.get("generic") and not target.get("pool"):
                raise Rejected("a generic item takes no code; put it on a unit")
            # Deleting released its codes (FR-INV-32); a stale device does not put one back.
            if target.get("deleted"):
                raise Rejected("this item was deleted")
        if kind == "code_released":
            code = derived.get_entity(conn, "code", str(incoming.get("entity_id")))
            if code is None:
                raise Rejected("not one of our codes")
            if code.get("item_id") is None:
                raise Rejected("this code is not on anything")


def _check_code_is_newest(conn: sqlite3.Connection, stored: events.Event) -> None:
    """A bind or release was checked against the code as it is now, so it must sort after every other one.

    One that sorts before would apply to a state it was not checked against.
    """
    if stored.entity_type != "code" or stored.type not in ("code_bound", "code_released"):
        return
    later = conn.execute(
        "SELECT 1 FROM events WHERE entity_type = 'code' AND entity_id = ?"
        " AND type IN ('code_bound', 'code_released')"
        " AND (effective_at, device_id, device_seq) > (?, ?, ?) LIMIT 1",
        (stored.entity_id, stored.effective_at, stored.device_id, stored.device_seq),
    ).fetchone()
    if later is not None:
        raise Rejected("someone else changed this sticker after you did")


def _check_own_untouched_ticket(conn: sqlite3.Connection, principal: Principal, ticket_id: str) -> None:
    """A User deletes only a ticket they raised that nobody else has touched (FR-REP-12)."""
    actors = {
        row["actor_id"]: row["raised"]
        for row in conn.execute(
            "SELECT actor_id, max(type = 'created') AS raised FROM events"
            " WHERE entity_type = 'repair' AND entity_id = ? GROUP BY actor_id",
            (ticket_id,),
        )
    }
    if not actors.get(principal.user_id):
        raise Rejected("only an Admin can delete someone else's ticket")
    if len(actors) > 1:
        raise Rejected("someone else has worked on this ticket; ask an Admin to delete it")


def _follow_up(conn: sqlite3.Connection, stored: events.Event, measured_offset: int, now: int) -> None:
    """Writes that belong with the event, inside its transaction, so another writer cannot leave them undone.

    A lock or disk failure undoes the event too, and the device sends it again. Any other failure is logged.
    """
    steps = (
        ("drift check", partial(_check_drift, conn, stored, measured_offset, now)),
        ("ticket close", partial(_close_deleted_ticket, conn, stored, now)),
    )
    for name, step in steps:
        conn.execute("SAVEPOINT follow_up")
        try:
            step()
            conn.execute("RELEASE follow_up")
        except Exception as exc:
            if retryable(exc):
                raise
            if not conn.in_transaction:
                # The error ended the transaction, taking the event with it.
                logger.exception(
                    "%s for event %s from device %s lost the transaction", name, stored.id, stored.device_id
                )
                raise Unavailable(BUSY) from exc
            conn.execute("ROLLBACK TO follow_up")
            conn.execute("RELEASE follow_up")
            logger.exception("%s for event %s from device %s failed", name, stored.id, stored.device_id)


def _notify(conn: sqlite3.Connection, stored: events.Event) -> None:
    """After the commit, so a device push sends no mail for an event that was rolled back. A failure is logged."""
    try:
        _notify_of(conn, stored)
    except Exception:
        logger.exception("notification for stored event %s from device %s failed", stored.id, stored.device_id)


def _check_drift(conn: sqlite3.Connection, event: events.Event, measured_offset: int, now: int) -> None:
    """The offset the device recorded under should match what we measure now. If not, its clock moved."""
    drift = measured_offset - event.clock_offset
    if abs(drift) > DRIFT_THRESHOLD_MS:
        add_flag(
            conn,
            event.id,
            "clock_drift",
            {"recorded_offset": event.clock_offset, "measured_offset": measured_offset, "drift": drift},
            now,
        )


def _notify_of(conn: sqlite3.Connection, event: events.Event) -> None:
    """A new repair ticket is worth an email (FR-USR-18), whether it arrived by an ordinary push or the
    `raise_ticket` assistant tool, since both go through here."""
    if event.entity_type == "repair" and event.type == "created":
        payload = event.payload
        item_id, description = str(payload.get("item_id")), str(payload.get("description"))
        notify.repair_raised(conn, event.entity_id, item_id, description, event.actor_id)


def _close_deleted_ticket(conn: sqlite3.Connection, event: events.Event, now: int) -> None:
    """Older app builds do not know `deleted` (FR-REP-10). Closed, the item is no longer flagged there."""
    if event.entity_type != "repair" or event.type != "field_changed" or event.payload.get("field") != "deleted":
        return
    ticket = derived.get_entity(conn, "repair", event.entity_id) or {}
    if views.is_open(ticket):
        closed = {"field": "state", "value": "wont_fix", "old": ticket.get("state")}
        events.append_server(conn, event.actor_id, "repair", event.entity_id, "field_changed", closed, now)


def pull(
    conn: sqlite3.Connection,
    principal: Principal,
    cursor: int,
    now: int | None = None,
    log: str | None = None,
    snapshot: int | None = None,
) -> dict[str, Any]:
    """Events after a cursor, in seq order. The device calls again until it gets none.

    `log` is the log the device's snapshot came from, when it knows one.
    `snapshot` is the cursor the device's snapshot holds everything up to, when it says.
    """
    _require_active(principal)
    now = now_ms() if now is None else now
    if cursor < 0:
        raise BadRequest("since must be a non-negative integer")
    if snapshot is not None and snapshot < 0:
        raise BadRequest("snapshot must be a non-negative integer")
    if log is not None and log != log_id(conn):
        raise Rebootstrap("this is a different database; start again from a snapshot")

    conn.execute("BEGIN")
    try:
        last = conn.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
        if cursor > last:
            raise Rebootstrap("cursor is ahead of the log; the database was probably restored from backup")
        if cursor < last:
            if cursor == 0:
                base = conn.execute("SELECT min(received_at) FROM events").fetchone()[0]
            else:
                base = conn.execute(
                    "SELECT received_at FROM events WHERE seq <= ? ORDER BY seq DESC LIMIT 1", (cursor,)
                ).fetchone()[0]
            if base < now - RETENTION_MS:
                raise Rebootstrap("cursor is older than the retention window")
        page = events.since(conn, cursor, PAGE_SIZE)
        if snapshot is not None and page and events.lands_behind(conn, page, min(snapshot, cursor)):
            raise LateEvent("an older record arrived behind this device's copy; start again from a snapshot")
    finally:
        conn.execute("COMMIT")

    return {
        "events": [asdict(e) for e in page],
        "cursor": page[-1].seq if page else cursor,
        "log_id": log_id(conn),
        "server_time": now,
        # Refreshed hourly on the server; a pull every 30 s keeps a device's copy close to that (FR-RES-20).
        "calendar_events": calendars.upcoming_events(conn),
    }
