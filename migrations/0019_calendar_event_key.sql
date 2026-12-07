-- Two occurrences of one series can start on the same day and end on different days; key on the end too.
-- SQLite cannot change a primary key, so the table is rebuilt.
ALTER TABLE calendar_events RENAME TO calendar_events_old;

-- Events from a feed's last successful fetch (7 days back to 180 ahead), replaced whole on each fetch.
-- starts and ends are local calendar dates, "YYYY-MM-DD" (NFR-DATA-12).
CREATE TABLE calendar_events (
    feed_id TEXT NOT NULL REFERENCES calendar_feeds (id) ON DELETE CASCADE,
    uid     TEXT NOT NULL,
    summary TEXT NOT NULL,
    starts  TEXT NOT NULL,
    ends    TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (feed_id, uid, starts, ends)
);

INSERT INTO calendar_events (feed_id, uid, summary, starts, ends, all_day)
SELECT feed_id, uid, summary, starts, ends, all_day FROM calendar_events_old;

DROP TABLE calendar_events_old;
