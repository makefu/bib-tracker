-- Work-level borrowing time.
--
-- The reconciler splits one continuous possession into several loans rows
-- whenever a poll misses the item (_reopen_recently_closed chains), so the
-- duration of a single row understates "how long is this borrowed": live
-- evidence is a tiptoi copy kept since October reporting 11 days off its
-- open row instead of 57. The pages that answer that question must read the
-- union of the work's intervals instead. Islands-and-gaps does the union:
-- consecutive rows of one possession merge, real gaps stay separate
-- episodes. A span starting at prev_max + 1 day is still the same
-- possession -- return-then-reborrow-same-day is a poll artifact, not a gap.
--
-- Pure SQL over v_loan_durations (derived layer), so rebuild_history()
-- needs to know nothing about it and corrections via loan_overrides still
-- apply. Note: this file must not open a transaction; the migration runner
-- wraps it.

CREATE VIEW v_media_borrow_totals AS
WITH spans AS (
  SELECT media_id, eff_lend_date AS s,
         COALESCE(eff_return_date, date('now')) AS e
  FROM v_loan_durations
),
flagged AS (
  SELECT media_id, s, e,
         MAX(e) OVER (PARTITION BY media_id ORDER BY s, e
                      ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_max
  FROM spans
),
islanded AS (
  SELECT *, CASE WHEN prev_max IS NULL OR s > date(prev_max, '+1 day') THEN 1 ELSE 0 END AS opens
  FROM flagged
),
islands AS (
  SELECT media_id, s, e,
         SUM(opens) OVER (PARTITION BY media_id ORDER BY s, e) AS grp
  FROM islanded
),
merged AS (
  SELECT media_id, grp, MIN(s) AS s, MAX(e) AS e FROM islands GROUP BY media_id, grp
)
SELECT media_id,
       SUM(CAST(julianday(e) - julianday(s) AS INTEGER)) AS total_days,
       MIN(s) AS first_lend_date,
       MAX(e) AS last_end_date,
       COUNT(*) AS episodes,
       MAX(CASE WHEN EXISTS (SELECT 1 FROM v_loan_durations d
                             WHERE d.media_id = merged.media_id AND d.state = 'open')
                THEN 1 ELSE 0 END) AS has_open
FROM merged GROUP BY media_id;
