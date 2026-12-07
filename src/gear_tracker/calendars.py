"""Calendar feeds an Admin points at the group's own calendar (FR-RES-20).

The group's events live in a handful of ICS feeds. An Admin pastes the feed
URLs in here; the server fetches and parses them, keeping only events from
7 days ago to 180 days ahead, and ships the names and dates to every device
through sync so the reservation form and a scanning session can suggest them
offline. Events are not entities on the log -- they are reference data the
server owns, the same shape as the mail settings.

A feed's URL can carry a private token (a "secret address" a calendar
provider hands out). Like the mail password (mail.py, migration 0006), it
lives only in the `calendar_feeds` table, is never written to the event log,
and is never sent to a device (NFR-SEC-10). An Admin is shown it redacted to
host and path.

Refreshed hourly from a background thread started with the app
(`start_background_refresh`), right after a feed is added, and on demand
("Refresh now"). A failed fetch records the error and keeps the events from
the last successful fetch.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import ssl
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any, cast
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from dateutil.rrule import rruleset, rrulestr
from icalendar import Calendar, vRecur
from pydantic import BeforeValidator, StringConstraints

from gear_tracker import periodic
from gear_tracker.errors import NotFound
from gear_tracker.events import HttpsUrl, Strict, now_ms
from gear_tracker.localtime import ZONE
from gear_tracker.ulid import new_ulid

logger = logging.getLogger(__name__)

TIMEOUT_S = 15
"""An Admin, or the refresh thread, is waiting; better a clear failure than a hang (mirrors mail.TIMEOUT_S)."""

LOOKBACK_DAYS = 7
LOOKAHEAD_DAYS = 180

REFRESH_INTERVAL_S = 3600.0


def _trimmed(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


FeedUrl = Annotated[HttpsUrl, StringConstraints(max_length=2000), BeforeValidator(_trimmed)]
FeedLabel = Annotated[str, StringConstraints(max_length=200)]


class FeedInput(Strict):
    url: FeedUrl
    label: FeedLabel = ""


def redact(url: str) -> str:
    """Host and path only. The query string is where a private token lives (NFR-SEC-10)."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _row_to_feed(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "label": row["label"],
        "url_redacted": redact(row["url"]),
        "added_at": row["added_at"],
        "last_fetched_at": row["last_fetched_at"],
        "last_error": row["last_error"],
    }


