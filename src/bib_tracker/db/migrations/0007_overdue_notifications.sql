-- The overdue alert needs its own notification kind.
--
-- The daily reminder used to cover only unextendable loans within a window;
-- books that were still renewable -- or whose due date moved while the job
-- was off -- could pass their due date without any message at all. The
-- scheduler now runs a separate overdue job that announces every open loan
-- past its due date, once per day, until it is returned. That job records
-- under kind='overdue', which the 0005 CHECK constraint does not admit.
--
-- SQLite cannot ALTER a CHECK constraint, so the table is rebuilt: copy,
-- drop, rename. The partial unique index is part of the table definition
-- and is recreated by hand afterwards; failed rows are preserved so a
-- rejected send is still retried by the next pass.
--
-- Note: this file must not open a transaction; the migration runner wraps it.

PRAGMA legacy_alter_table = OFF;

CREATE TABLE notifications_new (
    id        INTEGER PRIMARY KEY,
    kind      TEXT NOT NULL CHECK (kind IN ('auto_renewed','due_soon','overdue','weekly','test')),
    loan_key  TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    sent_at   TEXT NOT NULL DEFAULT (datetime('now')),
    outcome   TEXT NOT NULL CHECK (outcome IN ('sent','failed')),
    detail    TEXT
);

INSERT INTO notifications_new (id, kind, loan_key, dedup_key, sent_at, outcome, detail)
    SELECT id, kind, loan_key, dedup_key, sent_at, outcome, detail FROM notifications;

DROP TABLE notifications;

ALTER TABLE notifications_new RENAME TO notifications;

CREATE UNIQUE INDEX idx_notifications_dedup
    ON notifications(kind, loan_key, dedup_key) WHERE outcome = 'sent';