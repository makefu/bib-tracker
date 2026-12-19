-- Notification kinds for the failure and observation announcements.
--
-- Three new facts must reach the operator through the same dedup ledger:
--
-- * 'renewal_failed' -- the library refused an extension (auto or manual).
--   A refusal used to live only in auto_renew_attempts; the loan then ran
--   to its due date in silence.
-- * 'poll_failed' -- an account's poll failed. The run is recorded in
--   poll_runs, but nobody reads that table at 3am; the scheduler log is
--   not a notification channel.
-- * 'renewed' -- the reconciler observed a due-date move it did not cause
--   (the library extended automatically, or the user renewed in the OPAC
--   app). The fact is in the renewals table; the announcement is not.
--
-- SQLite has no ALTER CONSTRAINT, so notifications is rebuilt the documented
-- way -- create, copy, drop, rename -- as in 0004 and 0007. The partial
-- unique index is part of the table definition and is recreated by hand;
-- failed rows are preserved so a rejected send is still retried.
--
-- Note: this file must not open a transaction; the migration runner wraps it.

CREATE TABLE notifications_new (
    id        INTEGER PRIMARY KEY,
    kind      TEXT NOT NULL CHECK (kind IN (
                  'auto_renewed', 'renewal_failed', 'renewed',
                  'due_soon', 'overdue', 'poll_failed', 'weekly', 'test')),
    loan_key  TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    sent_at   TEXT NOT NULL DEFAULT (datetime('now')),
    outcome   TEXT NOT NULL CHECK (outcome IN ('sent', 'failed')),
    detail    TEXT
);

INSERT INTO notifications_new (id, kind, loan_key, dedup_key, sent_at, outcome, detail)
    SELECT id, kind, loan_key, dedup_key, sent_at, outcome, detail FROM notifications;

DROP TABLE notifications;

ALTER TABLE notifications_new RENAME TO notifications;

CREATE UNIQUE INDEX idx_notifications_dedup
    ON notifications(kind, loan_key, dedup_key) WHERE outcome = 'sent';