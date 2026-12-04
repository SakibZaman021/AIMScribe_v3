#!/usr/bin/env bash
# ================================================================
# Dibya's GitHub sync (installed in his account; runs as him, inside his share).
# Every 2 minutes (autosync.timer): fetch his repository and, when it changed,
# rebuild and restart it with his own Docker (docker compose up -d --build).
# It can touch only his home and his rootless Docker: his account has no
# rights anywhere else on this server.
#
# Settings: ~/autosync.conf
#     REPO=git@github.com:<owner>/<repo>.git
#     BRANCH=main                 # optional
#     DIR=$HOME/app               # optional: where the checkout lives
# The read-only GitHub key: ~/.ssh/github_deploy (add its .pub to the repo's
# Settings -> Deploy keys). Log: ~/autosync.log
# ================================================================
set -euo pipefail
CONF="$HOME/autosync.conf"
[ -f "$CONF" ] || exit 0
# shellcheck source=/dev/null
. "$CONF"
[ -n "${REPO:-}" ] || exit 0
BRANCH=${BRANCH:-main}
DIR=${DIR:-$HOME/app}
export DOCKER_HOST="unix:///run/user/$(id -u)/docker.sock"
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/github_deploy -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
log() { printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$HOME/autosync.log"; }

if [ ! -d "$DIR/.git" ]; then
    git clone --quiet --branch "$BRANCH" "$REPO" "$DIR" || { log "clone failed (is the deploy key added?)"; exit 1; }
    log "cloned $REPO ($BRANCH)"
else
    old=$(git -C "$DIR" rev-parse HEAD)
    git -C "$DIR" fetch --quiet origin "$BRANCH" || { log "fetch failed"; exit 1; }
    new=$(git -C "$DIR" rev-parse "origin/$BRANCH")
    [ "$old" = "$new" ] && exit 0
    git -C "$DIR" reset --quiet --hard "origin/$BRANCH"
    log "updated ${old:0:7} -> ${new:0:7}"
fi
for f in compose.yaml compose.yml docker-compose.yaml docker-compose.yml; do
    if [ -f "$DIR/$f" ]; then
        if (cd "$DIR" && docker compose -f "$f" up -d --build --remove-orphans) >> "$HOME/autosync.log" 2>&1; then
            log "running ($f)"
        else
            log "docker compose failed ($f): see above"
        fi
        exit 0
    fi
done
log "no compose file in the repository: pulled only"
