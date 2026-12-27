-- ============================================================
-- 063: the lab gets the best recordings first (26 Dec 2026)
--
-- The owner's order for the lab (Rahat): every waiting recording of speech
-- grade A first, then B, then C, then D; the oldest first inside a grade.
-- The grade is worked out from the recording's sound map (usability.speech)
-- when its lab job is made, and once for the jobs already waiting
-- (pipeline.py). Empty = not known, sent last; compare jobs leave it empty.
--
-- One new column; no row is changed or removed.
-- ============================================================

BEGIN;

ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS grade TEXT
    CHECK (grade IN ('A', 'B', 'C', 'D', 'E'));

COMMIT;
