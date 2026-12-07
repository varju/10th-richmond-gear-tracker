"""The event log: what gets in, and in what order it is read back.

Every write to the system is an INSERT here. Nothing updates or deletes;
the database enforces that with triggers. See docs/architecture.md.

Timestamps are integer milliseconds since the Unix epoch, UTC.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from gear_tracker import localtime
from gear_tracker.errors import BadRequest
from gear_tracker.replay import DERIVED_FIELDS
from gear_tracker.ulid import is_ulid, new_ulid

EntityType = Literal["item", "user", "location", "category", "code", "reservation", "repair", "found_report", "setting"]
ENTITY_TYPES = frozenset(get_args(EntityType))

REPAIR_STATES = ("open", "in_progress", "resolved", "wont_fix")
"""A ticket's life (FR-REP-03). The first two are open: the item is flagged (FR-REP-05)."""

PUBLIC_ACTOR = "public"
"""actor_id on a found report. Not a user: a stranger with our gear (FR-PUB-02)."""


class Rejected(ValueError):
    """The server will not take this event. The reason goes back to the device (NFR-DATA-01)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason

    @classmethod
    def from_validation(cls, exc: ValidationError) -> Rejected:
        """One reason, the first one. A device shows it to a person; a list would not help."""
        first = exc.errors()[0]
        msg = first["msg"].removeprefix("Value error, ")
        parts = [str(part) for part in first["loc"]]
        if parts and parts[0] in EVENT_TYPES:
            parts = parts[1:]  # the union member's tag is not a field the device sent
        loc = ".".join(parts)
        return cls(f"{loc}: {msg}" if loc else msg)


def _ulid(value: str) -> str:
    if not is_ulid(value):
        raise ValueError("not a ULID")
    return value


def _not_derived(value: str) -> str:
    if value == "id":
        raise ValueError("id names the record, not a field")
    if value in DERIVED_FIELDS:
        raise ValueError(f"{value} is derived from movements, not set directly")
    return value


def _text_required(value: str, message: str) -> str:
    if not value.strip():
        raise ValueError(message)
    return value


def _trimmed_name(value: str) -> str:
    return _text_required(value, "a name is required")


NotBlank = Annotated[str, AfterValidator(lambda value: _text_required(value, "must not be blank"))]


HTTPS_LINK = re.compile(r"https://[^\x00-\x20/?#]+(?:[/?#][^\x00-\x20]*)?", re.IGNORECASE)
"""https://, in any case, a host, and no spaces or control characters. lib/install.ts isHttpsLink is the same pattern:
two URL parsers would disagree at the edges, and an edit the client allows would bounce."""


def is_https(value: Any) -> bool:
    return isinstance(value, str) and HTTPS_LINK.fullmatch(value) is not None


def _https(value: str) -> str:
    if not is_https(value):
        raise ValueError("must be an https:// address")
    return value


def _blank_is_none(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return value.strip() or None


Ulid = Annotated[str, AfterValidator(_ulid)]
NonEmpty = Annotated[str, StringConstraints(min_length=1)]
HttpsUrl = Annotated[str, AfterValidator(_https)]
HttpsUrlOrBlank = Annotated[HttpsUrl | None, BeforeValidator(_blank_is_none)]
"""As a person types it into a form or a file: trimmed, and blank is None, no link."""


class Strict(BaseModel):
    """No coercion: "1" is not 1 and True is not 1. What the device sent is what we judge."""

    model_config = ConfigDict(strict=True, frozen=True)


class Payload(Strict):
    """Payloads keep keys we do not know about. A newer client must not lose data to an older server."""

    model_config = ConfigDict(strict=True, frozen=True, extra="allow")


class FieldChange(Payload):
    """The field, its new value, and its old one (FR-USR-05). `old` may be null; it may not be missing."""

    field: Annotated[NonEmpty, AfterValidator(_not_derived)]
    value: Any
    old: Any


class NoteText(Payload):
    """A note on the item, or on one of its movements when movement_id names the check-out or check-in (FR-OUT-15)."""

    text: str
    movement_id: Ulid | None = None


class NoteCorrection(Payload):
    note_id: Ulid
    text: str


class NoteRef(Payload):
    note_id: Ulid


class EventCorrection(Payload):
    """The event a movement was recorded under, put right (FR-RES-17). The movement itself stands, as FR-OUT-16."""

    movement_id: Ulid
    event: str | None
    reservation_id: Ulid | None = None


class CleanerCorrection(Payload):
    """The cleaner a movement was recorded under, put right (FR-OUT-50). The movement itself stands."""

    movement_id: Ulid
    cleaner: Annotated[str, AfterValidator(_trimmed_name)]


class CleaningEnded(Payload):
    """Cleaned gear is back with the Scouter who sent it home (FR-OUT-51). A pool names whose lots (`cleaner`),
    how many (`count`), and whose they are (`holder_id`, default the actor); a single item names nothing."""

    cleaner: Annotated[str, AfterValidator(_trimmed_name)] | None = None
    count: Annotated[int, Field(ge=1)] | None = None
    holder_id: NonEmpty | None = None


class CleaningStarted(Payload):
    """`count` of a holder's pool lots go home with `cleaner` (FR-OUT-46). `holder_id` defaults to the actor.
    A single item that is out names no count but the check-out it goes home from (`movement_id`), so a send-home
    that arrives after the gear came back and went out again is ignored. The holder, event and reservation stay."""

    cleaner: Annotated[str, AfterValidator(_trimmed_name)]
    count: Annotated[int, Field(ge=1)] | None = None
    holder_id: NonEmpty | None = None
    movement_id: Ulid | None = None


class CheckOut(Payload):
    """Who has it, for which event (FR-OUT-04). `supersedes` names the check-out this one knowingly replaces:
    a transfer (FR-OUT-12), not a conflict (FR-OFF-10). `count` is set only for a pool (FR-OUT-22): it adds to
    that holder's count instead of moving the whole item. `reservation_id` names the reservation this packs
    (FR-RES-02); only a check-out that carries it counts towards that reservation's progress. `cleaner` names
    who took it home to clean (FR-OUT-46)."""

    holder_id: NonEmpty
    event: str | None = None
    supersedes: Ulid | None = None
    count: Annotated[int, Field(ge=1)] | None = None
    reservation_id: Ulid | None = None
    cleaner: Annotated[str, AfterValidator(_trimmed_name)] | None = None


class CheckIn(Payload):
    """A pool's return (FR-OUT-23): `holder_id` defaults to the actor when absent, and `count` says how many.
    Absent on an ordinary check-in, which needs neither: the current holder and the whole item are implied."""

    holder_id: NonEmpty | None = None
    count: Annotated[int, Field(ge=1)] | None = None
    cleaner: Annotated[str, AfterValidator(_trimmed_name)] | None = None


class Recount(Payload):
    """How many are in right now, and optionally why (FR-INV-35). Anyone may record one; `pool_out` is untouched."""

    count: Annotated[int, Field(ge=0)]
    reason: Annotated[str | None, BeforeValidator(_blank_is_none)] = None


WeightUnit = Literal["lb", "kg"]
WEIGHT_UNITS = get_args(WeightUnit)
"""The only two units a weight is written in. A reading is stored as typed and converted when shown (FR-INV-68)."""

Amount = Annotated[int | float, Field(ge=0, allow_inf_nan=False)]


class Weight(Payload):
    """An item's empty weight or capacity: a number and its own unit (FR-INV-62)."""

    value: Amount
    unit: WeightUnit


