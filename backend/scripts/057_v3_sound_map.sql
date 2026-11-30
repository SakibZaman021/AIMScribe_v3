-- ============================================================
-- 057: the sound map - where a recording lost its sound (1 Dec 2026)
--
-- The owner asked to see short no-sound stretches inside recordings that do
-- have sound: the doctor presses the Jabra's mute key, or Windows takes the
-- microphone away, and the recording goes on collecting zeros. 300 recordings
-- from five hospitals (26-30 Nov) showed 13 lost 10 s or more after the
-- sound began, 7 of them to the end.
--
-- One row per recording: its per-second track and what the track says.
-- The archive worker measures the audio (sound_measure.py in the worker); the
-- server classifies it (src/sound_map.py), so the rules live in one place.
--
-- Additions only: one new table. Nothing is changed or deleted. No message
-- is sent from this table: the dashboard and the shift summaries read it.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS sound_maps (
    session_id    VARCHAR(64) PRIMARY KEY
                  REFERENCES sessions(session_id) ON DELETE CASCADE,
    -- One byte a second, in the order the audio was recorded: 255 = no signal
    -- (at least 90% of its 20 ms frames below RMS 4, the recorder's own
    -- digital-silence line); otherwise the second's level as dBFS + 100,
    -- 0..100. NULL when the audio could not be read (see unavailable).
    track         BYTEA,
    seconds       INTEGER NOT NULL DEFAULT 0,
    -- What the track says (src/sound_map.py summarise):
    worst         VARCHAR(16) NOT NULL DEFAULT 'none'
                  CHECK (worst IN ('none', 'drop', 'short', 'cut', 'to_end',
                                   'no_sound', 'unavailable')),
    lost_seconds  INTEGER NOT NULL DEFAULT 0,   -- runs of 3 s or more after the sound began
    cuts          INTEGER NOT NULL DEFAULT 0,   -- runs of 10 s or more, sound before and after
    short_drops   INTEGER NOT NULL DEFAULT 0,   -- runs of 3-9 s
    drops         INTEGER NOT NULL DEFAULT 0,   -- runs of 1-2 s (speakerphone gating, normal)
    to_end_seconds INTEGER NOT NULL DEFAULT 0,  -- the last run, when it reaches the end
    first_lost_at INTEGER,                      -- where the first lost run starts, in seconds
    source        VARCHAR(16) NOT NULL DEFAULT 'pieces'
                  CHECK (source IN ('archive', 'pieces', 'none')),
    unavailable   VARCHAR(200),
    computed_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);

-- The Recordings panel's "Sound cut" state and the shift summaries.
CREATE INDEX IF NOT EXISTS idx_sound_maps_lost
    ON sound_maps (worst) WHERE worst IN ('cut', 'to_end', 'short');

COMMIT;
