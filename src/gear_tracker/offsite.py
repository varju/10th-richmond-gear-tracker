"""The host reports each off-site copy (FR-SET-14); an Admin reads it and chooses who hears when copies stop,
and after how many hours (FR-SET-15 to FR-SET-17); the hourly check mails them once (FR-SET-18, FR-SET-19).

Server-only tables (migrations 0017, 0018).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from gear_tracker import derived, notify, periodic
from gear_tracker.errors import BadRequest
from gear_tracker.events import Strict, is_https, now_ms

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
DEFAULT_STALE_HOURS = 36
MAX_STALE_HOURS = 720
MAX_DESTINATION = 200
MAX_LINK = 2000
CHECK_INTERVAL_S = 3600.0

StaleHours = Annotated[int, Field(ge=1, le=MAX_STALE_HOURS)]


class OffsiteSettings(Strict):
    """What an Admin sets on the Backups screen."""

    recipients: list[str]
    stale_hours: StaleHours


def record_sent(
    conn: sqlite3.Connection, destination: str, link: str | None = None, now: int | None = None
) -> dict[str, Any]:
    """The host's report that a copy landed off-site (FR-SET-14), with a link to the folder when it has one
    (FR-SET-21). No link clears the last one. Re-arms the overdue mail."""
    now = now_ms() if now is None else now
    text = re.sub(r"\s+", " ", destination).strip()
    if not text:
        raise BadRequest("say where the copy went")
    if len(text) > MAX_DESTINATION:
        raise BadRequest(f"keep where it went under {MAX_DESTINATION} characters")
    url = (link or "").strip() or None
    if url is not None and len(url) > MAX_LINK:
        raise BadRequest(f"keep the folder link under {MAX_LINK} characters")
    if url is not None and not is_https(url):
        raise BadRequest("the folder link must be an https:// address")
    conn.execute(
        "UPDATE offsite SET sent_at = ?, destination = ?, destination_url = ?, warned_at = NULL WHERE id = 1",
        (now, text, url),
    )
    return describe(conn, now)


def describe(conn: sqlite3.Connection, now: int | None = None) -> dict[str, Any]:
    """What the Backups screen and the assistant show."""
    now = now_ms() if now is None else now
    row = conn.execute("SELECT sent_at, destination, destination_url, stale_hours FROM offsite WHERE id = 1").fetchone()
    sent_at = row["sent_at"]
    return {
        "sent_at": sent_at,
        "destination": row["destination"],
        "destination_url": row["destination_url"],
        "stale_hours": row["stale_hours"],
        "overdue": sent_at is not None and now - sent_at > row["stale_hours"] * HOUR_MS,
        "recipients": [{"id": r["id"], "name": r["name"]} for r in _recipients(conn)],
    }


def save(conn: sqlite3.Connection, body: OffsiteSettings, now: int | None = None) -> dict[str, Any]:
    """Replace the recipients and set the threshold. Only active Admins can be chosen."""
    now = now_ms() if now is None else now
    ids = list(dict.fromkeys(body.recipients))
    for user_id in ids:
        user = derived.get_entity(conn, "user", user_id)
        has_account = conn.execute("SELECT 1 FROM accounts WHERE user_id = ?", (user_id,)).fetchone() is not None
        if not (has_account and user and user.get("role") == "admin" and user.get("active", True)):
            raise BadRequest("only an active Admin can be mailed about backups")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM offsite_recipients")
        for user_id in ids:
            conn.execute("INSERT INTO offsite_recipients (user_id) VALUES (?)", (user_id,))
        conn.execute(
            "UPDATE offsite SET warned_at = CASE WHEN stale_hours = ? OR ? - sent_at > ? THEN warned_at END,"
            " stale_hours = ? WHERE id = 1",
            (body.stale_hours, now, body.stale_hours * HOUR_MS, body.stale_hours),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return describe(conn, now)


def _recipients(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Chosen and still an active Admin: id, name, email."""
    return conn.execute(
        """
        SELECT r.user_id AS id, json_extract(e.state, '$.name') AS name, a.email AS email
        FROM offsite_recipients r
        JOIN accounts a ON a.user_id = r.user_id
        JOIN entities e ON e.entity_id = r.user_id AND e.entity_type = 'user'
        WHERE json_extract(e.state, '$.role') = 'admin' AND json_extract(e.state, '$.active') = 1
        ORDER BY name
        """
    ).fetchall()


def check(conn: sqlite3.Connection, now: int | None = None) -> bool:
    """Mail the chosen Admins once when the last copy is overdue (FR-SET-18). True when a message went.

    Nothing before the first report (FR-SET-19). Sending nothing does not count as warned: the next check
    tries again.
    """
    now = now_ms() if now is None else now
    row = conn.execute("SELECT * FROM offsite WHERE id = 1").fetchone()
    if row["sent_at"] is None or row["warned_at"] is not None:
        return False
    if now - row["sent_at"] <= row["stale_hours"] * HOUR_MS:
        return False
    active = _recipients(conn)
    sent = notify.offsite_overdue(
        conn, to=[r["email"] for r in active], sent_at=row["sent_at"], destination=row["destination"], now=now
    )
    if not sent:
        logger.warning("off-site backups are overdue and nobody could be mailed")
    else:
        conn.execute("UPDATE offsite SET warned_at = ? WHERE id = 1 AND sent_at = ?", (now, row["sent_at"]))
    return sent > 0


def start_background_check(db_path: str | Path, interval_s: float = CHECK_INTERVAL_S) -> Callable[[], None]:
    return periodic.start(db_path, "offsite-check", check, interval_s)