class Capacity(Weight):
    """The weight of an item's full contents: more than zero, or there is nothing to measure."""

    value: Annotated[int | float, Field(gt=0, allow_inf_nan=False)]


class Weighed(Payload):
    """A reading in the unit it was typed in (FR-INV-64). A null `value` is Unknown: no scale (FR-INV-67)."""

    value: Amount | None
    unit: WeightUnit | None = None

    @model_validator(mode="after")
    def _unit_with_value(self):
        if self.value is not None and self.unit is None:
            raise ValueError("a weight needs a unit")
        return self


class PoolMissing(Payload):
    """A count of a pool that is out and cannot be found (FR-INV-46). Same shape as a pool return:
    `holder_id` defaults to the actor."""

    holder_id: NonEmpty | None = None
    count: Annotated[int, Field(ge=1)]
    cleaner: Annotated[str, AfterValidator(_trimmed_name)] | None = None


class PoolFound(Payload):
    """A count of a pool's missing gear, found (FR-INV-47). It goes back in."""

    count: Annotated[int, Field(ge=1)]


class PoolWrittenOff(Payload):
    """A count of a pool's missing gear, written off for good (FR-INV-49). It leaves the quantity owned."""

    count: Annotated[int, Field(ge=1)]
    reason: Annotated[str | None, BeforeValidator(_blank_is_none)] = None


