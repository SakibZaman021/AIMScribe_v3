#!/bin/sh
# Is the lab pipeline (Rahat's transcript + NER) working, and where are the files?
# (the owner, 2 Dec 2026). It only reads the database.
#
#   pipeline-report.sh              a verdict, today's counts, the last 10 recordings done,
#                                   each with its exact folder in aimscribe-archive
#   pipeline-report.sh find TEXT    recordings whose file name has TEXT in it (a patient id,
#                                   visit id, doctor id or clinic): state and exact folder
#   pipeline-report.sh csv [DAY]    one line per recording of that day to
#                                   ~/pipeline-reports/DAY.csv (DAY = YYYY-MM-DD, "today",
#                                   or nothing for yesterday); "today" also writes today.csv
#
# The aims user's crontab:
#   10 6 * * *    .../pipeline-report.sh csv         yesterday's file, every morning
#   */10 * * * *  .../pipeline-report.sh csv today   today's list, kept fresh
set -eu

DB="${PIPELINE_REPORT_DB:-aims-postgres}"
OUT="${PIPELINE_REPORT_DIR:-$HOME/pipeline-reports}"
BUCKET="${PIPELINE_REPORT_BUCKET:-aimscribe-archive}"
HELD="held by the owner: backlog before the switch on 2 Dec 2026"
sql() { docker exec -i "$DB" psql -v ON_ERROR_STOP=1 -U aims_admin -d aims_recordings "$@"; }

# The folder of a job in the bucket, and its file name without .wav.enc
FOLDER="regexp_replace(j.copy_object_key, '/[^/]*\$', '/')"
STEM="regexp_replace(regexp_replace(j.copy_object_key, '^.*/', ''), '\\.wav\\.enc\$', '')"

if [ "${1:-}" = "csv" ]; then
    case "${2:-}" in
        "") day=$(TZ=Asia/Dhaka date -d yesterday +%F) ;;
        today) day=$(TZ=Asia/Dhaka date +%F) ;;
        *) day="$2" ;;
    esac
    case "$day" in [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;; *) echo "DAY is YYYY-MM-DD" >&2; exit 2 ;; esac
    mkdir -p "$OUT"
    sql -q -c "COPY (
        SELECT to_char(j.done_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS done,
               s.hospital_id AS clinic, s.doctor_id AS doctor, s.session_date AS recorded_on,
               CASE WHEN j.state = 'parked' THEN 'FAILED' ELSE j.state END AS state,
               '$BUCKET/' || $FOLDER AS folder,
               $STEM || '.wav.enc' AS audio_file,
               CASE WHEN t.copied_at IS NOT NULL THEN $STEM || '.transcript.json.enc' END AS transcript_file,
               CASE WHEN n.copied_at IS NOT NULL THEN $STEM || '.ner.json.enc' END AS ner_file,
               length(t.body->>'text') AS transcript_chars,
               jsonb_array_length(coalesce(n.body->'entities', '[]'::jsonb)) AS ner_entities,
               j.attempts,
               to_char(j.created_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS queued,
               coalesce(t.model_version, '') AS model_version,
               CASE WHEN j.last_error LIKE 'held by%' OR j.last_error = 'backlog released at night'
                    THEN '' ELSE coalesce(j.last_error, '') END AS problem
          FROM pipeline_jobs j
          JOIN sessions s ON s.session_id = j.session_id
          LEFT JOIN pipeline_results t ON t.job_id = j.job_id AND t.kind = 'transcript'
          LEFT JOIN pipeline_results n ON n.job_id = j.job_id AND n.kind = 'ner'
         WHERE j.kind = 'lab'
           AND ((j.done_at AT TIME ZONE 'Asia/Dhaka')::date = '$day'
                OR (j.state <> 'done' AND (j.updated_at AT TIME ZONE 'Asia/Dhaka')::date = '$day'
                    AND j.last_error IS DISTINCT FROM '$HELD'))
         ORDER BY j.done_at DESC NULLS LAST, s.hospital_id, s.doctor_id
    ) TO STDOUT WITH CSV HEADER" > "$OUT/$day.csv.part"
    mv "$OUT/$day.csv.part" "$OUT/$day.csv"
    if [ "${2:-}" = "today" ]; then cp "$OUT/$day.csv" "$OUT/today.csv"; fi
    echo "$(TZ=Asia/Dhaka date '+%F %H:%M') wrote $OUT/$day.csv ($(($(wc -l < "$OUT/$day.csv") - 1)) recordings)"
    exit 0
fi

if [ "${1:-}" = "find" ]; then
    what="${2:-}"
    case "$what" in
        ""|*[!A-Za-z0-9_.-]*) echo "find needs letters, digits, - _ or . (a patient, visit, doctor or clinic id)" >&2; exit 2 ;;
    esac
    sql -tA -F ' | ' -c "
    SELECT CASE WHEN j.state = 'done' THEN 'DONE ' || to_char(j.done_at AT TIME ZONE 'Asia/Dhaka', 'DD Mon HH24:MI')
                WHEN j.state = 'parked' THEN 'FAILED'
                WHEN j.last_error LIKE 'held by%' THEN 'old, waits for a night'
                WHEN j.state = 'leased' THEN 'being transcribed now'
                ELSE 'waiting' END,
           CASE WHEN t.copied_at IS NOT NULL AND n.copied_at IS NOT NULL
                THEN 'transcript + NER in the folder' ELSE 'no results yet' END
           || E'\n    folder: $BUCKET/' || $FOLDER || E'\n    audio:  ' || $STEM || '.wav.enc'
      FROM pipeline_jobs j
      LEFT JOIN pipeline_results t ON t.job_id = j.job_id AND t.kind = 'transcript'
      LEFT JOIN pipeline_results n ON n.job_id = j.job_id AND n.kind = 'ner'
     WHERE j.kind = 'lab' AND j.copy_object_key ILIKE '%$what%'
     ORDER BY j.done_at DESC NULLS LAST, j.created_at DESC LIMIT 20"
    exit 0
