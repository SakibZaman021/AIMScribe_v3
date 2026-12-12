-- ============================================================
-- 060: listening progress and a content rating (12 Dec 2026)
--
-- The owner asked for two things on the Recordings panel:
--  * a recording a person has heard to the end is marked on its patient ID,
--    so the team can see what is still to be listened to;
--  * a researcher or an admin rates what a recording holds: Good, Mediocre
--    or Bad content.
--
-- recording_listens   one row per person, recording and patient file: which
--                     seconds of it that person has played (one bit a
--                     second), and when they had heard 95% of it.
-- recording_ratings   the rating a recording has now, and who gave it.
-- recording_rating_log every rating ever given, changed or cleared.
--
-- Additions only: three new tables. Nothing is changed or deleted, and no
-- message is sent from them: only the dashboard reads them.
-- ============================================================

BEGIN;

CREATE TABLE IF NOT EXISTS recording_listens (
    session_id     VARCHAR(64) NOT NULL
                   REFERENCES sessions(session_id) ON DELETE CASCADE,
    -- The patient file played: its part_no when the recording was cut into
    -- several, otherwise 0 (the whole recording).
    part_no        SMALLINT NOT NULL DEFAULT 0,
    email          TEXT NOT NULL,
    -- How long the audio is, in seconds, and which of them were played:
    -- bit i of the bytes (most significant first) = second i was heard.
    seconds        INTEGER NOT NULL CHECK (seconds BETWEEN 1 AND 14400),
    heard          BYTEA NOT NULL,
    heard_seconds  INTEGER NOT NULL DEFAULT 0,
    first_at       TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at     TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    -- Set once, when 95% of the seconds have been played; never cleared.
    fully_heard_at TIMESTAMP WITH TIME ZONE,
    PRIMARY KEY (session_id, part_no, email)
);

-- "Not heard yet" / "Heard" for one person.
CREATE INDEX IF NOT EXISTS idx_recording_listens_person
    ON recording_listens (email, session_id) WHERE fully_heard_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS recording_ratings (
    session_id VARCHAR(64) PRIMARY KEY
               REFERENCES sessions(session_id) ON DELETE CASCADE,
    rating     VARCHAR(10) NOT NULL CHECK (rating IN ('good', 'mediocre', 'bad')),
    email      TEXT NOT NULL,
    rated_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_recording_ratings_rating ON recording_ratings (rating);

CREATE TABLE IF NOT EXISTS recording_rating_log (
    id         BIGSERIAL PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL
               REFERENCES sessions(session_id) ON DELETE CASCADE,
    -- NULL: the rating was cleared.
    rating     VARCHAR(10) CHECK (rating IN ('good', 'mediocre', 'bad')),
    email      TEXT NOT NULL,
    rated_at   TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_recording_rating_log_session
    ON recording_rating_log (session_id, rated_at);

COMMIT;
