"""Calendar feeds: parsing a real ICS file, fetching from a real HTTPS server, and reaching sync."""

from __future__ import annotations

import ssl
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest
import trustme
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gear_tracker import calendars, sync
from gear_tracker.app import create_app
from gear_tracker.db import open_db
from gear_tracker.errors import NotFound
from gear_tracker.sync import Principal

FIXTURE = (Path(__file__).parent / "calendar_fixture.ics").read_text()
NOW = int(datetime(2026, 3, 20, 12, 0, tzinfo=UTC).timestamp() * 1000)
"""Fixed "now" for every test: 2026-09-10 (the single event) is within 180 days, and the weekly
meeting's first few occurrences (from 2026-02-01) are more than 7 days before it, so window
truncation is exercised without either boundary depending on the wall clock."""


# --- parsing, no network ------------------------------------------------------------------


def test_parse_ics_fixture_has_a_normal_all_day_and_recurring_event():
    found = calendars.parse_ics(FIXTURE, NOW)

    single = [e for e in found if e["uid"] == "troop-meeting-1@example.org"]
    assert single == [
        {
            "uid": "troop-meeting-1@example.org",
            "summary": "Troop Meeting",
            "starts": "2026-09-10",
            "ends": "2026-09-10",
            "all_day": False,
        }
    ]

    all_day = [e for e in found if e["uid"] == "spring-camp@example.org"]
    # DTEND on an all-day event is exclusive (20260504); the kept range ends the day before.
    assert all_day == [
        {
            "uid": "spring-camp@example.org",
            "summary": "Spring Camp",
            "starts": "2026-05-01",
            "ends": "2026-05-03",
            "all_day": True,
        }
    ]

    weekly = [e for e in found if e["uid"] == "weekly-meeting@example.org"]
    # The feed has 30 occurrences from 2026-02-01; only those inside the 7-day-back window survive.
    assert 1 < len(weekly) < 30
    assert all(e["starts"] >= "2026-03-13" for e in weekly)
    assert all(not e["all_day"] for e in weekly)


def _ics(*events: str) -> str:
    return "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//t//\n" + "".join(events) + "END:VCALENDAR\n"


def _event(uid: str, *lines: str) -> str:
    return "BEGIN:VEVENT\n" + f"UID:{uid}\nSUMMARY:{uid}\n" + "".join(f"{x}\n" for x in lines) + "END:VEVENT\n"


