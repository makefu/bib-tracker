-- Automatic renewal and notification bookkeeping.
--
-- Auto-renew exists for the loans the user can no *longer* extend through the
-- normal route (renewals exhausted, or the OPAC refuses outright), so the
-- attempt record is the guard against re-asking the library for the same
-- extension every pass: UNIQUE (loan_key, due_date_before) means a retry
-- happens only once the due date has actually moved.
--
-- The scheduler is in-memory by repo rule, so notification dedup has to live
-- here. Failed sends are recorded but not deduped -- the partial unique index
-- covers outcome='sent' only, so the next pass retries what did not go out.

CREATE TABLE IF NOT EXISTS auto_renew_attempts (
    id              INTEGER PRIMARY KEY,
    loan_key        TEXT NOT NULL,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    due_date_before TEXT NOT NULL,          -- retry token
    attempted_at    TEXT NOT NULL DEFAULT (datetime('now')),
    success         INTEGER NOT NULL,
    error           TEXT,
    UNIQUE (loan_key, due_date_before)
);

CREATE TABLE IF NOT EXISTS notifications (
    id        INTEGER PRIMARY KEY,
    kind      TEXT NOT NULL CHECK (kind IN ('auto_renewed','due_soon','weekly','test')),
    loan_key  TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    sent_at   TEXT NOT NULL DEFAULT (datetime('now')),
    outcome   TEXT NOT NULL CHECK (outcome IN ('sent','failed')),
    detail    TEXT
);
CREATE UNIQUE INDEX idx_notifications_dedup
    ON notifications(kind, loan_key, dedup_key) WHERE outcome = 'sent';