class CodeBinding(Payload):
    item_id: NonEmpty


PhotoType = Literal["image/jpeg", "image/png", "image/webp"]
PHOTO_TYPES = get_args(PhotoType)
"""What a phone camera produces, and nothing else. The extension on disk follows from it."""

PhotoEntity = Literal["item", "repair"]
PHOTO_ENTITIES = get_args(PhotoEntity)
"""Where a photo can go (FR-INV-11, FR-REP-01)."""


class PhotoInfo(Payload):
    """A file the server has stored. Only the server writes this; a device uploads and the server records."""

    photo_id: Ulid
    content_type: Literal["image/jpeg", "image/png", "image/webp"]
    size: Annotated[int, Field(ge=1)]


class PhotoRef(Payload):
    photo_id: Ulid


class KnownRepairFields(Payload):
    description: NotBlank = ""
    deleted: bool | None = None


class RepairTicket(KnownRepairFields):
    """What a ticket is raised with (FR-REP-01). Its state starts open; replay sets that."""

    item_id: NonEmpty
    description: NotBlank


IsoDate = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$")]
"""A calendar day as a person picked it, not an instant. Compared as text."""


class GenericQuantity(Payload):
    """So many of a generic item, in place of named units (FR-RES-13)."""

    item_id: NonEmpty
    quantity: Annotated[int, Field(ge=1)]


class ItemRef(Payload):
    """One named item, joining or leaving a reservation's gear list."""

    item_id: NonEmpty


class QuantityChange(Payload):
    """A generic line's new count. Zero removes the line."""

    item_id: NonEmpty
    quantity: Annotated[int, Field(ge=0)]


class KnownReservationFields(Payload):
    event: NotBlank = ""
    starts: IsoDate = ""
    ends: IsoDate = ""
    cancelled: bool | None = None


class ReservationDetails(KnownReservationFields):
    """An event, its days, and what it needs: named items, or so many of a generic (FR-RES-01, FR-RES-13)."""

    event: NotBlank
    starts: IsoDate
    ends: IsoDate
    items: list[NonEmpty] = []
    generics: list[GenericQuantity] = []

    @model_validator(mode="after")
    def _in_order(self):
        if self.ends < self.starts:
            raise ValueError("ends before it starts")
        return self


class FoundReport(Payload):
    """A stranger's note, recorded by the server (FR-PUB-02). `item_id` is null for a code not yet on anything."""

    code: NonEmpty
    item_id: str | None
    note: NonEmpty
    contact: str = ""


class KnownItemFields(Payload):
    """What readers take an item's fields to be. A default means absent; it is never stored."""

    name: str | None = None
    description: str | None = None
    sub_location: str | None = None
    nickname: str | None = None
    number: str | None = None
    purchase_date: str | None = None
    home_location_id: str | None = None
    home_user_id: str | None = None
    parent_id: str | None = None
    merged_into: str | None = None
    category_id: str | None = None
    reviewed_movement: str | None = None
    category_ids: list[str] = []
    generic: bool | None = None
    retired: bool | None = None
    missing: bool | None = None
    deleted: bool | None = None


class ItemCreated(KnownItemFields):
    """A new item: the known field types, a pool's quantity (FR-INV-34), and its weights."""

    pool: bool | None = None
    quantity: Annotated[int, Field(ge=0)] | None = None
    empty_weight: Weight | None = None
    capacity: Capacity | None = None

    @model_validator(mode="after")
    def _quantity_matches_pool(self):
        if self.pool and self.quantity is None:
            raise ValueError("a pool needs a quantity")
        if self.quantity is not None and not self.pool:
            raise ValueError("quantity is only for a pool")
        return self


class KnownNameFields(Payload):
    """A location or a category. Every list sorts by name, so it is text and never null."""

    name: str = ""
    deleted: bool | None = None


class NamedCreated(KnownNameFields):
    name: str


class GroupSetting(Payload):
    """Only the iPhone and iPad app's link is shape checked: members' phones open it (NFR-DEP-12). Null is no app."""

    iphone_app_url: HttpsUrl | None = None


CREATED_PAYLOADS: dict[str, type[Payload]] = {
    "item": ItemCreated,
    "location": NamedCreated,
    "category": NamedCreated,
    "repair": RepairTicket,
    "reservation": ReservationDetails,
    "found_report": FoundReport,
    "setting": GroupSetting,
}
"""Entities whose `created` has a shape. The rest take any fields."""

