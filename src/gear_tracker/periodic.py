"""Work the server repeats while it runs, each job on its own thread and its own connection.

Started from app.py's lifespan, so a job runs for as long as the server does and stops when it shuts down.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from gear_tracker.db import connect

logger = logging.getLogger(__name__)


def start(
    db_path: str | Path, name: str, tick: Callable[[sqlite3.Connection], object], interval_s: float
) -> Callable[[], None]:
    """Run `tick` now and then every `interval_s`. A tick that raises is logged and the loop goes on.

    Returns a function that stops the thread and waits for it to exit.
    """
    stop = threading.Event()

    def loop() -> None:
        conn = connect(db_path)
        try:
            while True:
                try:
                    tick(conn)
                except Exception:
                    logger.exception("%s failed", name)
                if stop.wait(interval_s):
                    return
        finally:
            conn.close()

    thread = threading.Thread(target=loop, name=name, daemon=True)
    thread.start()

    def stop_and_join() -> None:
        stop.set()
        thread.join(timeout=5)

    return stop_and_join
