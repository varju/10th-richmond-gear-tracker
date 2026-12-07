-- The folder the last copy went to, as a web link, when the host gives one (gear-admin backup-sent --link).
ALTER TABLE offsite ADD COLUMN destination_url TEXT;