KNOWN_FIELDS: dict[str, type[Payload]] = {
    "item": KnownItemFields,
    "location": KnownNameFields,
    "category": KnownNameFields,
    "reservation": KnownReservationFields,
    "repair": KnownRepairFields,
    "setting": GroupSetting,
}
"""Field types a field_changed is checked against. A field not listed takes any value: other app builds write fields
this one does not know."""


def _first_error(exc: ValidationError) -> str:
    first = exc.errors()[0]
    loc = ".".join(str(part) for part in first["loc"])
    msg = first["msg"].removeprefix("Value error, ")
    return f"{loc}: {msg}" if loc else msg


class _Incoming(Strict):
    """What every event carries. Each subclass pins `type` and the shape of `payload`."""

    id: Ulid
    entity_type: EntityType
    entity_id: NonEmpty
    type: str
    actor_id: NonEmpty
    device_id: NonEmpty
    device_seq: Annotated[int, Field(ge=1)]
    occurred_at: int
    clock_offset: int
    payload: Any

    def payload_dict(self) -> dict[str, Any]:
        return self.payload if isinstance(self.payload, dict) else self.payload.model_dump()


class _ItemOnly(_Incoming):
    @model_validator(mode="after")
    def _items_only(self):
        if self.entity_type != "item":
            raise ValueError(f"{self.type} applies only to items")
        return self


class _ReservationOnly(_Incoming):
    @model_validator(mode="after")
    def _reservations_only(self):
        if self.entity_type != "reservation":
            raise ValueError(f"{self.type} applies only to reservations")
        return self


class Created(_Incoming):
    type: Literal["created"]
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _shaped(self):
        model = CREATED_PAYLOADS.get(self.entity_type)
        for key in self.payload:
            if key == "id":
                raise ValueError("payload: id names the record, not a field")
            # item_id is derived on a code, and plain data on a ticket or a found report.
            if key in DERIVED_FIELDS and not (key == "item_id" and self.entity_type in ("repair", "found_report")):
                raise ValueError(f"payload: {key} is set by the system, not by created")
        if model is not None:
            try:
                model.model_validate(self.payload)
            except ValidationError as exc:
                raise ValueError(_first_error(exc)) from None
        return self


class FieldChanged(_Incoming):
    type: Literal["field_changed"]
    payload: FieldChange

    @model_validator(mode="after")
    def _known_values(self):
        field, value = self.payload.field, self.payload.value
        if self.entity_type == "item" and field in ("pool", "quantity"):
            # Both are set once, at creation, and shape everything that follows (FR-INV-34).
            raise ValueError("pool and quantity are set when the item is created")
        if self.entity_type == "item" and field in ("empty_weight", "capacity") and value is not None:
            try:
                (Capacity if field == "capacity" else Weight).model_validate(value)
            except ValidationError as exc:
                raise ValueError(f"{field}: {_first_error(exc)}") from None
        if self.entity_type == "repair" and field == "state" and value not in REPAIR_STATES:
            raise ValueError(f"state must be one of {', '.join(REPAIR_STATES)}")
        if self.entity_type == "reservation" and field in ("items", "generics"):
            # A whole-list write drops the extra the other device added (FR-RES-07).
            raise ValueError("the gear list is edited one line at a time")
        if self.entity_type == "found_report" and (field != "resolved" or not isinstance(value, bool)):
            # The report is the finder's words. A member marks it dealt with, and changes nothing else.
            raise ValueError("a found report can only be resolved")
        if self.entity_type == "item" and field == "category_ids":
            extra = self.payload.model_extra or {}
            if ("added" in extra) != ("removed" in extra):
                raise ValueError("added and removed go together")
            for key in ("added", "removed"):
                ids = extra.get(key, [])
                if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                    raise ValueError(f"{key} must be a list of category ids")
            if "added" in extra and not (extra["added"] or extra["removed"]):
                raise ValueError("a category change adds or removes something")
        model = KNOWN_FIELDS.get(self.entity_type)
        if model is not None and field in model.model_fields:
            try:
                model.model_validate({field: value})
            except ValidationError as exc:
                raise ValueError(_first_error(exc)) from None
        return self


class NoteAdded(_Incoming):
    type: Literal["note_added"]
    payload: NoteText


class NoteCorrected(_Incoming):
    type: Literal["note_corrected"]
    payload: NoteCorrection


class NoteDeleted(_Incoming):
    type: Literal["note_deleted"]
    payload: NoteRef


