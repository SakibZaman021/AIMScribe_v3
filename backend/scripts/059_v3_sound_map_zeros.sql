-- ============================================================
-- 059: "no signal" means digital zeros (11 Dec 2026)
--
-- The sound-fault diagnosis of 10 Dec 2026 found the sound map's "no signal"
-- line (RMS 4) too high: the Jabra's noise suppression turns a silent room
-- into hiss of +/-1 step, under the line, and Karail GP-Female had 784 of 967
-- recordings marked "Sound cut" for quiet alone. From method 2 a second is
-- "no signal" only when it is zeros (archive_worker/sound_measure.py).
--
-- method: how a row's track was measured - 1 the RMS 4 line (1-11 Dec),
-- 2 zeros only. The worker measures again, newest first, every method-1 map
-- that holds a "no signal" second; nothing else can change.
--
-- Additions only: one column. Nothing is changed or deleted.
-- ============================================================

BEGIN;

ALTER TABLE sound_maps ADD COLUMN IF NOT EXISTS method SMALLINT NOT NULL DEFAULT 1;

COMMIT;
