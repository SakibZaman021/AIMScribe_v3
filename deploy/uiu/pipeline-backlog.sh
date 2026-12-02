#!/bin/sh
# The lab's backlog, released at night only (the owner, 2 Dec 2026).
#
# When the lab pipeline was switched on (2 Dec 2026, 15:52 Dhaka), every
# recording already archived was queued for the lab and held at once
# (next_try_at 2099, last_error = HELD below). New recordings go to the lab
# as soon as they are archived; this script hands the old ones over:
#
#   * only from 21:00 to 06:00 Dhaka, while the clinics are closed;
#   * clinic by clinic, doctor by doctor, day by day (oldest first);
#   * a few at a time: at most READY waiting at once and PER_HOUR an hour,
#     well under the server's audio alarm (AIMS_PIPELINE_AUDIO_PER_HOUR, 300);
#   * at 06:00 any released job the lab has not taken yet is held again.
#
# Run every 10 minutes by the aims user's crontab:
#   */10 * * * * $HOME/AIMScribe_v3/deploy/uiu/pipeline-backlog.sh >> $HOME/pipeline-backlog.log 2>&1
# Show what is left:  pipeline-backlog.sh status
# Stop the release:   remove the crontab line (held jobs simply stay held).
set -eu

HELD="held by the owner: backlog before the switch on 2 Dec 2026"
RELEASED="backlog released at night"
READY="${PIPELINE_BACKLOG_READY:-20}"
PER_HOUR="${PIPELINE_BACKLOG_PER_HOUR:-150}"
FROM="${PIPELINE_BACKLOG_FROM:-21}"        # hour the release starts (Dhaka)
UNTIL="${PIPELINE_BACKLOG_UNTIL:-6}"       # hour it stops
DB="${PIPELINE_BACKLOG_DB:-aims-postgres}"

case "$READY$PER_HOUR$FROM$UNTIL" in *[!0-9]*) echo "numbers only" >&2; exit 2 ;; esac

sql() { docker exec -i "$DB" psql -v ON_ERROR_STOP=1 -U aims_admin -d aims_recordings -tAq "$@"; }
stamp() { TZ=Asia/Dhaka date '+%Y-%m-%d %H:%M'; }

hour=$(TZ=Asia/Dhaka date +%H | sed 's/^0//'); hour=${hour:-0}
night() {
    if [ "$FROM" -gt "$UNTIL" ]; then [ "$hour" -ge "$FROM" ] || [ "$hour" -lt "$UNTIL" ]
    else [ "$hour" -ge "$FROM" ] && [ "$hour" -lt "$UNTIL" ]; fi
}

if [ "${1:-}" = "status" ]; then
    sql -c "SELECT 'held: ' || count(*) FILTER (WHERE last_error = '$HELD' AND state = 'ready')
                || ' | released, waiting: ' || count(*) FILTER (WHERE last_error = '$RELEASED'
                                                                  AND state = 'ready')
                || ' | being worked: ' || count(*) FILTER (WHERE state = 'leased')
                || ' | done: ' || count(*) FILTER (WHERE state = 'done')
                || ' | parked: ' || count(*) FILTER (WHERE state = 'parked')
              FROM pipeline_jobs WHERE kind = 'lab'"
    exit 0
fi

if night; then
    released=$(sql -c "
        WITH room AS (
            SELECT GREATEST(0, LEAST(
                $READY - (SELECT count(*) FROM pipeline_jobs
                           WHERE kind = 'lab' AND state = 'ready' AND last_error = '$RELEASED'),
                $PER_HOUR - (SELECT count(*) FROM pipeline_jobs
                              WHERE kind = 'lab' AND last_error = '$RELEASED'
                                AND updated_at > now() - interval '1 hour'))) AS n),
        next AS (
            SELECT j.job_id FROM pipeline_jobs j JOIN sessions s ON s.session_id = j.session_id
             WHERE j.kind = 'lab' AND j.state = 'ready' AND j.last_error = '$HELD'
             ORDER BY s.hospital_id, s.doctor_id, s.session_date, s.start_time, j.part_no
             LIMIT (SELECT n FROM room))
        UPDATE pipeline_jobs j SET next_try_at = now(), updated_at = now(),
                                   last_error = '$RELEASED'
          FROM next WHERE j.job_id = next.job_id
        RETURNING 1" | grep -c . || true)
    [ "$released" -gt 0 ] && echo "$(stamp) released $released"
else
    again=$(sql -c "
        UPDATE pipeline_jobs SET next_try_at = '2099-01-01', last_error = '$HELD'
         WHERE kind = 'lab' AND state = 'ready' AND last_error = '$RELEASED'
        RETURNING 1" | grep -c . || true)
    [ "$again" -gt 0 ] && echo "$(stamp) held again until tonight: $again"
fi
exit 0