class EventCorrected(_ItemOnly):
    type: Literal["event_corrected"]
    payload: EventCorrection


class CleanerCorrected(_ItemOnly):
    type: Literal["cleaner_corrected"]
    payload: CleanerCorrection


class CleaningEndedEvent(_ItemOnly):
    type: Literal["cleaning_ended"]
    payload: CleaningEnded


class CleaningStartedEvent(_ItemOnly):
    type: Literal["cleaning_started"]
    payload: CleaningStarted


class ItemAdded(_ReservationOnly):
    type: Literal["item_added"]
    payload: ItemRef


class ItemRemoved(_ReservationOnly):
    type: Literal["item_removed"]
    payload: ItemRef


class QuantityChanged(_ReservationOnly):
    type: Literal["quantity_changed"]
    payload: QuantityChange


class CheckedOut(_ItemOnly):
    type: Literal["checked_out"]
    payload: CheckOut


class CheckedIn(_ItemOnly):
    type: Literal["checked_in"]
    payload: CheckIn


class Recounted(_ItemOnly):
    """A pool's count, put right, with an optional reason (FR-INV-35). Refused off a pool (FR-INV-34)."""

    type: Literal["recounted"]
    payload: Recount


class PoolMissingEvent(_ItemOnly):
    """Refused off a pool (FR-INV-46)."""

    type: Literal["pool_missing"]
    payload: PoolMissing


class PoolFoundEvent(_ItemOnly):
    """Refused off a pool (FR-INV-47)."""

    type: Literal["pool_found"]
    payload: PoolFound


class PoolWrittenOffEvent(_ItemOnly):
    """Refused off a pool (FR-INV-49)."""

    type: Literal["pool_written_off"]
    payload: PoolWrittenOff


class WeighedEvent(_ItemOnly):
    """A reading of what an item weighs now, or Unknown (FR-INV-64, FR-INV-67)."""

    type: Literal["weighed"]
    payload: Weighed


class RefilledEvent(_ItemOnly):
    """The item is full again (FR-INV-65)."""

    type: Literal["refilled"]
    payload: Payload


class _PhotoBearer(_Incoming):
    @model_validator(mode="after")
    def _items_and_tickets(self):
        if self.entity_type not in PHOTO_ENTITIES:
            raise ValueError(f"{self.type} applies only to items and repair tickets")
        return self


class PhotoAdded(_PhotoBearer):
    type: Literal["photo_added"]
    payload: PhotoInfo


class PhotoRemoved(_PhotoBearer):
    type: Literal["photo_removed"]
    payload: PhotoRef


class CodeBound(_Incoming):
    """A printed code goes on a thing (FR-TAG-04, FR-TAG-07). The code is the entity; the item is in the payload."""

    type: Literal["code_bound"]
    payload: CodeBinding

    @model_validator(mode="after")
    def _codes_only(self):
        if self.entity_type != "code":
            raise ValueError("code_bound applies only to codes")
        return self


class CodeReleased(_Incoming):
    """A code comes off an item, on purpose (FR-TAG-14). Unlike a lost sticker (FR-TAG-05), the code goes
    back to unassigned: scanning it again offers a new item or a bind (FR-TAG-07)."""

    type: Literal["code_released"]
    payload: dict[str, Any]

    @model_validator(mode="after")
    def _codes_only(self):
        if self.entity_type != "code":
            raise ValueError("code_released applies only to codes")
        return self


IncomingEvent = Annotated[
    Created
    | FieldChanged
    | NoteAdded
    | NoteCorrected
    | NoteDeleted
    | EventCorrected
    | CleanerCorrected
    | CleaningEndedEvent
    | CleaningStartedEvent
    | ItemAdded
    | ItemRemoved
    | QuantityChanged
    | CheckedOut
    | CheckedIn
    | Recounted
    | PoolMissingEvent
    | PoolFoundEvent
    | PoolWrittenOffEvent
    | WeighedEvent
    | RefilledEvent
    | CodeBound
    | CodeReleased
    | PhotoAdded
    | PhotoRemoved,
    Field(discriminator="type"),
]
_incoming = TypeAdapter(IncomingEvent)
# Keep in step with the union above. Later milestones add to both; replay must
# grow with them, and the two replays must agree (NFR-MAINT-04).
EVENT_TYPES = frozenset(
    {
        "created",
        "field_changed",
        "note_added",
        "note_corrected",
        "note_deleted",
        "event_corrected",
        "cleaner_corrected",
        "cleaning_ended",
        "cleaning_started",
        "item_added",
        "item_removed",
        "quantity_changed",
        "checked_out",
        "checked_in",
        "recounted",
        "pool_missing",
        "pool_found",
        "pool_written_off",
        "weighed",
        "refilled",
        "code_bound",
        "code_released",
        "photo_added",
        "photo_removed",
    }
)


