"""The shared loop behind the calendar refresh and the off-site check."""

from __future__ import annotations

import threading

from gear_tracker import periodic


def test_a_tick_runs_at_once_and_stops(db_path):
    ran = threading.Event()
    stop = periodic.start(db_path, "test-tick", lambda _conn: ran.set(), 3600)
    try:
        assert ran.wait(2)
    finally:
        stop()
    assert not [t for t in threading.enumerate() if t.name == "test-tick"]


def test_a_failing_tick_does_not_end_the_loop(db_path):
    calls: list[int] = []
    second = threading.Event()

    def tick(_conn) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first one fails")
        second.set()

    stop = periodic.start(db_path, "test-failing", tick, 0.01)
    try:
        assert second.wait(2)
    finally:
        stop()
