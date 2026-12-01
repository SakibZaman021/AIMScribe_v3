#!/usr/bin/env bash
# ================================================================
# Dibya's releases, pulled - never pushed - into the audit compartment.
#
#     audit-deploy check          the timer, every 2 minutes: the guard first,
#                                 then the newest signed vX.Y.Z - verified,
#                                 pulled by digest, started, checked; rolled
#                                 back if a check fails or AIMScribe suffers
#     audit-deploy status         what runs, and the last attempt
#     audit-deploy pin v1.3.0     run that release and stop following new tags
#     audit-deploy unpin          follow new tags again
#     audit-deploy stop | start   take the compartment down (jobs wait) / up again
#     audit-deploy logs           the last lines of Dibya's two containers
#     audit-deploy backup         the nightly dump (audit-backup.timer)
#
# Trusts no word of Dibya's, only a signature: an image runs only when cosign
# shows it was signed by his release workflow (CERT_IDENTITY) running for a
# v* tag. Runs it only under the owner's compose file. Settings: release.conf.
#
# AIMScribe comes first, always (2 Dec 2026):
#   - a release is installed only while AIMScribe is healthy, with
#     MIN_MEM_MB of memory and MIN_FREE_GB on the disk Docker uses free;
#   - only inside RELEASE_WINDOW (20:30-07:00 Dhaka, when clinics are closed),
#     beta included: this machine runs the clinics' server whatever the agent
#     talks to (a release published at 14:00 waits; the running one carries on);
#   - after a switch AIMScribe must stay healthy, or the release is rolled back;
#   - every run, the guard: AIMScribe unhealthy, or memory below GUARD_MEM_MB,
#     GUARD_FAILS times in a row -> Dibya's containers and agent are switched
#     off (jobs wait on the server); back on after GUARD_OK good runs in a row;
#   - a refused release's images are deleted at once.
# ================================================================
set -euo pipefail
umask 077

