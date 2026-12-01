-- NULL for a link made at the command line.
ALTER TABLE links ADD COLUMN issued_by TEXT REFERENCES accounts (user_id);