def validate(incoming: Any) -> _Incoming:
    """Refuse what the log cannot hold. Raises Rejected with a reason."""
    try:
        return _incoming.validate_python(incoming)
    except ValidationError as exc:
        raise Rejected.from_validation(exc) from None


@dataclass(frozen=True, slots=True)
class Event:
    id: str
    entity_type: str
    entity_id: str
    type: str
    actor_id: str
    device_id: str
    device_seq: int
    occurred_at: int
    clock_offset: int
    effective_at: int
    received_at: int
    seq: int
    payload: dict[str, Any]

    @property
    def replay_key(self) -> tuple[int, str, int]:
        return replay_key(self)


def replay_key(event: Event) -> tuple[int, str, int]:
    """Total order over the log. Both replays sort by this; see Ordering."""
    return (event.effective_at, event.device_id, event.device_seq)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def clamp(occurred_at: int, clock_offset: int, received_at: int, previous_effective_at: int | None) -> int:
    """Bound a corrected device time. See architecture.md, Ordering.

    Never after arrival; never before the device's previous event. If the two
    disagree (a server clock stepped backwards) the floor wins, because
    causality within a device is the rule replay depends on.
    """
    effective = min(occurred_at + clock_offset, received_at)
    if previous_effective_at is not None:
        effective = max(effective, previous_effective_at)
    return effective