def list_feeds(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM calendar_feeds ORDER BY added_at").fetchall()
    return [_row_to_feed(row) for row in rows]


def add_feed(conn: sqlite3.Connection, body: FeedInput, now: int | None = None) -> dict[str, Any]:
    """Add a feed and fetch it once right away, so an Admin sees at a glance whether the URL works."""
    now = now_ms() if now is None else now
    feed_id = new_ulid(now)
    conn.execute(
        "INSERT INTO calendar_feeds (id, url, label, added_at) VALUES (?, ?, ?, ?)",
        (feed_id, body.url, body.label, now),
    )
    return refresh_feed(conn, feed_id, now=now)


def remove_feed(conn: sqlite3.Connection, feed_id: str) -> None:
    cur = conn.execute("DELETE FROM calendar_feeds WHERE id = ?", (feed_id,))
    if cur.rowcount == 0:
        raise NotFound("no such calendar feed")


TLS = ssl.create_default_context()


class _HttpsRedirectsOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            fp.close()
            raise ValueError("feed redirected away from https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url: str) -> str:
    if urlsplit(url).scheme != "https":
        raise ValueError("feed URL is not https")
    opener = build_opener(HTTPSHandler(context=TLS), _HttpsRedirectsOnly)
    request = Request(url, headers={"User-Agent": "gear-tracker-calendar/1"})  # noqa: S310 - https checked above
    with opener.open(request, timeout=TIMEOUT_S) as response:
        return response.read().decode("utf-8", errors="replace")


def refresh_feed(conn: sqlite3.Connection, feed_id: str, now: int | None = None) -> dict[str, Any]:
    """Fetch and parse one feed. A failure records `last_error` and keeps the events already stored."""
    now = now_ms() if now is None else now
    row = conn.execute("SELECT * FROM calendar_feeds WHERE id = ?", (feed_id,)).fetchone()
    if row is None:
        raise NotFound("no such calendar feed")
    try:
        text = _fetch(row["url"])
        found = parse_ics(text, now)
    except Exception as exc:
        if isinstance(exc, URLError | OSError | ValueError):
            message = str(exc) or repr(exc)
            logger.warning("calendar feed %s could not be fetched: %s", feed_id, exc)
        else:
            message = "could not read this feed"
            logger.exception("calendar feed %s failed unexpectedly", feed_id)
        conn.execute("UPDATE calendar_feeds SET last_error = ? WHERE id = ?", (message, feed_id))
        return _row_to_feed(conn.execute("SELECT * FROM calendar_feeds WHERE id = ?", (feed_id,)).fetchone())

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM calendar_events WHERE feed_id = ?", (feed_id,))
        conn.executemany(
            "INSERT OR REPLACE INTO calendar_events (feed_id, uid, summary, starts, ends, all_day) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(feed_id, e["uid"], e["summary"], e["starts"], e["ends"], int(e["all_day"])) for e in found],
        )
        conn.execute("UPDATE calendar_feeds SET last_fetched_at = ?, last_error = NULL WHERE id = ?", (now, feed_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return _row_to_feed(conn.execute("SELECT * FROM calendar_feeds WHERE id = ?", (feed_id,)).fetchone())


def refresh_all(conn: sqlite3.Connection, now: int | None = None) -> list[dict[str, Any]]:
    """Every feed, one at a time. One bad feed does not stop the rest."""
    now = now_ms() if now is None else now
    feeds = []
    for row in conn.execute("SELECT id FROM calendar_feeds ORDER BY added_at").fetchall():
        feeds.append(refresh_feed(conn, row["id"], now=now))
    return feeds


def _prefixed(label: str | None, summary: str) -> str:
    label = (label or "").strip()
    head = summary[: len(label)]
    if not label or (head.casefold() == label.casefold() and not summary[len(label) : len(label) + 1].isalnum()):
        return summary
    return f"{label}: {summary}"


def upcoming_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """What a device gets at sync: every kept event, across every feed, oldest first.

    A feed's label prefixes the summary ("Cubs: Fall camp"), unless the summary already starts with it.
    """
    rows = conn.execute(
        "SELECT e.uid, e.summary, f.label, e.starts, e.ends, e.all_day "
        "FROM calendar_events e JOIN calendar_feeds f ON f.id = e.feed_id ORDER BY e.starts, e.ends, e.uid"
    ).fetchall()
    return [
        {
            "uid": row["uid"],
            "summary": _prefixed(row["label"], row["summary"]),
            "starts": row["starts"],
            "ends": row["ends"],
            "all_day": bool(row["all_day"]),
        }
        for row in rows
    ]


# --- parsing -------------------------------------------------------------------------------


def _local_date(value: datetime) -> date:
    """The calendar day an instant fell on where the group is (NFR-DATA-12).

    A naive value (no TZID, "floating" in the ICS sense) is read as already
    local, which is what most small feeds mean by it.
    """
    if value.tzinfo is not None:
        value = value.astimezone(ZONE)
    return value.date()


def _duration(component: Any) -> timedelta | None:
    dtend = component.get("dtend")
    if dtend is not None:
        return dtend.dt - component["dtstart"].dt
    length = component.get("duration")
    if length is None:
        return None
    if not isinstance(length.dt, timedelta):
        raise TypeError("DURATION is not a duration")
    if length.dt < timedelta(0):
        raise ValueError("DURATION is negative")
    return length.dt


def _in_frame(value: Any, start: datetime, all_day: bool, as_written: bool = False) -> datetime:
    """A date or datetime in the start's frame: zoned, floating or all-day.

    `as_written` keeps an all-day start's date as the value spells it, with no zone conversion.
    """
    if not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time() if all_day else start.timetz())
    if all_day:
        day = value.date() if as_written or value.tzinfo is None else value.astimezone(ZONE).date()
        return datetime.combine(day, datetime.min.time())
    if start.tzinfo is not None and value.tzinfo is None:
        return value.replace(tzinfo=start.tzinfo)
    if start.tzinfo is None and value.tzinfo is not None:
        return value.astimezone(ZONE).replace(tzinfo=None)
    return value


def _exdates(component: Any, start: datetime, all_day: bool) -> tuple[set[datetime], set[date]]:
    """EXDATE values: instants in the start's frame, and the days a date-only value on a timed start cancels.

    A PERIOD counts as its start.
    """
    raw = component.get("exdate")
    instants: set[datetime] = set()
    days: set[date] = set()
    if raw is None:
        return instants, days
    for entry in raw if isinstance(raw, list) else [raw]:
        try:
            items = list(getattr(entry, "dts", [entry]))
        except ValueError:
            logger.warning("could not parse an EXDATE; skipping it")
            continue
        for item in items:
            value = getattr(item, "dt", item)
            if isinstance(value, tuple):
                value = value[0]
            if not all_day and not isinstance(value, datetime):
                days.add(value)
            else:
                instants.add(_in_frame(value, start, all_day, as_written=all_day))
    return instants, days


def _rdates(component: Any, start: datetime, all_day: bool) -> list[datetime]:
    """RDATE values in the start's frame. A PERIOD counts as its start."""
    raw = component.get("rdate")
    if raw is None:
        return []
    out: list[datetime] = []
    for entry in raw if isinstance(raw, list) else [raw]:
        try:
            items = list(getattr(entry, "dts", [entry]))
        except ValueError:
            logger.warning("could not parse an RDATE; skipping it")
            continue
        for item in items:
            value = getattr(item, "dt", item)
            if isinstance(value, tuple):
                value = value[0]
            value = _in_frame(value, start, all_day, as_written=all_day)
            out.append(value)
    return out


def _rule_text(rrule_prop: Any, start: datetime) -> str:
    """The RRULE text with UNTIL put in the start's frame, which dateutil requires.

    A zoned start needs a UTC UNTIL; a floating start needs a zone-less one in
    local time. A date UNTIL means the end of that day.
    """
    recur = vRecur(rrule_prop)
    until = recur.get("UNTIL")
    if until:
        value = until[0]
        if not isinstance(value, datetime):
            value = datetime.combine(value, time(23, 59, 59))
        if start.tzinfo is not None:
            value = (value if value.tzinfo else value.replace(tzinfo=start.tzinfo)).astimezone(UTC)
        elif value.tzinfo is not None:
            value = value.astimezone(ZONE).replace(tzinfo=None)
        recur["UNTIL"] = [value]
    return recur.to_ical().decode()


def _occurrences(
    component: Any, window_start: date, window_end: date, replaced: frozenset[Any] = frozenset()
) -> list[tuple[Any, Any]]:
    """One (start, end) pair per occurrence that could touch the window, single or recurring.

    Recurrence is expanded with dateutil's RRULE parser, plus any RDATE values.
    A rule or RDATE that cannot be read is skipped; if nothing can be read, the
    feed's one instance is kept unless an override replaces it. Occurrences still running at the window's start count.
    `replaced` holds RECURRENCE-ID values of override events; those occurrences are skipped.
    DTSTART is always the first instance and counts toward COUNT (RFC 5545).
    """
    dtstart_prop = component.get("dtstart")
    dtstart = dtstart_prop.dt
    duration = _duration(component)

    def end_of(start: Any) -> Any:
        return start + duration if duration is not None else start

    all_day = isinstance(dtstart, date) and not isinstance(dtstart, datetime)
    start_dt = datetime.combine(dtstart, datetime.min.time()) if all_day else dtstart
    skipped = {_in_frame(value, start_dt, all_day, as_written=True) for value in replaced}
    is_override = "recurrence-id" in component
    exdates, exdays = (set(), set()) if is_override else _exdates(component, start_dt, all_day)
    zone = start_dt.tzinfo
    own_zone = zone if zone is not None and zone != UTC and getattr(zone, "key", None) != "UTC" else None

    def cancelled(occurrence: datetime) -> bool:
        if occurrence in exdates or occurrence in skipped or all_day:
            return occurrence in exdates or occurrence in skipped
        day = occurrence.astimezone(own_zone).date() if own_zone else _local_date(occurrence)
        return day in exdays

    single = [] if cancelled(start_dt) else [(dtstart, end_of(dtstart))]

    rrule_prop = None if is_override else component.get("rrule")
    if rrule_prop is None and (is_override or component.get("rdate") is None):
        return single
    aware = start_dt.tzinfo is not None
    rule = rruleset()
    parsed = 0
    rules = [] if rrule_prop is None else rrule_prop if isinstance(rrule_prop, list) else [rrule_prop]
    for prop in rules:
        try:
            parsed_rule = rrulestr(_rule_text(prop, start_dt), dtstart=start_dt)
            count = vRecur(prop).get("COUNT")
            if count and parsed_rule.after(start_dt, inc=True) != start_dt:
                parsed_rule = parsed_rule.replace(count=count[0] - 1) if count[0] > 1 else None
            if parsed_rule is not None:
                rule.rrule(parsed_rule)
            parsed += 1
        except ValueError, TypeError:
            logger.warning("could not parse a recurrence rule; skipping it")
    extra = _rdates(component, start_dt, all_day)
    if rules and not parsed and not extra:
        return single
    rule.rdate(start_dt)
    for value in extra:
        rule.rdate(value)

    pad = timedelta(days=1)
    between_start = datetime.combine(
        window_start - pad - max(duration or timedelta(0), timedelta(0)), datetime.min.time()
    )
    between_end = datetime.combine(window_end + pad, datetime.min.time())
    if aware:
        between_start, between_end = between_start.replace(tzinfo=UTC), between_end.replace(tzinfo=UTC)

    out: list[tuple[Any, Any]] = []
    for occurrence in rule.between(between_start, between_end, inc=True):
        start = occurrence.date() if all_day else occurrence
        if cancelled(occurrence):
            continue
        out.append((start, end_of(start)))
    return out


def _uid_of(component: Any, summary: str, dtstart: Any) -> str:
    raw = component.get("uid")
    # Some feeds omit UID. A stable stand-in, so a re-fetch replaces the same row rather than
    # piling up duplicates.
    uid = str(raw) if raw else hashlib.sha1(f"{summary}|{dtstart}".encode(), usedforsecurity=False).hexdigest()
    rid = component.get("recurrence-id")
    if rid is None:
        return uid
    # An override is its own instance; its own uid keeps a move onto another instance's start from replacing that row.
    return "/".join([uid, *(v.to_ical().decode() for v in (rid if isinstance(rid, list) else [rid]))])


def _is_cancelled(component: Any) -> bool:
    return str(component.get("status", "")).upper() == "CANCELLED"


def _moves_or_cancels(component: Any) -> bool:
    """An override replaces its instance only if it says where the instance went, or that it is gone."""
    return "recurrence-id" in component and (component.get("dtstart") is not None or _is_cancelled(component))


def _event_rows(
    component: Any, replaced: dict[str, set[Any]], window_start: date, window_end: date
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if component.get("dtstart") is None or _is_cancelled(component):
        return out
    summary = str(component.get("summary", ""))
    dtstart = component["dtstart"].dt
    all_day = isinstance(dtstart, date) and not isinstance(dtstart, datetime)
    uid = _uid_of(component, summary, dtstart)
    is_master = "recurrence-id" not in component and component.get("uid")
    skip = frozenset(replaced.get(str(component["uid"]), ())) if is_master else frozenset()
    for start, end in _occurrences(component, window_start, window_end, skip):
        if all_day:
            starts, ends = start, end
            if ends > starts:
                ends = ends - timedelta(days=1)  # DTEND on an all-day event is exclusive
        else:
            starts, ends = _local_date(start), _local_date(end)
        if starts > window_end or ends < window_start:
            continue
        out.append(
            {
                "uid": uid,
                "summary": summary,
                "starts": starts.isoformat(),
                "ends": ends.isoformat(),
                "all_day": all_day,
            }
        )
    return out


def parse_ics(text: str, now: int) -> list[dict[str, Any]]:
    """Every event, and every occurrence of a recurring one, touching the keep window.

    The window is 7 days ago to 180 days ahead of `now`, measured in the
    group's own calendar day (NFR-DATA-12).
    """
    calendar = Calendar.from_ical(text)
    today = datetime.fromtimestamp(now / 1000, tz=UTC).astimezone(ZONE).date()
    window_start = today - timedelta(days=LOOKBACK_DAYS)
    window_end = today + timedelta(days=LOOKAHEAD_DAYS)

    skipped = 0
    read = 0

    def rows_of(component: Any, replaced: dict[str, set[Any]]) -> list[dict[str, Any]] | None:
        nonlocal skipped, read
        try:
            rows = _event_rows(component, replaced, window_start, window_end)
        except AttributeError, TypeError, ValueError:
            logger.warning("skipping calendar event %s that could not be read", component.get("uid"), exc_info=True)
            skipped += 1
            return None
        read += 1
        return rows

    cancelled_series = {
        str(c["uid"]) for c in calendar.walk("VEVENT") if c.get("uid") and "recurrence-id" not in c and _is_cancelled(c)
    }
    replaced: dict[str, set[Any]] = {}
    override_rows: dict[int, list[dict[str, Any]] | None] = {}
    for component in calendar.walk("VEVENT"):
        if not component.get("uid") or not _moves_or_cancels(component) or str(component["uid"]) in cancelled_series:
            continue
        try:
            value = cast(Any, component["recurrence-id"]).dt
        except AttributeError, ValueError:
            value = None
        if not isinstance(value, date):
            logger.warning("could not parse a RECURRENCE-ID; skipping it")
            continue
        rows = override_rows[id(component)] = rows_of(component, {})
        if rows is not None:
            replaced.setdefault(str(component["uid"]), set()).add(value)

    out: list[dict[str, Any]] = []
    for component in calendar.walk("VEVENT"):
        if "recurrence-id" in component and component.get("uid") and str(component["uid"]) in cancelled_series:
            continue
        rows = override_rows[id(component)] if id(component) in override_rows else rows_of(component, replaced)
        out.extend(rows or [])
    if skipped and not read:
        raise ValueError("no event in the feed could be read")
    return out


# --- background refresh ---------------------------------------------------------------------


def start_background_refresh(db_path: Any, interval_s: float = REFRESH_INTERVAL_S) -> Callable[[], None]:
    """Refresh every feed hourly, on its own thread and its own connection.

    Started from app.py's lifespan, so it runs for as long as the server does
    and stops when it shuts down. Harmless with no feeds configured, which is
    every test database: each tick finds nothing to fetch and returns at once.
    Returns a function that stops the thread and waits for it to exit.
    """
    return periodic.start(db_path, "calendar-refresh", refresh_all, interval_s)