CONF=${AUDIT_CONF:-/etc/audit/release.conf}
AGENT_ENV=${AUDIT_AGENT_ENV:-/etc/audit/agent.env}
COMPOSE=${AUDIT_COMPOSE:-/etc/audit/compose.yml}
SAMPLE=${AUDIT_SAMPLE:-/etc/audit/sample_inputs.json}
STATE=${AUDIT_STATE:-/srv/audit/deploy}
PUBLIC=$STATE/public                 # what the dashboard may read: status + logs
AGENT=/opt/aimscribe-agent/agent.py
AGENT_UNITS="aimscribe-audit-agent.service aimscribe-audit-read.service"
MAX_IMAGE_BYTES=$((3 * 1024 * 1024 * 1024))
CHECK_SECONDS=150
AIMS_HEALTH_URL=${AIMS_HEALTH_URL:-http://127.0.0.1:6001/health/ready}   # the real API
MIN_MEM_MB=${MIN_MEM_MB:-1500}       # to install a release
MIN_FREE_GB=${MIN_FREE_GB:-15}       # on the disk Docker keeps images on
GUARD_MEM_MB=${GUARD_MEM_MB:-500}    # below this, Dibya's section is switched off
GUARD_FAILS=${GUARD_FAILS:-2}        # bad runs in a row before switching off (4 min)
GUARD_OK=${GUARD_OK:-3}              # good runs in a row before switching back on (6 min)
RELEASE_WINDOW=${RELEASE_WINDOW:-}   # HHMM-HHMM Dhaka, or "any"; empty: 2030-0700

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
compose() { docker compose -p audit -f "$COMPOSE" --env-file "$1" "${@:2}"; }

# ---------------------------------------------------------------- AIMScribe first

server_url() { sed -n 's/^AIMS_SERVER=//p' "$AGENT_ENV" 2>/dev/null || true; }

window() {   # the release window in force: RELEASE_WINDOW, or while clinics are closed
    # Not by server: beta and the real server share this machine with the clinics,
    # so a release installs at night even when the agent talks to beta. "any" is
    # only for a compartment moved to a droplet of its own (release.conf).
    echo "${RELEASE_WINDOW:-2030-0700}"
}

in_window() {   # in_window [HHMM]: 0 when a release may be installed at that time
    local w t from to
    w=$(window)
    [ "$w" = any ] && return 0
    t=${1:-$(TZ=Asia/Dhaka date +%H%M)}
    from=$((10#${w%-*})); to=$((10#${w#*-})); t=$((10#$t))
    if [ "$from" -le "$to" ]; then
        [ "$t" -ge "$from" ] && [ "$t" -lt "$to" ]
    else
        [ "$t" -ge "$from" ] || [ "$t" -lt "$to" ]
    fi
}

aims_ok() { curl -fsS -m 10 -o /dev/null "$AIMS_HEALTH_URL"; }

mem_mb() { awk '/^MemAvailable:/ {print int($2 / 1024)}' "${MEMINFO:-/proc/meminfo}"; }

free_gb() {
    local dir
    dir=$(docker info -f '{{.DockerRootDir}}' 2>/dev/null || true)
    df -BG --output=avail "${dir:-/var/lib/docker}" 2>/dev/null | tail -n 1 | tr -dc 0-9
}

ready_to_install() {   # prints why not, and fails, when this is no moment to install
    local m g
    aims_ok || { echo "AIMScribe is not healthy right now; waiting"; return 1; }
    m=$(mem_mb)
    [ "${m:-0}" -ge "$MIN_MEM_MB" ] || { echo "only ${m:-0} MB of memory free; needs $MIN_MEM_MB"; return 1; }
    g=$(free_gb)
    [ "${g:-0}" -ge "$MIN_FREE_GB" ] || { echo "the main disk has ${g:-0} GB free; needs $MIN_FREE_GB"; return 1; }
}

stays_healthy() {   # after a switch: AIMScribe healthy at three checks over 30 seconds
    local n
    for n in 1 2 3; do
        aims_ok || return 1
        [ "$n" = 3 ] || sleep "${STAY_SLEEP:-10}"
    done
}

section_off() {   # Dibya's containers and agent off; the jobs wait on the server
    [ -f "$STATE/release.env" ] && compose "$STATE/release.env" stop model dashboard >/dev/null 2>&1 || true
    systemctl stop $AGENT_UNITS 2>/dev/null || true
}

section_on() {
    [ -f "$STATE/release.env" ] && compose "$STATE/release.env" up -d >/dev/null 2>&1 || true
    if grep -qE '^MACHINE_ID=.+' "$AGENT_ENV" 2>/dev/null; then   # enrolled: the agent may run
        systemctl start $AGENT_UNITS 2>/dev/null || true
    fi
}

guard() {   # 0: carry on. 1: AIMScribe needs the room, or is still recovering: nothing else this run
    local bad="" m n
    aims_ok || bad="AIMScribe is not healthy"
    m=$(mem_mb)
    [ "${m:-0}" -ge "$GUARD_MEM_MB" ] || bad="only ${m:-0} MB of memory free"
    if [ -n "$bad" ]; then
        rm -f "$STATE/guard-good"
        n=$(( $(cat "$STATE/guard-bad" 2>/dev/null || echo 0) + 1 ))
        echo "$n" > "$STATE/guard-bad"
        if [ "$n" -ge "$GUARD_FAILS" ] && [ ! -f "$STATE/guard-stopped" ]; then
            section_off
            echo "$bad" > "$STATE/guard-stopped"
            status guarded "" "switched off to protect AIMScribe: $bad"
            echo "audit-deploy: switched off to protect AIMScribe: $bad" >&2
        fi
        return 1
    fi
    rm -f "$STATE/guard-bad"
    if [ -f "$STATE/guard-stopped" ]; then
        n=$(( $(cat "$STATE/guard-good" 2>/dev/null || echo 0) + 1 ))
        echo "$n" > "$STATE/guard-good"
        if [ "$n" -ge "$GUARD_OK" ]; then
            section_on
            rm -f "$STATE/guard-stopped" "$STATE/guard-good"
            status running "" "AIMScribe is healthy again; switched back on"
        fi
        return 1
    fi
    return 0
}

# ---------------------------------------------------------------- releases

status() {   # status <result> <tag> <reason>
    local running pinned stopped
    running=$(sed -n 's/^RELEASE=//p' "$STATE/release.env" 2>/dev/null || true)
    pinned=$(cat "$STATE/pinned" 2>/dev/null || true)
    [ -f "$STATE/stopped" ] && stopped=true || stopped=false
    jq -n --arg running "$running" --arg pinned "$pinned" --argjson stopped "$stopped" \
          --arg result "$1" --arg tag "$2" --arg reason "$3" --arg at "$(now)" \
          --arg window "$(window)" \
       '{running: (if $running == "" then null else $running end),
         pinned: (if $pinned == "" then null else $pinned end), stopped: $stopped,
         release_window: $window,
         last_attempt: {tag: $tag, result: $result, reason: $reason, at: $at}}' \
       > "$PUBLIC/status.json.tmp"
    chmod 644 "$PUBLIC/status.json.tmp"
    mv -f "$PUBLIC/status.json.tmp" "$PUBLIC/status.json"
}

snapshot_logs() {
    if [ -f "$STATE/release.env" ]; then
        compose "$STATE/release.env" logs --no-color --timestamps --tail 300 model dashboard \
            > "$PUBLIC/logs.txt.tmp" 2>&1 || true
        chmod 644 "$PUBLIC/logs.txt.tmp"
        mv -f "$PUBLIC/logs.txt.tmp" "$PUBLIC/logs.txt"
    fi
}

login() {
    docker login ghcr.io -u "$GHCR_USER" --password-stdin < /etc/audit/ghcr-token >/dev/null
}

tags() {   # tags <owner/repo>: the vX.Y.Z tags on GHCR, oldest first
    local token
    token=$(curl -fsS -u "$GHCR_USER:$(cat /etc/audit/ghcr-token)" \
        "https://ghcr.io/token?service=ghcr.io&scope=repository:$1:pull" | jq -r .token)
    curl -fsS -H "Authorization: Bearer $token" "https://ghcr.io/v2/$1/tags/list?n=1000" \
        | jq -r '.tags[]?' | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V
}

newest() {   # the newest tag both images have that was not refused
    comm -12 <(tags "$MODEL_REPO" | sort) <(tags "$DASHBOARD_REPO" | sort) \
        | grep -vxF -f <(cat "$STATE/refused" 2>/dev/null; echo "__none__") \
        | sort -V | tail -n 1
}

digest_of() {   # digest_of <owner/repo> <tag>: pull it, answer repo@sha256:...
    docker pull -q "ghcr.io/$1:$2" >/dev/null
    docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "ghcr.io/$1:$2" \
        | grep -m1 "^ghcr.io/$1@sha256:"
}

verify() {   # verify <image@digest>: 0 signed by Dibya's release workflow for a v* tag,
             # 1 not signed so (refuse), 2 could not tell (network; try again later)
    local out
    if out=$(cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com \
                 --certificate-identity-regexp "^${CERT_IDENTITY}@refs/tags/v" "$1" 2>&1); then
        return 0
    fi
    if grep -qiE 'no (matching )?signatures|none of the expected identities|expected identit|no certificate' <<<"$out"; then
        return 1
    fi
    return 2
}

healthy() {   # healthy <tag>: the model answers in the agreed format, the dashboard is up
    local deadline=$((SECONDS + CHECK_SECONDS)) why=""
    while [ $SECONDS -lt $deadline ]; do
        if ! why=$(python3 "$AGENT" check-model --model-url http://127.0.0.1:8000 \
                       --inputs "$SAMPLE" --expect-version "$1" 2>&1); then
            :                                    # the model is not ready, or answers wrongly
        elif curl -fsS -m 5 http://127.0.0.1:8080/healthz >/dev/null; then
            return 0
        else
            why="the dashboard did not answer 200 on /healthz"
        fi
        sleep 5
    done
    [ -n "$why" ] || why="nothing answered"
    printf '%s' "$why" | tr '\n' ' ' | cut -c1-400
    return 1
}

deploy() {   # deploy <tag>
    local tag=$1 model dash size reason image rc
    login || { status waiting "$tag" "GHCR login failed; trying again in 2 minutes"; return; }
    # a network problem is never held against a release: it is tried again next time
    model=$(digest_of "$MODEL_REPO" "$tag") || { status waiting "$tag" "the model image could not be pulled; trying again"; return; }
    dash=$(digest_of "$DASHBOARD_REPO" "$tag") || { status waiting "$tag" "the dashboard image could not be pulled; trying again"; return; }
    for image in "$model" "$dash"; do
        rc=0; verify "$image" || rc=$?
        if [ "$rc" = 1 ]; then refuse "$tag" "$image is not signed by the release workflow"; return; fi
        if [ "$rc" = 2 ]; then status waiting "$tag" "the signature could not be checked; trying again"; return; fi
    done
    size=$(( $(docker image inspect --format '{{.Size}}' "$model") +
             $(docker image inspect --format '{{.Size}}' "$dash") ))
    [ "$size" -le "$MAX_IMAGE_BYTES" ] || { refuse "$tag" "the two images are $((size / 1048576)) MB together; at most 3072"; return; }
    printf 'RELEASE=%s\nMODEL_IMAGE=%s\nDASHBOARD_IMAGE=%s\n' "$tag" "$model" "$dash" \
        > "$STATE/candidate.env"
    reason=""
    if ! compose "$STATE/candidate.env" up -d --remove-orphans >/dev/null 2>&1; then
        reason="the containers did not start"
    elif ! reason=$(healthy "$tag"); then
        :
    elif ! stays_healthy; then
        reason="AIMScribe became unhealthy after the switch"
    fi
    if [ -z "$reason" ]; then
        [ -f "$STATE/release.env" ] && cp -f "$STATE/release.env" "$STATE/previous.env"
        mv -f "$STATE/candidate.env" "$STATE/release.env"
        status running "$tag" ""
        prune
        echo "audit-deploy: $tag is live"
    else
        if [ -f "$STATE/release.env" ]; then
            compose "$STATE/release.env" up -d --remove-orphans >/dev/null 2>&1 || true
        else
            compose "$STATE/candidate.env" stop >/dev/null 2>&1 || true
        fi
        refuse "$tag" "$reason"
    fi
}

refuse() {   # refuse <tag> <reason>: never tried again; the running release stays
    echo "$1" >> "$STATE/refused"
    status refused "$1" "$2"
    prune                                # its images are deleted at once
    echo "audit-deploy: $1 refused: $2" >&2
}

prune() {   # keep the running and the previous release's images; drop the rest
    local keep
    keep=$(cat "$STATE/release.env" "$STATE/previous.env" 2>/dev/null | sed -n 's/^[A-Z_]*IMAGE=//p')
    for repo in "$MODEL_REPO" "$DASHBOARD_REPO"; do
        docker image ls --digests --format '{{.Repository}}@{{.Digest}} {{.ID}}' "ghcr.io/$repo" \
            | while read -r ref id; do
                grep -qxF "$ref" <<<"$keep" || docker image rm -f "$id" >/dev/null 2>&1 || true
            done
    done
}

# ---------------------------------------------------------------- the commands

main() {
    # shellcheck source=/dev/null
    . "$CONF"                        # GHCR_USER MODEL_REPO DASHBOARD_REPO CERT_IDENTITY
    : "${GHCR_USER:?}" "${MODEL_REPO:?}" "${DASHBOARD_REPO:?}" "${CERT_IDENTITY:?}"
    mkdir -p "$STATE" "$PUBLIC"
    chmod 755 "$PUBLIC"
    exec 9>"$STATE/.lock"
    flock -n 9 || { echo "another audit-deploy is running"; exit 0; }
    local want have why
    case "${1:-check}" in
        check)
            if [ -f "$STATE/stopped" ]; then snapshot_logs; exit 0; fi
            guard || { snapshot_logs; exit 0; }
            want=$(cat "$STATE/pinned" 2>/dev/null || newest || true)
            have=$(sed -n 's/^RELEASE=//p' "$STATE/release.env" 2>/dev/null || true)
            if [ -n "$want" ] && [ "$want" != "$have" ] && ! grep -qxF "$want" "$STATE/refused" 2>/dev/null; then
                if ! in_window; then
                    status waiting "$want" "installs inside the release window ($(window), Dhaka time)"
                elif ! why=$(ready_to_install); then
                    status waiting "$want" "$why"
                else
                    deploy "$want"
                fi
            fi
            snapshot_logs ;;
        status)
            cat "$PUBLIC/status.json" 2>/dev/null || echo "nothing deployed yet" ;;
        pin)                         # the owner's own choice: any time, never while AIMScribe suffers
            [[ "${2:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "usage: audit-deploy pin vX.Y.Z"; exit 2; }
            echo "$2" > "$STATE/pinned"
            sed -i "/^$2\$/d" "$STATE/refused" 2>/dev/null || true
            if why=$(ready_to_install); then deploy "$2"; else echo "not now: $why"; exit 1; fi ;;
        unpin)
            rm -f "$STATE/pinned"; echo "following new tags again" ;;
        stop)
            touch "$STATE/stopped"
            section_off
            status stopped "" "stopped by the owner" ;;
        start)
            rm -f "$STATE/stopped" "$STATE/guard-stopped" "$STATE/guard-bad" "$STATE/guard-good"
            section_on
            status running "" "started by the owner" ;;
        logs)
            snapshot_logs; cat "$PUBLIC/logs.txt" 2>/dev/null || echo "nothing deployed yet" ;;
        backup)
            [ -f "$STATE/release.env" ] || exit 0
            mkdir -p /srv/audit/backups
            local out="/srv/audit/backups/audit-$(date +%F).sql.gz"
            compose "$STATE/release.env" exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' \
                | gzip > "$out.tmp"
            mv -f "$out.tmp" "$out"
            ls -1t /srv/audit/backups/audit-*.sql.gz | tail -n +15 | xargs -r rm -f
            echo "dumped" ;;
        *)
            sed -n '3,15p' "$0"; exit 2 ;;
    esac
}

# Run as a command; sourced (the tests), only the functions above are defined.
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
