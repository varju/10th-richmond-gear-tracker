-- The host's report of its last off-site copy (gear-admin backup-sent), and when Admins hear it has stopped.
-- Server-only, like the mail account (0006): the host writes it, and no device needs it.
-- One row, id 1, made here. Updated in place; this is not history.
CREATE TABLE offsite (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    sent_at     INTEGER,
    destination TEXT NOT NULL DEFAULT '',
    stale_hours INTEGER NOT NULL DEFAULT 36 CHECK (stale_hours BETWEEN 1 AND 720),
    warned_at   INTEGER
);
INSERT INTO offsite (id) VALUES (1);

-- Admins an Admin chose to mail when copies stop. No row, no mail.
CREATE TABLE offsite_recipients (
    user_id TEXT PRIMARY KEY REFERENCES accounts (user_id)
);