def append(conn: sqlite3.Connection, incoming: Any, received_at: int | None = None) -> Event:
    """Take one event from a device. Idempotent on id.

    One transaction: the clamp reads the device's last event, the insert
    assigns seq, and the entity's derived state is brought up to date. A retry
    after a dropped connection finds the id already stored and returns that
    row unchanged.
    """
    e = validate(incoming)
    if received_at is None:
        received_at = now_ms()

    # Inside a caller's transaction (a CSV import, an Admin change guarded by a count) this
    # becomes a savepoint, so the caller's COMMIT or ROLLBACK decides for every event at once.
    nested = conn.in_transaction
    conn.execute("SAVEPOINT append_event" if nested else "BEGIN IMMEDIATE")
    try:
        existing = get(conn, e.id)
        if existing is not None:
            conn.execute("RELEASE append_event" if nested else "COMMIT")
            return existing

        previous = conn.execute(
            "SELECT device_seq, effective_at FROM events WHERE device_id = ? ORDER BY device_seq DESC LIMIT 1",
            (e.device_id,),
        ).fetchone()
        if previous is not None and e.device_seq <= previous["device_seq"]:
            raise Rejected(f"device_seq {e.device_seq} is not above the last seen, {previous['device_seq']}")

        effective_at = clamp(
            e.occurred_at,
            e.clock_offset,
            received_at,
            previous["effective_at"] if previous is not None else None,
        )
        cursor = conn.execute(
            """
            INSERT INTO events (id, entity_type, entity_id, type, actor_id, device_id, device_seq,
                                occurred_at, clock_offset, effective_at, received_at, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                e.id,
                e.entity_type,
                e.entity_id,
                e.type,
                e.actor_id,
                e.device_id,
                e.device_seq,
                e.occurred_at,
                e.clock_offset,
                effective_at,
                received_at,
                dump_payload(e.payload_dict()),
            ),
        )
        stored = get(conn, e.id)
        if stored is None or stored.seq != cursor.lastrowid:
            raise RuntimeError("the event was not stored where the cursor says")

        # Imported here, not at the top: derived reads the log, so the modules would be circular.
        from gear_tracker import derived

        derived.refresh_entity(conn, stored.entity_type, stored.entity_id, stored.seq)
        conn.execute("RELEASE append_event" if nested else "COMMIT")
        return stored
    except BaseException:
        # A disk error can end the whole transaction, leaving nothing to roll back to.
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO append_event")
                conn.execute("RELEASE append_event")
            else:
                conn.execute("ROLLBACK")
        raise


SERVER_DEVICE = "server"
"""device_id for events the server originates itself, such as an Admin inviting a user."""

ASSISTANT_PREFIX = "mcp-"
"""What makes a device_id an assistant's, not an ordinary device's (FR-MCP-02). The client reads the same prefix."""


def append_server(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_type: str,
    entity_id: str,
    type: str,
    payload: dict[str, Any],
    now: int | None = None,
) -> Event:
    """Record something the server did, on the same log and under the same rules as a device."""
    now = now_ms() if now is None else now
    # Numbered inside the write, so a later number cannot be stored first.
    nested = conn.in_transaction
    conn.execute("SAVEPOINT append_server" if nested else "BEGIN IMMEDIATE")
    try:
        seq = conn.execute(
            "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'server_seq' "
            "RETURNING CAST(value AS INTEGER)"
        ).fetchone()[0]
        stored = append(
            conn,
            {
                "id": new_ulid(now),
                "entity_type": entity_type,
                "entity_id": entity_id,
                "type": type,
                "actor_id": actor_id,
                "device_id": SERVER_DEVICE,
                "device_seq": seq,
                "occurred_at": now,
                "clock_offset": 0,
                "payload": payload,
            },
            received_at=now,
        )
        conn.execute("RELEASE append_server" if nested else "COMMIT")
        return stored
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO append_server")
                conn.execute("RELEASE append_server")
            else:
                conn.execute("ROLLBACK")
        raise


def dump_payload(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def from_row(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        entity_type=row["entity_type"],
        entity_id=row["entity_id"],
        type=row["type"],
        actor_id=row["actor_id"],
        device_id=row["device_id"],
        device_seq=row["device_seq"],
        occurred_at=row["occurred_at"],
        clock_offset=row["clock_offset"],
        effective_at=row["effective_at"],
        received_at=row["received_at"],
        seq=row["seq"],
        payload=json.loads(row["payload"]),
    )


def get(conn: sqlite3.Connection, event_id: str) -> Event | None:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return from_row(row) if row is not None else None


def in_replay_order(
    conn: sqlite3.Connection, entity_type: str | None = None, entity_id: str | None = None
) -> Iterator[Event]:
    """The log in the order replay reads it: all of it, one kind, or one entity's slice."""
    clauses = [(c, v) for c, v in (("entity_type = ?", entity_type), ("entity_id = ?", entity_id)) if v is not None]
    where = " WHERE " + " AND ".join(c for c, _ in clauses) if clauses else ""
    args = tuple(v for _, v in clauses)
    rows = conn.execute(f"SELECT * FROM events{where} ORDER BY effective_at, device_id, device_seq", args)  # noqa: S608 - fixed clauses only
    for row in rows:
        yield from_row(row)


AUDIT_PAGE = 100
"""Audit rows per request (FR-USR-24). Enough to read a Friday evening; small enough to draw on a phone."""


@dataclass(frozen=True, slots=True)
class ItemScope:
    """What the audit log counts as one item's (FR-USR-37)."""

    items: list[str]
    """The item and every duplicate merged into it."""
    tickets: list[str]
    """Its repair tickets and found reports."""
    code_events: list[str]
    """Code binds to it, and releases from it."""


def audit_page(
    conn: sqlite3.Connection,
    *,
    type: str | None = None,
    actor_id: str | None = None,
    entity_type: str | None = None,
    first: date | None = None,
    last: date | None = None,
    item: ItemScope | None = None,
    offset: int = 0,
) -> tuple[list[Event], bool]:
    """One page of the audit log, and whether another follows (FR-USR-24). `first` and `last` are
    days where the group is, both inclusive. The app's /audit and the assistant both read it here."""
    if type is not None and type not in EVENT_TYPES:
        raise BadRequest(f"type must be one of {', '.join(sorted(EVENT_TYPES))}")
    if entity_type is not None and entity_type not in ENTITY_TYPES:
        raise BadRequest(f"entity_type must be one of {', '.join(sorted(ENTITY_TYPES))}")
    start, end = localtime.day_span(first, last)
    found = audit(
        conn,
        type=type,
        actor_id=actor_id,
        entity_type=entity_type,
        start=start,
        end=end,
        item=item,
        limit=AUDIT_PAGE + 1,
        offset=offset,
    )
    return found[:AUDIT_PAGE], len(found) > AUDIT_PAGE


def audit(
    conn: sqlite3.Connection,
    *,
    type: str | None = None,
    actor_id: str | None = None,
    entity_type: str | None = None,
    start: int | None = None,
    end: int | None = None,
    item: ItemScope | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Event]:
    """The whole log, newest first, narrowed to what an Admin asked for (FR-USR-24).

    `start` and `end` bound `effective_at`, half-open, so a day range built by
    localtime.day_span does not drop the last day. The order is replay order
    reversed, which the events_replay index serves either way round.
    """
    clauses = [
        (c, v)
        for c, v in (
            ("type = ?", type),
            ("actor_id = ?", actor_id),
            ("entity_type = ?", entity_type),
            ("effective_at >= ?", start),
            ("effective_at < ?", end),
        )
        if v is not None
    ]
    conditions = [c for c, _ in clauses]
    args: list[Any] = [v for _, v in clauses]
    if item is not None:
        conditions.append(_item_clause(item))
        args += _item_args(item)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    args += [limit, offset]
    rows = conn.execute(
        f"SELECT * FROM events{where} ORDER BY effective_at DESC, device_id DESC, device_seq DESC LIMIT ? OFFSET ?",  # noqa: S608
        args,
    )
    return [from_row(row) for row in rows]


def _marks(values: list[str]) -> str:
    return ", ".join("?" * len(values)) or "NULL"


def _item_clause(item: ItemScope) -> str:
    """Placeholders only; the values go in as arguments."""
    items, tickets, codes = _marks(item.items), _marks(item.tickets), _marks(item.code_events)
    line = f"(CASE WHEN type = 'object' THEN json_extract(value, '$.item_id') ELSE value END) IN ({items})"
    on_a_list = " OR ".join(
        f"EXISTS (SELECT 1 FROM json_each(events.payload, '{path}') WHERE {line})"  # noqa: S608
        for path in ("$.items", "$.generics")
    )
    return (
        f"((entity_type = 'item' AND entity_id IN ({items}))"
        f" OR (entity_type IN ('repair', 'found_report') AND entity_id IN ({tickets}))"
        f" OR (entity_type = 'code' AND id IN ({codes}))"
        f" OR (entity_type = 'reservation' AND (json_extract(payload, '$.item_id') IN ({items}) OR {on_a_list})))"
    )


def _item_args(item: ItemScope) -> list[str]:
    return [*item.items, *item.tickets, *item.code_events, *item.items * 3]


def code_events_for(conn: sqlite3.Connection, items: list[str]) -> list[str]:
    """Binds of a code to one of `items`, and releases from one (FR-USR-37). A release carries no item,
    so the code's own log says which item it left."""
    codes = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT entity_id FROM events WHERE entity_type = 'code' AND type = 'code_bound'"  # noqa: S608
            f" AND json_extract(payload, '$.item_id') IN ({_marks(items)})",
            items,
        )
    ]
    found: list[str] = []
    for code in codes:
        bound: object = None
        for e in in_replay_order(conn, "code", code):
            if e.type == "code_bound":
                bound = e.payload.get("item_id")
            if e.type in ("code_bound", "code_released") and bound in items:
                found.append(e.id)
            if e.type == "code_released":
                bound = None
    return found


