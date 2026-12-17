-- ============================================================
-- 062: recordings the lab is not sent (17 Dec 2026)
--
-- The owner's rule: the lab (Rahat) gets a recording only when it has sound
-- (speech grade A, B, C or D; E is no sound) and lasts more than 2 minutes.
-- The others get a lab job in a new state, 'skipped', with the reason in
-- last_error, so they are counted and never offered (pipeline.py, sweep).
--
-- Only the allowed states change; no row is changed or removed.
-- ============================================================

BEGIN;

ALTER TABLE pipeline_jobs DROP CONSTRAINT IF EXISTS pipeline_jobs_state_check;
ALTER TABLE pipeline_jobs ADD CONSTRAINT pipeline_jobs_state_check
    CHECK (state IN ('ready', 'leased', 'done', 'parked', 'review', 'skipped'));

COMMIT;
