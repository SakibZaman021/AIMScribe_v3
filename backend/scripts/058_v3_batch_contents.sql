-- ============================================================
-- 058: a batch says what it carries (2 Dec 2026, the Data & Lab page)
--
-- The owner asked that a researcher's bulk download hold, for each recording
-- of their hospitals, every file the archive keeps for it - the audio, CMED's
-- prescription, and the lab's transcript and NER - laid out in the archive's
-- own folders, and that they may ask for only recordings the lab has finished.
--
-- Additions only: two columns on portal_batches. A batch made before this
-- carried the audio alone, which is what the defaults say.
-- ============================================================

BEGIN;

ALTER TABLE portal_batches ADD COLUMN IF NOT EXISTS contents TEXT[] NOT NULL
    DEFAULT ARRAY['audio']::TEXT[];
ALTER TABLE portal_batches ADD COLUMN IF NOT EXISTS lab_only BOOLEAN NOT NULL DEFAULT false;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'portal_batches_contents_known') THEN
        ALTER TABLE portal_batches ADD CONSTRAINT portal_batches_contents_known
            CHECK (contents <@ ARRAY['audio', 'prescription', 'transcript', 'ner']::TEXT[]
                   AND cardinality(contents) >= 1);
    END IF;
END $$;

COMMIT;
