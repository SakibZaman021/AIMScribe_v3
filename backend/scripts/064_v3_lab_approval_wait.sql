-- ============================================================
-- 064: waiting for the lab's approval is not a failure (30 Dec 2026)
--
-- The lab (Rahat) approves each result by hand. Its program does not use the
-- review route of 061: it hands the job back as failed (PreviouslyHeld or
-- ReviewFindings), and sends the approved result only when the job is offered
-- again. Four such answers parked the job, and the result could never come.
--
-- waiting_since: when the lab first said so. Such a job is offered again from
-- time to time, before new work, without counting it (pipeline.py, /fail).
-- The jobs parked or counted for that reason alone start again here. Running
-- this twice changes nothing: they have a waiting_since the second time.
-- ============================================================

BEGIN;

ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS waiting_since TIMESTAMP WITH TIME ZONE;

UPDATE pipeline_jobs
   SET state = 'ready', attempts = 0, waiting_since = now(), next_try_at = now(),
       machine_id = NULL, lease_until = NULL, updated_at = now()
 WHERE kind = 'lab' AND state IN ('parked', 'ready') AND waiting_since IS NULL
   AND last_error IN ('PreviouslyHeld', 'ReviewFindings');

COMMIT;
