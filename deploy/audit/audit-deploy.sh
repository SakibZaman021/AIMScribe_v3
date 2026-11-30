#!/usr/bin/env bash
# ================================================================
# Dibya's releases, pulled - never pushed - into the audit compartment.
#
#     audit-deploy check          the timer, every 2 minutes: the newest signed
#                                 vX.Y.Z, verified, pulled by digest, started,
#                                 checked; rolled back if a check fails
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
# ================================================================
set -euo pipefail
umask 077
CONF=/etc/audit/release.conf
COMPOSE=/etc/audit/compose.yml
SAMPLE=/etc/audit/sample_inputs.json
STATE=/srv/audit/deploy
PUBLIC=$STATE/public                 # what the dashboard may read: status + logs
AGENT=/opt/aimscribe-agent/agent.py
MAX_IMAGE_BYTES=$((3 * 1024 * 1024 * 1024))
CHECK_SECONDS=150
# shellcheck source=/dev/null
. "$CONF"                            # GHCR_USER MODEL_REPO DASHBOARD_REPO CERT_IDENTITY
: "${GHCR_USER:?}" "${MODEL_REPO:?}" "${DASHBOARD_REPO:?}" "${CERT_IDENTITY:?}"
mkdir -p "$STATE" "$PUBLIC"
chmod 755 "$PUBLIC"
exec 9>"$STATE/.lock"
flock -n 9 || { echo "another audit-deploy is running"; exit 0; }

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
compose() { docker compose -p audit -f "$COMPOSE" --env-file "$1" "${@:2}"; }

status() {   # status <result> <tag> <reason>
    local running pinned stopped
    running=$(sed -n 's/^RELEASE=//p' "$STATE/release.env" 2>/dev/null || true)
    pinned=$(cat "$STATE/pinned" 2>/dev/null || true)
    [ -f "$STATE/stopped" ] && stopped=true || stopped=false
    jq -n --arg running "$running" --arg pinned "$pinned" --argjson stopped "$stopped" \
          --arg result "$1" --arg tag "$2" --arg reason "$3" --arg at "$(now)" \
       '{running: (if $running == "" then null else $running end),
         pinned: (if $pinned == "" then null else $pinned end), stopped: $stopped,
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
    if compose "$STATE/candidate.env" up -d --remove-orphans >/dev/null 2>&1 \
       && reason=$(healthy "$tag"); then
        [ -f "$STATE/release.env" ] && cp -f "$STATE/release.env" "$STATE/previous.env"
        mv -f "$STATE/candidate.env" "$STATE/release.env"
        status running "$tag" ""
        prune
        echo "audit-deploy: $tag is live"
    else
        refuse "$tag" "${reason:-the containers did not start}"
        if [ -f "$STATE/release.env" ]; then
            compose "$STATE/release.env" up -d --remove-orphans >/dev/null 2>&1 || true
        fi
    fi
}

refuse() {   # refuse <tag> <reason>: never tried again; the running release stays
    echo "$1" >> "$STATE/refused"
    status refused "$1" "$2"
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

case "${1:-check}" in
    check)
        if [ -f "$STATE/stopped" ]; then snapshot_logs; exit 0; fi
        want=$(cat "$STATE/pinned" 2>/dev/null || newest || true)
        have=$(sed -n 's/^RELEASE=//p' "$STATE/release.env" 2>/dev/null || true)
        if [ -n "$want" ] && [ "$want" != "$have" ] && ! grep -qxF "$want" "$STATE/refused" 2>/dev/null; then
            deploy "$want"
        fi
        snapshot_logs ;;
    status)
        cat "$PUBLIC/status.json" 2>/dev/null || echo "nothing deployed yet" ;;
    pin)
        [[ "${2:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "usage: audit-deploy pin vX.Y.Z"; exit 2; }
        echo "$2" > "$STATE/pinned"
        sed -i "/^$2\$/d" "$STATE/refused" 2>/dev/null || true
        deploy "$2" ;;
    unpin)
        rm -f "$STATE/pinned"; echo "following new tags again" ;;
    stop)
        touch "$STATE/stopped"
        [ -f "$STATE/release.env" ] && compose "$STATE/release.env" stop model dashboard
        status stopped "" "stopped by the owner" ;;
    start)
        rm -f "$STATE/stopped"
        [ -f "$STATE/release.env" ] && compose "$STATE/release.env" up -d
        status running "" "started by the owner" ;;
    logs)
        snapshot_logs; cat "$PUBLIC/logs.txt" 2>/dev/null || echo "nothing deployed yet" ;;
    backup)
        [ -f "$STATE/release.env" ] || exit 0
        mkdir -p /srv/audit/backups
        out="/srv/audit/backups/audit-$(date +%F).sql.gz"
        compose "$STATE/release.env" exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' \
            | gzip > "$out.tmp"
        mv -f "$out.tmp" "$out"
        ls -1t /srv/audit/backups/audit-*.sql.gz | tail -n +15 | xargs -r rm -f
        echo "dumped" ;;
    *)
        sed -n '3,14p' "$0"; exit 2 ;;
esac
