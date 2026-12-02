#!/bin/sh
# Is the lab pipeline (Rahat's transcript + NER) working? (the owner, 2 Dec 2026)
#
#   pipeline-report.sh               a verdict, today's counts, the last recordings
#   pipeline-report.sh csv [DAY]     one line per recording of that day (Dhaka; default
#                                    yesterday) to ~/pipeline-reports/DAY.csv
#
# The aims user's crontab writes yesterday's file every morning:
#   10 6 * * * $HOME/AIMScribe_v3/deploy/uiu/pipeline-report.sh csv >> $HOME/pipeline-reports/cron.log 2>&1
# It only reads the database.
set -eu

DB="${PIPELINE_REPORT_DB:-aims-postgres}"
OUT="${PIPELINE_REPORT_DIR:-$HOME/pipeline-reports}"
sql() { docker exec -i "$DB" psql -v ON_ERROR_STOP=1 -U aims_admin -d aims_recordings "$@"; }

if [ "${1:-}" = "csv" ]; then
    day="${2:-$(TZ=Asia/Dhaka date -d yesterday +%F)}"
    case "$day" in [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;; *) echo "DAY is YYYY-MM-DD" >&2; exit 2 ;; esac
    mkdir -p "$OUT"
    sql -q -c "\\copy (
        SELECT s.hospital_id AS clinic, s.doctor_id AS doctor, s.session_date AS recorded_on,
               regexp_replace(j.copy_object_key, '^.*/', '') AS audio_file,
               to_char(j.created_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS queued,
               CASE WHEN j.last_error LIKE 'held by%' THEN 'held (old)'
                    WHEN j.state = 'parked' THEN 'FAILED'
                    ELSE j.state END AS state,
               j.attempts,
               to_char(j.done_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS done,
               to_char(t.copied_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS transcript_filed,
               to_char(n.copied_at AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI') AS ner_filed,
               length(t.body->>'text') AS transcript_chars,
               jsonb_array_length(coalesce(n.body->'entities', '[]'::jsonb)) AS ner_entities,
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
                    AND j.last_error IS DISTINCT FROM 'held by the owner: backlog before the switch on 2 Dec 2026'))
         ORDER BY s.hospital_id, s.doctor_id, s.session_date, s.start_time
    ) TO STDOUT WITH CSV HEADER" > "$OUT/$day.csv"
    echo "$(TZ=Asia/Dhaka date '+%F %H:%M') wrote $OUT/$day.csv ($(($(wc -l < "$OUT/$day.csv") - 1)) recordings)"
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
        || ' done, '
        || (SELECT count(*) FROM r, today WHERE (copied_at AT TIME ZONE 'Asia/Dhaka')::date = today.d)
        || ' result files put in the archive',
  E'\nwaiting now:     ' || (SELECT count(*) FROM j WHERE state = 'ready' AND next_try_at <= now())
        || ' ready, ' || (SELECT count(*) FROM j WHERE state = 'leased') || ' being worked',
  E'\nold, held:       ' || (SELECT count(*) FROM j WHERE state = 'ready'
                              AND last_error LIKE 'held by%') || ' (released 21:00-06:00)',
  E'\nall time:        ' || (SELECT count(*) FROM j WHERE state = 'done') || ' done, '
        || (SELECT count(*) FROM j WHERE state = 'parked') || ' failed, '
        || (SELECT count(*) FROM r WHERE copied_at IS NOT NULL) || ' of '
        || (SELECT count(*) FROM r) || ' result files in the archive'"
echo
echo "last 10 recordings done:"
sql -tA -F ' | ' -c "
SELECT to_char(j.done_at AT TIME ZONE 'Asia/Dhaka', 'DD Mon HH24:MI'),
       regexp_replace(j.copy_object_key, '^.*/', ''),
       'transcript ' || coalesce(length(t.body->>'text'), 0) || ' chars',
       'NER ' || jsonb_array_length(coalesce(n.body->'entities', '[]'::jsonb)) || ' entities',
       CASE WHEN t.copied_at IS NOT NULL AND n.copied_at IS NOT NULL THEN 'filed' ELSE 'NOT filed yet' END
  FROM pipeline_jobs j
  LEFT JOIN pipeline_results t ON t.job_id = j.job_id AND t.kind = 'transcript'
  LEFT JOIN pipeline_results n ON n.job_id = j.job_id AND n.kind = 'ner'
 WHERE j.kind = 'lab' AND j.state = 'done'
 ORDER BY j.done_at DESC LIMIT 10" | sed 's/^/  /'