fi

sql -tA -F ' ' -c "
WITH m AS (SELECT name, last_seen_at, last_address FROM pipeline_machines
            WHERE role = 'lab' AND revoked_at IS NULL ORDER BY enrolled_at DESC LIMIT 1),
j AS (SELECT * FROM pipeline_jobs WHERE kind = 'lab'),
today AS (SELECT (now() AT TIME ZONE 'Asia/Dhaka')::date AS d),
r AS (SELECT * FROM pipeline_results WHERE kind IN ('transcript', 'ner'))
SELECT
  CASE
    WHEN NOT EXISTS (SELECT 1 FROM m) THEN 'PROBLEM: no lab machine is enrolled'
    WHEN (SELECT count(*) FROM j WHERE state = 'parked') > 0
      THEN 'PROBLEM: ' || (SELECT count(*) FROM j WHERE state = 'parked')
           || ' recording(s) failed for good (see csv: FAILED)'
    WHEN (SELECT count(*) FROM r WHERE copied_at IS NULL AND received_at < now() - interval '15 minutes') > 0
      THEN 'PROBLEM: results back but not filed in the archive for 15+ minutes'
    WHEN (SELECT count(*) FROM j WHERE state = 'ready' AND next_try_at <= now()) > 0
         AND coalesce((SELECT last_seen_at FROM m), '-infinity') < now() - interval '30 minutes'
      THEN 'PROBLEM: recordings are waiting and the lab machine has not called for 30+ minutes'
    ELSE 'OK'
  END,
  E'\nlab machine:     ' || coalesce((SELECT name || ', last call '
        || coalesce(to_char(last_seen_at AT TIME ZONE 'Asia/Dhaka', 'DD Mon HH24:MI'), 'never')
        || coalesce(' from ' || last_address, '') FROM m), 'none'),
  E'\ntoday:           ' || (SELECT count(*) FROM j, today WHERE (done_at AT TIME ZONE 'Asia/Dhaka')::date = today.d)
        || ' recordings transcribed, transcript + NER put in their archive folders',
  E'\nwaiting now:     ' || (SELECT count(*) FROM j WHERE state = 'ready' AND next_try_at <= now())
        || ' new, ' || (SELECT count(*) FROM j WHERE state = 'leased') || ' being transcribed',
  E'\nold, held:       ' || (SELECT count(*) FROM j WHERE state = 'ready'
                              AND last_error LIKE 'held by%') || ' (released 21:00-06:00)',
  E'\nall time:        ' || (SELECT count(*) FROM j WHERE state = 'done') || ' done, '
        || (SELECT count(*) FROM j WHERE state = 'parked') || ' failed, '
        || (SELECT count(*) FROM r WHERE copied_at IS NOT NULL) || ' of '
        || (SELECT count(*) FROM r) || ' result files in the archive'"
echo
echo "last 10 recordings transcribed (newest first):"
sql -tA -F ' | ' -c "
SELECT to_char(j.done_at AT TIME ZONE 'Asia/Dhaka', 'DD Mon HH24:MI'),
       s.hospital_id || ', doctor ' || s.doctor_id,
       coalesce(length(t.body->>'text'), 0) || ' characters of transcript',
       jsonb_array_length(coalesce(n.body->'entities', '[]'::jsonb)) || ' medical items (NER)',
       CASE WHEN t.copied_at IS NOT NULL AND n.copied_at IS NOT NULL THEN 'in the folder'
            ELSE 'NOT in the folder yet' END
       || E'\n      folder: $BUCKET/' || $FOLDER
       || E'\n      audio:  ' || $STEM || '.wav.enc'
  FROM pipeline_jobs j
  JOIN sessions s ON s.session_id = j.session_id
  LEFT JOIN pipeline_results t ON t.job_id = j.job_id AND t.kind = 'transcript'
  LEFT JOIN pipeline_results n ON n.job_id = j.job_id AND n.kind = 'ner'
 WHERE j.kind = 'lab' AND j.state = 'done'
 ORDER BY j.done_at DESC LIMIT 10" | sed 's/^/  /'
echo
echo "find one:   pipeline-report.sh find <patient, visit or doctor id>"
echo "today:      ~/pipeline-reports/today.csv (every recording done today, refreshed every 10 minutes)"
