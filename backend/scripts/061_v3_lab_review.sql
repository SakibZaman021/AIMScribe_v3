-- ============================================================
-- 061: a lab job can wait for the lab's own review (14 Dec 2026)
--
-- The lab (Rahat) now approves each result by hand before sending it. While a
-- result waits for that approval, the lab handed the job back as failed; four
-- of those and the job was parked, so the approved result had no way back.
-- A new state, 'review': the job stays reserved for the machine that processed
-- it, is never offered again or counted as a failure, and its results are
-- accepted whenever they are approved (pipeline.py, POST /jobs/{id}/review).
--
-- Only the allowed states change; no row is changed or removed.
-- ============================================================

BEGIN;

ALTER TABLE pipeline_jobs DROP CONSTRAINT IF EXISTS pipeline_jobs_state_check;
ALTER TABLE pipeline_jobs ADD CONSTRAINT pipeline_jobs_state_check
    CHECK (state IN ('ready', 'leased', 'done', 'parked', 'review'));

COMMIT;
