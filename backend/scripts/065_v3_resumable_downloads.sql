-- ============================================================
-- 065: resumable bulk downloads (2 Jan 2027)
--
-- The owner: researchers downloaded at most 200 files a batch, in one ZIP
-- built as it was sent, so a dropped connection meant the whole batch again.
-- A resumable download is a list of files the page fetches one by one, in
-- byte ranges, straight into a folder on the researcher's PC: it pauses,
-- survives a lost network or a closed browser, and continues from the last
-- byte written. Each file is checked against its fingerprint before it
-- counts as downloaded.
--
--   portal_batches.mode   'zip' (as before) or 'resumable'
--   portal_batch_parts    one row per file of a resumable download (the
--                         audio, the prescription, the transcript, the NER of
--                         each recording): downloaded or not, tries, the last
--                         error
--
-- Additions only: a column with a default, a new table. Nothing is changed or
-- deleted.
-- ============================================================

BEGIN;

ALTER TABLE portal_batches ADD COLUMN IF NOT EXISTS mode VARCHAR(12) NOT NULL DEFAULT 'zip';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'portal_batches_mode_known') THEN
        ALTER TABLE portal_batches ADD CONSTRAINT portal_batches_mode_known
            CHECK (mode IN ('zip', 'resumable'));
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS portal_batch_parts (
    batch_id    BIGINT NOT NULL REFERENCES portal_batches (id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    kind        VARCHAR(16) NOT NULL
                CHECK (kind IN ('audio', 'prescription', 'transcript', 'ner')),
    outcome     VARCHAR(8) NOT NULL DEFAULT 'waiting'
                CHECK (outcome IN ('waiting', 'sent', 'failed')),
    attempts    INTEGER NOT NULL DEFAULT 0,
    bytes       BIGINT,
    last_error  TEXT,
    updated_at  TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_id, position, kind)
);

CREATE INDEX IF NOT EXISTS idx_portal_batches_resumable
    ON portal_batches (email, id) WHERE mode = 'resumable';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aims_monitor') THEN
        GRANT SELECT ON portal_batch_parts TO aims_monitor;
    END IF;
END $$;

COMMIT;