def test_a_time_zone_weekly_rule_with_count_keeps_every_occurrence():
    text = _ics(
        _event(
            "tz",
            "DTSTART;TZID=America/Vancouver:20260325T190000",
            "DTEND;TZID=America/Vancouver:20260325T203000",
            "RRULE:FREQ=WEEKLY;COUNT=3",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-04-01", "2026-04-08"]


@pytest.mark.parametrize(
    "bad",
    [
        ("DTSTART;VALUE=DATE:20260325", "DTEND:20260325T203000Z"),
        ("DTSTART:not-a-date", "DTEND:20260325T203000Z"),
    ],
)
def test_a_malformed_event_is_skipped_and_the_rest_of_the_feed_is_kept(bad):
    text = _ics(
        _event("bad", *bad),
        _event("good", "DTSTART;VALUE=DATE:20260326", "DTEND;VALUE=DATE:20260327"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["uid"] for e in found] == ["good"]


def test_a_floating_weekly_rule_with_a_utc_until_keeps_every_occurrence():
    text = _ics(
        _event(
            "floating",
            "DTSTART:20260325T190000",
            "DTEND:20260325T203000",
            "RRULE:FREQ=WEEKLY;UNTIL=20260415T000000Z",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-04-01", "2026-04-08"]


@pytest.mark.parametrize("until", ["20260415", "20260415T000000", "20260415T000000Z"])
def test_a_time_zone_rule_accepts_any_form_of_until(until):
    text = _ics(
        _event(
            "tzuntil",
            "DTSTART;TZID=America/Vancouver:20260325T190000",
            f"RRULE:FREQ=WEEKLY;UNTIL={until}",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-04-01", "2026-04-08"] + (
        ["2026-04-15"] if until == "20260415" else []
    )


def test_a_floating_until_in_utc_is_read_in_local_time():
    text = _ics(_event("edge", "DTSTART:20260325T190000", "RRULE:FREQ=WEEKLY;UNTIL=20260409T000000Z"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-04-01"]


def test_an_all_day_weekly_rule_still_expands():
    text = _ics(
        _event("allday", "DTSTART;VALUE=DATE:20260325", "DTEND;VALUE=DATE:20260326", "RRULE:FREQ=WEEKLY;COUNT=3")
    )
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["ends"], e["all_day"]) for e in found] == [
        ("2026-03-25", "2026-03-25", True),
        ("2026-04-01", "2026-04-01", True),
        ("2026-04-08", "2026-04-08", True),
    ]


def test_an_event_with_two_repeat_rules_keeps_both_series():
    text = _ics(
        _event(
            "two",
            "DTSTART:20260325T190000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2",
            "RRULE:FREQ=WEEKLY;BYDAY=TH;COUNT=2",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-03-26", "2026-03-30"]


def test_a_bad_rule_beside_a_good_one_keeps_the_good_series():
    text = _ics(
        _event(
            "mixed",
            "DTSTART:20260325T190000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2",
            "RRULE:FREQ=WEEKLY;BYDAY=TH;BYSETPOS=0",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-03-30"]


def test_a_start_the_rule_skips_is_still_the_first_date():
    text = _ics(_event("skip", "DTSTART:20260325T190000", "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-25", "2026-03-30"]


def test_an_exdate_on_a_start_the_rule_skips_drops_it():
    text = _ics(
        _event(
            "skipex",
            "DTSTART:20260325T190000",
            "EXDATE:20260325T190000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30"]


def test_an_rdate_adds_a_date_to_a_rule():
    text = _ics(
        _event(
            "rd",
            "DTSTART:20260330T190000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO;COUNT=2",
            "RDATE:20260402T190000",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30", "2026-04-02", "2026-04-06"]


def test_an_rdate_without_a_rule_adds_to_the_start():
    text = _ics(_event("rd2", "DTSTART;VALUE=DATE:20260401", "RDATE;VALUE=DATE:20260408,20260415"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-04-01", "2026-04-08", "2026-04-15"]


def test_an_exdate_drops_an_rdate():
    text = _ics(_event("rd3", "DTSTART:20260401T190000", "RDATE:20260408T190000", "EXDATE:20260408T190000"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-04-01"]


def _weekly(uid: str, start: str, exdate: str, count: int = 2) -> list[str]:
    text = _ics(_event(uid, start, f"RRULE:FREQ=WEEKLY;COUNT={count}", exdate))
    return [e["starts"] for e in calendars.parse_ics(text, NOW)]


def test_a_utc_exdate_cancels_a_floating_occurrence():
    assert _weekly("ex1", "DTSTART:20260401T190000", "EXDATE:20260409T020000Z") == ["2026-04-01"]


def test_a_floating_exdate_cancels_a_zoned_occurrence():
    start = "DTSTART;TZID=America/Vancouver:20260401T190000"
    assert _weekly("ex2", start, "EXDATE:20260408T190000") == ["2026-04-01"]


def test_a_date_exdate_cancels_a_timed_occurrence_on_that_local_day():
    assert _weekly("ex3", "DTSTART:20260401T190000", "EXDATE;VALUE=DATE:20260408") == ["2026-04-01"]


def test_a_date_exdate_cancels_a_zoned_occurrence():
    start = "DTSTART;TZID=America/Vancouver:20260401T190000"
    assert _weekly("ex4", start, "EXDATE;VALUE=DATE:20260408") == ["2026-04-01"]


def test_a_broken_exdate_is_skipped():
    assert _weekly("ex5", "DTSTART:20260401T190000", "EXDATE:garbage") == ["2026-04-01", "2026-04-08"]


def test_a_utc_exdate_cancels_an_rdate_in_another_frame():
    text = _ics(_event("ex6", "DTSTART:20260401T190000", "RDATE:20260408T190000", "EXDATE:20260409T020000Z"))
    assert [e["starts"] for e in calendars.parse_ics(text, NOW)] == ["2026-04-01"]


def test_a_zoned_midnight_exdate_on_an_all_day_event_cancels_that_date():
    start = "DTSTART;VALUE=DATE:20260401"
    assert _weekly("ex7", start, "EXDATE:20260408T000000Z") == ["2026-04-01"]


def test_a_period_exdate_counts_as_its_start():
    start = "DTSTART:20260401T190000"
    assert _weekly("ex8", start, "EXDATE;VALUE=PERIOD:20260408T190000/PT1H") == ["2026-04-01"]


def test_a_date_exdate_cancels_a_local_evening_occurrence_of_a_utc_start():
    assert _weekly("ex9", "DTSTART:20260402T020000Z", "EXDATE;VALUE=DATE:20260401") == ["2026-04-08"]


def test_a_date_exdate_cancels_every_occurrence_that_day():
    text = _ics(
        _event(
            "ex10",
            "DTSTART:20260401T090000",
            "RRULE:FREQ=DAILY;COUNT=4;BYHOUR=9,19",
            "EXDATE;VALUE=DATE:20260401",
        )
    )
    assert [e["starts"] for e in calendars.parse_ics(text, NOW)] == ["2026-04-02", "2026-04-02"]


def test_an_exdate_on_the_start_of_an_unreadable_rule_drops_it():
    text = _ics(_event("ex11", "DTSTART:20260401T190000", "RRULE:FREQ=BOGUS", "EXDATE:20260401T190000"))
    assert calendars.parse_ics(text, NOW) == []


def test_an_exdate_on_a_single_event_drops_it():
    text = _ics(_event("ex12", "DTSTART:20260401T190000", "EXDATE:20260401T190000"))
    assert calendars.parse_ics(text, NOW) == []


def test_a_broken_rdate_is_skipped():
    text = _ics(_event("rd4", "DTSTART:20260401T190000", "RDATE:garbage"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-04-01"]


def test_a_period_rdate_counts_as_its_start():
    text = _ics(_event("rd5", "DTSTART:20260401T190000", "RDATE;VALUE=PERIOD:20260408T190000Z/PT1H"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-04-01", "2026-04-08"]


def test_a_utc_rdate_on_an_all_day_event_lands_on_the_day_as_written():
    text = _ics(_event("rd6", "DTSTART;VALUE=DATE:20260401", "RDATE:20260409T030000Z"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-04-01", "2026-04-09"]


def test_an_exdate_cancels_an_rdate_on_an_all_day_event():
    text = _ics(_event("rd8", "DTSTART;VALUE=DATE:20260401", "RDATE:20260409T020000Z", "EXDATE:20260409T020000Z"))
    assert [e["starts"] for e in calendars.parse_ics(text, NOW)] == ["2026-04-01"]


def test_a_date_exdate_is_in_the_zone_of_a_zoned_start():
    start = "DTSTART;TZID=Europe/London:20260401T060000"
    assert _weekly("ex13", start, "EXDATE;VALUE=DATE:20260408") == ["2026-03-31"]


def test_an_override_ignores_exdate():
    text = _ics(
        _event("ov", "DTSTART:20260401T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("ov", "DTSTART:20260408T200000", "RECURRENCE-ID:20260408T190000", "EXDATE:20260408T200000"),
    )
    assert [e["starts"] for e in calendars.parse_ics(text, NOW)] == ["2026-04-01", "2026-04-08"]


def test_a_running_multi_day_event_with_an_rdate_is_kept():
    text = _ics(_event("rd7", "DTSTART;VALUE=DATE:20260301", "DTEND;VALUE=DATE:20260326", "RDATE;VALUE=DATE:20260501"))
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-01", "2026-05-01"]


def test_a_running_multi_day_event_with_a_rule_is_kept():
    text = _ics(
        _event(
            "rd8",
            "DTSTART;VALUE=DATE:20260301",
            "DTEND;VALUE=DATE:20260326",
            "RRULE:FREQ=MONTHLY;COUNT=3",
        )
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-01", "2026-04-01", "2026-05-01"]


def test_redact_hides_the_query_string_where_a_private_token_lives():
    assert calendars.redact("https://cal.example.org/private/abc123/basic.ics?token=SECRET") == (
        "https://cal.example.org/private/abc123/basic.ics"
    )


def test_a_feed_url_is_trimmed():
    assert calendars.FeedInput(url=" https://example.org/feed.ics\n").url == "https://example.org/feed.ics"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://example.org/feed.ics", "ftp://example.org/feed.ics"])
def test_a_feed_url_must_be_https(url):
    with pytest.raises(ValidationError):
        calendars.FeedInput(url=url)


# --- fetching, over real HTTPS --------------------------------------------------------------


MOVED_ONTO_ANOTHER = _ics(
    _event("mv6", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
    "BEGIN:VEVENT\nUID:mv6\nSUMMARY:Moved\nRECURRENCE-ID:20260406T190000\nDTSTART:20260413T190000\nEND:VEVENT\n",
)

SAME_DAY_RDATE = _ics(
    _event("sd1", "DTSTART:20260404T180000", "DURATION:PT8H", "RRULE:FREQ=WEEKLY;COUNT=2", "RDATE:20260404T090000")
)
TWICE_A_DAY = _ics(_event("sd2", "DTSTART:20260404T090000", "DURATION:PT6H", "RRULE:FREQ=HOURLY;INTERVAL=12;COUNT=2"))
SAME_DATES = _ics(_event("sd3", "DTSTART:20260404T090000", "DURATION:PT1H", "RDATE:20260404T140000"))


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path in ("/to-http", "/to-https"):
            scheme = self.path.removeprefix("/to-")
            self.send_response(302)
            port = cast(ThreadingHTTPServer, self.server).server_port
            self.send_header("Location", f"{scheme}://127.0.0.1:{port}/feed.ics")
            self.end_headers()
        elif self.path in (
            bodies := {
                "/feed.ics": FIXTURE,
                "/moved.ics": MOVED_ONTO_ANOTHER,
                "/same-day-rdate.ics": SAME_DAY_RDATE,
                "/twice-a-day.ics": TWICE_A_DAY,
                "/same-dates.ics": SAME_DATES,
            }
        ):
            body = bodies[self.path].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # quiet; pytest -s would otherwise be noisy
        pass


@pytest.fixture
def ics_server(monkeypatch):
    """A real HTTPS server on localhost, trusted via a test CA, serving the fixture at /feed.ics and 404 elsewhere."""
    ca = trustme.CA()
    server_tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_tls.minimum_version = ssl.TLSVersion.TLSv1_2
    ca.issue_cert("127.0.0.1").configure_cert(server_tls)
    client_tls = ssl.create_default_context()
    ca.configure_trust(client_tls)
    monkeypatch.setattr(calendars, "TLS", client_tls)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = server_tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_adding_a_feed_fetches_it_right_away(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Troop"), now=NOW)
    assert feed["label"] == "Troop"
    assert feed["url_redacted"] == f"{ics_server}/feed.ics"
    assert feed["last_fetched_at"] == NOW
    assert feed["last_error"] is None

    kept = calendars.upcoming_events(db)
    assert any(e["summary"] == "Troop Meeting" for e in kept)
    assert any(e["summary"] == "Troop: Spring Camp" for e in kept)


def test_a_labelled_feed_prefixes_its_event_names(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Cubs"), now=NOW)
    summaries = {e["summary"] for e in calendars.upcoming_events(db)}
    assert "Cubs: Spring Camp" in summaries
    assert "Spring Camp" not in summaries


def test_an_instance_moved_onto_another_keeps_both_rows(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/moved.ics"), now=NOW)
    found = sorted((e["starts"], e["summary"]) for e in calendars.upcoming_events(db))
    assert found == [("2026-03-30", "mv6"), ("2026-04-13", "Moved"), ("2026-04-13", "mv6")]


def _spans(db):
    return sorted((e["starts"], e["ends"]) for e in calendars.upcoming_events(db))


def test_an_rdate_on_a_rule_day_keeps_both_end_dates(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/same-day-rdate.ics"), now=NOW)
    assert _spans(db) == [("2026-04-04", "2026-04-04"), ("2026-04-04", "2026-04-05"), ("2026-04-11", "2026-04-12")]


def test_a_rule_that_repeats_within_a_day_keeps_both_end_dates(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/twice-a-day.ics"), now=NOW)
    assert _spans(db) == [("2026-04-04", "2026-04-04"), ("2026-04-04", "2026-04-05")]


def test_two_occurrences_with_the_same_dates_keep_one_row(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/same-dates.ics"), now=NOW)
    assert _spans(db) == [("2026-04-04", "2026-04-04")]


def test_an_unlabelled_feed_leaves_event_names_bare(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="  "), now=NOW)
    summaries = {e["summary"] for e in calendars.upcoming_events(db)}
    assert "Spring Camp" in summaries
    assert not any(s.startswith(":") for s in summaries)


def test_a_failed_fetch_records_the_error_and_keeps_the_old_events(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics"), now=NOW)
    before = calendars.upcoming_events(db)
    assert before != []

    refetched = calendars.refresh_feed(db, feed["id"], now=NOW + 1000)
    assert refetched["last_error"] is None  # the good URL still works on a second fetch

    # Now the feed's URL breaks (the server took it down, say): the fetch fails, and the events
    # from the last successful one are left alone.
    db.execute("UPDATE calendar_feeds SET url = ? WHERE id = ?", (f"{ics_server}/missing.ics", feed["id"]))
    failed = calendars.refresh_feed(db, feed["id"], now=NOW + 2000)
    assert failed["last_error"] is not None
    assert calendars.upcoming_events(db) == before


def test_a_redirect_to_https_is_followed(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/to-https"), now=NOW)
    assert feed["last_error"] is None
    assert calendars.upcoming_events(db) != []


def test_a_redirect_away_from_https_is_refused(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/to-http"), now=NOW)
    assert feed["last_error"] == "feed redirected away from https"
    assert calendars.upcoming_events(db) == []


def test_a_stored_http_feed_is_not_fetched(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics"), now=NOW)
    before = calendars.upcoming_events(db)
    http_url = ics_server.replace("https://", "http://") + "/feed.ics"
    db.execute("UPDATE calendar_feeds SET url = ? WHERE id = ?", (http_url, feed["id"]))
    failed = calendars.refresh_feed(db, feed["id"], now=NOW + 1000)
    assert failed["last_error"] == "feed URL is not https"
    assert calendars.upcoming_events(db) == before


def test_refresh_all_keeps_going_after_one_feed_fails(db, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Good"), now=NOW)
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/missing.ics", label="Bad"), now=NOW)

    feeds = calendars.refresh_all(db, now=NOW + 1000)
    by_label = {f["label"]: f for f in feeds}
    assert by_label["Good"]["last_error"] is None
    assert by_label["Bad"]["last_error"] is not None


def test_removing_a_feed_drops_its_events(db, ics_server):
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics"), now=NOW)
    assert calendars.upcoming_events(db) != []

    calendars.remove_feed(db, feed["id"])
    assert calendars.upcoming_events(db) == []


def test_removing_an_unknown_feed_is_not_found(db):
    with pytest.raises(NotFound):
        calendars.remove_feed(db, "no-such-feed")


# --- sync ------------------------------------------------------------------------------------


def test_events_appear_in_bootstrap_and_pull(db, db_path, ics_server):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Troop"), now=NOW)
    principal = Principal(user_id="alice", device_id="phone-a")

    booted = sync.bootstrap(db, principal, now=NOW)
    assert any(e["summary"] == "Troop Meeting" for e in booted["calendar_events"])

    pulled = sync.pull(db, principal, 0, now=NOW)
    assert any(e["summary"] == "Troop: Spring Camp" for e in pulled["calendar_events"])


# --- routes: Admin only -----------------------------------------------------------------------


def authenticate(request: Request, _conn) -> Principal | None:
    user = request.headers.get("X-Test-User")
    if user is None:
        return None
    return Principal(user_id=user, device_id="phone-a", role=request.headers.get("X-Test-Role", "user"))


@pytest.fixture
def client(db_path):
    return TestClient(create_app(db_path, authenticate))


ADMIN = {"X-Test-User": "alice", "X-Test-Role": "admin"}
USER = {"X-Test-User": "bob", "X-Test-Role": "user"}


def test_calendars_routes_need_sign_in(client):
    assert client.get("/calendars").status_code == 401
    assert client.post("/calendars", json={"url": "https://example.org/x.ics"}).status_code == 401
    assert client.delete("/calendars/x").status_code == 401
    assert client.post("/calendars/refresh").status_code == 401


def test_calendars_routes_are_admin_only(client):
    assert client.get("/calendars", headers=USER).status_code == 403
    assert client.post("/calendars", json={"url": "https://example.org/x.ics"}, headers=USER).status_code == 403
    assert client.delete("/calendars/x", headers=USER).status_code == 403
    assert client.post("/calendars/refresh", headers=USER).status_code == 403


def test_an_admin_adds_lists_and_removes_a_feed(client, ics_server, db_path):
    added = client.post("/calendars", json={"url": f"{ics_server}/feed.ics", "label": "Troop"}, headers=ADMIN)
    assert added.status_code == 200, added.text
    feed = added.json()["feed"]
    assert feed["url_redacted"] == f"{ics_server}/feed.ics"
    assert feed["last_error"] is None

    listed = client.get("/calendars", headers=ADMIN).json()["feeds"]
    assert [f["id"] for f in listed] == [feed["id"]]

    refreshed = client.post("/calendars/refresh", headers=ADMIN)
    assert refreshed.status_code == 200
    assert refreshed.json()["feeds"][0]["last_error"] is None

    removed = client.delete(f"/calendars/{feed['id']}", headers=ADMIN)
    assert removed.status_code == 200
    assert client.get("/calendars", headers=ADMIN).json()["feeds"] == []

    with open_db(db_path) as conn:
        assert calendars.upcoming_events(conn) == []


def test_a_label_is_not_repeated_on_a_name_that_already_starts_with_it():
    assert calendars._prefixed("Cubs", "cubs: Fall camp") == "cubs: Fall camp"
    assert calendars._prefixed("Cubs", "Cubs Fall camp") == "Cubs Fall camp"
    assert calendars._prefixed("Cub", "Cubs Fall camp") == "Cub: Cubs Fall camp"
    assert calendars._prefixed(None, "Fall camp") == "Fall camp"


def _raise_on_first_parse(monkeypatch):
    real_parse = calendars.parse_ics
    calls = []

    def parse(text, now):
        calls.append(1)
        if len(calls) == 1:
            raise TypeError("unexpected")
        return real_parse(text, now)

    monkeypatch.setattr(calendars, "parse_ics", parse)


def test_refresh_all_keeps_going_after_one_feed_raises(db, ics_server, monkeypatch):
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Good"), now=NOW)
    calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Odd"), now=NOW)
    db.execute("UPDATE calendar_feeds SET added_at = 1 WHERE label = 'Odd'")
    _raise_on_first_parse(monkeypatch)
    by_label = {f["label"]: f for f in calendars.refresh_all(db, now=NOW + 1000)}
    assert by_label["Odd"]["last_error"] is not None
    assert by_label["Good"]["last_error"] is None
    assert calendars.upcoming_events(db) != []


def test_adding_a_feed_that_raises_keeps_the_row_with_its_error(db, ics_server, monkeypatch):
    _raise_on_first_parse(monkeypatch)
    feed = calendars.add_feed(db, calendars.FeedInput(url=f"{ics_server}/feed.ics", label="Odd"), now=NOW)
    assert feed["last_error"] is not None
    assert [f["id"] for f in calendars.list_feeds(db)] == [feed["id"]]


def test_an_override_moves_one_instance_off_its_old_date():
    text = _ics(
        _event("mv", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event("mv", "RECURRENCE-ID:20260406T190000", "DTSTART:20260408T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30", "2026-04-13", "2026-04-08"]


def test_an_override_for_the_first_instance_replaces_it():
    text = _ics(
        _event("mv2", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("mv2", "RECURRENCE-ID:20260330T190000", "DTSTART:20260331T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-31", "2026-04-06"]


def test_a_utc_override_id_matches_a_zoned_start():
    text = _ics(
        _event("mv3", "DTSTART;TZID=America/Vancouver:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event(
            "mv3",
            "RECURRENCE-ID:20260407T020000Z",
            "DTSTART;TZID=America/Vancouver:20260409T190000",
        ),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-30", "2026-04-09", "2026-04-13"]


def test_a_date_override_id_matches_an_all_day_start():
    text = _ics(
        _event("mv4", "DTSTART;VALUE=DATE:20260401", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("mv4", "RECURRENCE-ID;VALUE=DATE:20260408", "DTSTART;VALUE=DATE:20260409"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-04-01", "2026-04-09"]


def test_a_cancelled_override_removes_the_instance():
    text = _ics(
        _event("mv5", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event("mv5", "RECURRENCE-ID:20260406T190000", "DTSTART:20260406T190000", "STATUS:CANCELLED"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30", "2026-04-13"]


def test_a_cancelled_single_event_is_dropped():
    text = _ics(_event("c1", "DTSTART:20260330T190000", "STATUS:cancelled"))
    assert calendars.parse_ics(text, NOW) == []


def test_a_cancelled_recurring_master_yields_nothing():
    text = _ics(_event("c2", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3", "STATUS:CANCELLED"))
    assert calendars.parse_ics(text, NOW) == []


def test_a_cancelled_event_beside_a_good_one_keeps_the_good_one():
    text = _ics(
        _event("c3", "DTSTART:20260330T190000", "STATUS:CANCELLED"),
        _event("good", "DTSTART;VALUE=DATE:20260326", "DTEND;VALUE=DATE:20260327"),
    )
    assert [e["uid"] for e in calendars.parse_ics(text, NOW)] == ["good"]


def test_a_cancelled_series_drops_its_moved_instances():
    text = _ics(
        _event("c4", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3", "STATUS:CANCELLED"),
        _event("c4", "RECURRENCE-ID:20260406T190000", "DTSTART:20260408T190000"),
        _event("c4", "RECURRENCE-ID:20260413T190000", "DTSTART:20260413T190000", "STATUS:CONFIRMED"),
    )
    assert calendars.parse_ics(text, NOW) == []


def test_a_broken_recurrence_id_is_skipped_without_failing_the_feed():
    text = _ics(
        _event("bad", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("bad", "RECURRENCE-ID:garbage", "DTSTART:20260408T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-30", "2026-04-06", "2026-04-08"]


def test_an_override_of_the_first_date_replaces_it_when_the_rule_is_unreadable():
    text = _ics(
        _event("bogus", "DTSTART:20260330T190000", "RRULE:FREQ=BOGUS"),
        _event("bogus", "RECURRENCE-ID:20260330T190000", "DTSTART:20260331T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-31"]


def test_an_override_of_a_single_event_replaces_it():
    text = _ics(
        _event("one", "DTSTART:20260330T190000"),
        _event("one", "RECURRENCE-ID:20260330T190000", "DTSTART:20260331T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-31"]


def test_a_utc_midnight_override_id_keeps_its_written_date_on_an_all_day_start():
    text = _ics(
        _event("ad", "DTSTART;VALUE=DATE:20260401", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("ad", "RECURRENCE-ID:20260408T000000Z", "DTSTART;VALUE=DATE:20260409"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-04-01", "2026-04-09"]


def test_an_override_without_a_start_leaves_the_instance_alone():
    text = _ics(
        _event("nostart", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("nostart", "RECURRENCE-ID:20260406T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30", "2026-04-06"]


def test_an_override_with_its_own_rule_keeps_only_its_start():
    text = _ics(
        _event("own", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event("own", "RECURRENCE-ID:20260406T190000", "DTSTART:20260407T190000", "RRULE:FREQ=DAILY;COUNT=5"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-30", "2026-04-07", "2026-04-13"]


def test_an_override_that_keeps_its_date_shows_once():
    text = _ics(
        _event("keep", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        "BEGIN:VEVENT\nUID:keep\nSUMMARY:Renamed\nRECURRENCE-ID:20260406T190000\nDTSTART:20260406T190000\nEND:VEVENT\n",
    )
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["summary"]) for e in found] == [("2026-03-30", "keep"), ("2026-04-06", "Renamed")]


def test_two_overrides_swapping_dates_both_show():
    text = _ics(
        _event("swap", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event("swap", "RECURRENCE-ID:20260406T190000", "DTSTART:20260413T190000"),
        _event("swap", "RECURRENCE-ID:20260413T190000", "DTSTART:20260406T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-30", "2026-04-06", "2026-04-13"]


def test_an_override_has_its_own_uid():
    found = calendars.parse_ics(MOVED_ONTO_ANOTHER, NOW)
    assert sorted((e["starts"], e["uid"], e["summary"]) for e in found) == [
        ("2026-03-30", "mv6", "mv6"),
        ("2026-04-13", "mv6", "mv6"),
        ("2026-04-13", "mv6/20260406T190000", "Moved"),
    ]


def test_a_period_recurrence_id_is_skipped_without_failing_the_feed():
    text = _ics(
        _event("per", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=2"),
        _event("per", "RECURRENCE-ID;VALUE=PERIOD:20260406T190000Z/PT1H", "DTSTART:20260408T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert sorted(e["starts"] for e in found) == ["2026-03-30", "2026-04-06", "2026-04-08"]


def test_an_override_with_two_recurrence_ids_shows_beside_the_series():
    text = _ics(
        _event("dup", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event("dup", "RECURRENCE-ID:20260406T190000", "RECURRENCE-ID:20260407T190000", "DTSTART:20260408T190000"),
    )
    found = calendars.parse_ics(text, NOW)
    assert "2026-03-30" in [e["starts"] for e in found]
    assert "2026-04-08" in [e["starts"] for e in found]


def test_a_feed_where_no_event_can_be_read_is_an_error():
    text = _ics(_event("bad", "DTSTART:not-a-date", "DTEND:20260325T203000Z"))
    with pytest.raises(ValueError, match="no event"):
        calendars.parse_ics(text, NOW)


def test_a_broken_override_leaves_the_instance_it_would_have_replaced():
    text = _ics(
        _event("series", "DTSTART:20260330T190000", "RRULE:FREQ=WEEKLY;COUNT=3"),
        _event(
            "series",
            "RECURRENCE-ID:20260406T190000",
            "DTSTART;VALUE=DATE:20260407",
            "DTEND:20260407T203000Z",
        ),
    )
    found = calendars.parse_ics(text, NOW)
    assert [e["starts"] for e in found] == ["2026-03-30", "2026-04-06", "2026-04-13"]


def test_an_event_with_two_start_lines_is_skipped_and_the_rest_of_the_feed_is_kept():
    text = _ics(
        _event("good", "DTSTART:20260325T190000"),
        _event("twice", "DTSTART:20260325T100000Z", "DTSTART:20260326T100000Z"),
    )
    assert [e["uid"] for e in calendars.parse_ics(text, NOW)] == ["good"]


def test_a_timed_event_with_a_duration_ends_after_it():
    text = _ics(_event("dur", "DTSTART:20260325T230000", "DURATION:PT2H"))
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["ends"]) for e in found] == [("2026-03-25", "2026-03-26")]


def test_an_all_day_event_with_a_duration_spans_its_days():
    text = _ics(_event("dur", "DTSTART;VALUE=DATE:20260325", "DURATION:P3D"))
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["ends"]) for e in found] == [("2026-03-25", "2026-03-27")]


def test_a_one_day_duration_is_a_one_day_event():
    text = _ics(_event("dur", "DTSTART;VALUE=DATE:20260325", "DURATION:P1D"))
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["ends"]) for e in found] == [("2026-03-25", "2026-03-25")]


def test_a_recurring_all_day_event_with_a_duration_is_kept_while_it_runs():
    text = _ics(_event("dur", "DTSTART;VALUE=DATE:20260310", "DURATION:P5D", "RRULE:FREQ=WEEKLY;COUNT=2"))
    found = calendars.parse_ics(text, NOW)
    assert [(e["starts"], e["ends"]) for e in found] == [("2026-03-10", "2026-03-14"), ("2026-03-17", "2026-03-21")]


def test_a_malformed_duration_skips_only_its_event():
    text = _ics(
        _event("bad", "DTSTART;VALUE=DATE:20260325", "DURATION:nonsense"),
        _event("good", "DTSTART;VALUE=DATE:20260326", "DTEND;VALUE=DATE:20260327"),
    )
    assert [e["uid"] for e in calendars.parse_ics(text, NOW)] == ["good"]


def test_a_negative_duration_drops_only_its_own_event():
    text = _ics(
        _event("good", "DTSTART:20260325T190000"),
        _event("back", "DTSTART;VALUE=DATE:20260325", "DURATION:-P2D"),
    )
    assert [e["uid"] for e in calendars.parse_ics(text, NOW)] == ["good"]