def actors(conn: sqlite3.Connection) -> list[str]:
    """Every user with an entry in the log, deactivated included (FR-USR-06, FR-USR-36)."""
    rows = conn.execute("SELECT DISTINCT actor_id FROM events WHERE actor_id != ?", (PUBLIC_ACTOR,))
    return [row[0] for row in rows]


def since(conn: sqlite3.Connection, cursor: int, limit: int = 1000) -> list[Event]:
    """Events after a sync cursor, in seq order. This is what pull returns."""
    rows = conn.execute("SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?", (cursor, limit))
    return [from_row(r) for r in rows]


def lands_behind(conn: sqlite3.Connection, page: list[Event], snapshot: int) -> bool:
    """Whether an event in `page` sorts before an event of its entity at or below `snapshot`.

    Those are inside the device's snapshot, where its replay cannot put the earlier one beneath them.
    """
    earliest: dict[tuple[str, str], tuple[int, str, int]] = {}
    for e in page:
        key = (e.entity_type, e.entity_id)
        if key not in earliest or e.replay_key < earliest[key]:
            earliest[key] = e.replay_key
    for (entity_type, entity_id), (effective_at, device_id, device_seq) in earliest.items():
        row = conn.execute(
            "SELECT 1 FROM events WHERE entity_type = ? AND entity_id = ? AND seq <= ?"
            " AND (effective_at, device_id, device_seq) > (?, ?, ?) LIMIT 1",
            (entity_type, entity_id, snapshot, effective_at, device_id, device_seq),
        ).fetchone()
        if row is not None:
            return True
    return False
