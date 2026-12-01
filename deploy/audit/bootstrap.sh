#!/usr/bin/env bash
# ================================================================
# Sets up the audit compartment (Dibya's prescription-audit service) on
# droplet 1. Run it yourself, as root, after 20:30:
#
#     cd ~/AIMScribe_v3/deploy/audit && sudo ./bootstrap.sh
#
# It asks for: the keys' passphrase (twice, then once more for the systemd
# credential) and Dibya's GitHub details and read-only GHCR token. Secrets are
# typed without being shown and never printed. Who may open the dashboard is
# set in the beta dashboard's People page (role: Auditor), not here. AIMScribe
# itself is not touched or restarted. Safe to run again: done steps are skipped, and the
# last step (the machine ID) can be finished later.
#
# What it makes:
#   audit.slice                 1.5 vCPU, 2 GB, lower CPU and disk priority
#   /srv/audit                  15 GB file system of its own (an image file)
#   aimscribe-audit (user)      runs the agent and its read service
#   /etc/aimscribe-audit        the agent's keys (encrypted)
#   /etc/audit                  compose file, settings, secrets (root only)
#   systemd                     agent, read service, the audit door's relay,
#                               firewall, deploy timer (2 min), nightly dump
# ================================================================
set -euo pipefail
umask 077
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
COSIGN_VERSION=v2.4.1
BETA_SERVER=https://aimscribe.iriic.uiu.ac.bd:9443
IMG=/var/lib/audit.img

say()  { printf '\n== %s\n' "$*"; }
stop() { printf '\nSTOPPED: %s\n' "$*" >&2; exit 1; }
ask() {   # ask <prompt> <variable> [secret|optional] [default]
    local value="" kind="${3:-}" default="${4:-}"
    while :; do
        if [ "$kind" = secret ]; then read -r -s -p "$1: " value; echo
        elif [ -n "$default" ]; then read -r -p "$1 [$default]: " value; value="${value:-$default}"
        else read -r -p "$1: " value; fi
        value="$(printf '%s' "$value" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
        [ -n "$value" ] || [ "$kind" = optional ] && break
    done
    printf -v "$2" '%s' "$value"
}
keep() {   # keep <file>: true when it exists and the owner keeps it
    [ -s "$1" ] || return 1
    local a; read -r -p "$1 exists. Keep it? [Y/n]: " a
    [ "${a:-y}" != n ] && [ "${a:-y}" != N ]
}

# ---------------------------------------------------------------- 0. checks
say "0. Checks (nothing is changed yet)"
[ "$(id -u)" = 0 ] || stop "run it as root (sudo ./bootstrap.sh)"
command -v docker >/dev/null && docker compose version >/dev/null || stop "Docker with compose is needed"
command -v systemd-creds >/dev/null || stop "systemd 250 or newer is needed (systemd-creds)"
docker inspect aims-gateway >/dev/null 2>&1 || stop "the AIMScribe gateway (aims-gateway) is not running"
DOCKER_HOST_IP=$(ip -4 -o addr show docker0 | awk '{print $4}' | cut -d/ -f1)
[ -n "$DOCKER_HOST_IP" ] || stop "no docker0 address (the gateway reaches the relay there)"
EDGE_NET=$(docker network inspect aims-edge -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)
[ -n "$EDGE_NET" ] || stop "no aims-edge network (the gateway's)"
[ -f "$REPO/pipeline_agent/agent.py" ] || stop "run it from the AIMScribe checkout (deploy/audit)"
avail=$(free -m | awk '/^Mem:/ {print $7}')
disk=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
echo "available memory: ${avail} MB; free disk: ${disk} GB"
if [ ! -f "$IMG" ]; then
    if [ "$avail" -lt 3000 ] || [ "$disk" -lt 40 ]; then
        [ "${AUDIT_FORCE:-}" = 1 ] || stop "needs 3000 MB available and 40 GB free. Resize the droplet or use a droplet of its own (AUDIT_FORCE=1 overrides)."
    fi
    if ip route | grep -qE '^172\.31\.(10|20)\.'; then
        stop "172.31.10.0/24 or 172.31.20.0/24 is already in use on this machine"
    fi
fi

# ---------------------------------------------------------------- 1. software
say "1. Software: Python libraries, jq, cosign $COSIGN_VERSION"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -q python3-cryptography python3-requests jq curl >/dev/null
if ! cosign version 2>/dev/null | grep -q "${COSIGN_VERSION#v}"; then
    tmp=$(mktemp -d)
    base="https://github.com/sigstore/cosign/releases/download/$COSIGN_VERSION"
    curl -fsSL -o "$tmp/cosign-linux-amd64" "$base/cosign-linux-amd64"
    curl -fsSL -o "$tmp/cosign_checksums.txt" "$base/cosign_checksums.txt"
    (cd "$tmp" && grep ' cosign-linux-amd64$' cosign_checksums.txt | sha256sum -c --quiet) \
        || stop "cosign's checksum does not match"
    install -m 0755 "$tmp/cosign-linux-amd64" /usr/local/bin/cosign
    rm -rf "$tmp"
fi

# ---------------------------------------------------------------- 2. the compartment
say "2. The compartment: slice, user, 15 GB disk"
install -m 0644 "$HERE/systemd/audit.slice" /etc/systemd/system/audit.slice
id aimscribe-audit >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin aimscribe-audit
if [ ! -f "$IMG" ]; then
    fallocate -l 15G "$IMG"
    chmod 600 "$IMG"
    mkfs.ext4 -q -F -L audit "$IMG"
fi
mkdir -p /srv/audit
grep -q "^$IMG " /etc/fstab || echo "$IMG /srv/audit ext4 loop,nodev,nosuid,noexec 0 2" >> /etc/fstab
mountpoint -q /srv/audit || mount /srv/audit
mkdir -p /srv/audit/pgdata /srv/audit/backups /srv/audit/deploy/public /srv/audit/agent
chown 70:70 /srv/audit/pgdata && chmod 700 /srv/audit/pgdata
chown aimscribe-audit: /srv/audit/agent && chmod 700 /srv/audit/agent
chmod 755 /srv/audit /srv/audit/deploy /srv/audit/deploy/public

# ---------------------------------------------------------------- 3. the agent
say "3. The agent and its keys"
install -d -m 0755 /opt/aimscribe-agent
install -m 0644 "$REPO/pipeline_agent/agent.py" "$REPO/pipeline_agent/pipeline_seal.py" /opt/aimscribe-agent/
install -d -m 0700 -o aimscribe-audit -g aimscribe-audit /etc/aimscribe-audit
install -d -m 0700 /etc/audit /etc/credstore.encrypted
if [ ! -f /etc/aimscribe-audit/sign.key ]; then
    echo "Choose a passphrase for the agent's keys (typed twice, not shown)."
    ( cd /tmp && sudo -u aimscribe-audit python3 /opt/aimscribe-agent/agent.py keygen \
        --keys /etc/aimscribe-audit ) | tee /etc/audit/agent-public.txt
    chmod 644 /etc/audit/agent-public.txt
fi
if [ ! -f /etc/credstore.encrypted/audit-agent-passphrase ]; then
    ask "The same passphrase once more, for the service (not shown)" PASS secret
    printf '%s' "$PASS" | systemd-creds encrypt --name=agent-passphrase - \
        /etc/credstore.encrypted/audit-agent-passphrase
    unset PASS
fi

# ---------------------------------------------------------------- 4. settings and secrets
say "4. Dibya's release"
if ! keep /etc/audit/release.conf; then
    ask "Dibya's GitHub user name (for GHCR)" GH_USER
    ask "Model image on GHCR (owner/name, e.g. dibya/audit-model)" MODEL_REPO
    ask "Dashboard image on GHCR (owner/name)" DASH_REPO
    ask "Release workflow, as https://github.com/<owner>/<repo>/.github/workflows/release.yml" IDENTITY
    case "$IDENTITY" in https://github.com/*/.github/workflows/*.yml) ;; *) stop "that is not a workflow URL";; esac
    printf 'GHCR_USER=%q\nMODEL_REPO=%q\nDASHBOARD_REPO=%q\nCERT_IDENTITY=%q\n' \
        "$GH_USER" "${MODEL_REPO,,}" "${DASH_REPO,,}" "$IDENTITY" > /etc/audit/release.conf
fi
if ! keep /etc/audit/ghcr-token; then
    ask "Dibya's GHCR token (read:packages only; not shown)" TOKEN secret
    printf '%s' "$TOKEN" > /etc/audit/ghcr-token; unset TOKEN
fi
if ! keep /etc/audit/agent.env; then
    ask "AIMScribe server" SERVER "" "$BETA_SERVER"
    printf 'AIMS_SERVER=%s\nMACHINE_ID=\n' "$SERVER" > /etc/audit/agent.env
fi
. /etc/audit/agent.env
if [ ! -s /etc/audit/pg.env ]; then
    PW=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)
    printf 'POSTGRES_USER=audit\nPOSTGRES_DB=audit\nPOSTGRES_PASSWORD=%s\n' "$PW" > /etc/audit/pg.env
    printf 'PORT=8080\nDATABASE_URL=postgresql://audit:%s@postgres:5432/audit\nAIMS_READ_URL=http://172.31.20.1:7070\nAIMS_TRANSCRIPT_BASE=/aimscribe/transcript/\n' \
        "$PW" > /etc/audit/app.env
    unset PW
fi
chmod 600 /etc/audit/*.env /etc/audit/ghcr-token /etc/audit/release.conf

# ---------------------------------------------------------------- 5. services
say "5. Services: firewall, the audit door's relay, deploy timer, nightly dump"
install -m 0644 "$HERE/compose.yml" /etc/audit/compose.yml
install -m 0644 "$HERE/sample_inputs.json" /etc/audit/sample_inputs.json
install -m 0755 "$HERE/audit-deploy.sh" /usr/local/sbin/audit-deploy
install -m 0755 "$HERE/audit-firewall.sh" /usr/local/sbin/audit-firewall
install -m 0644 "$HERE"/systemd/*.service "$HERE"/systemd/*.timer /etc/systemd/system/
sed "s/@DOCKER_HOST_IP@/$DOCKER_HOST_IP/" "$HERE/systemd/audit-door.socket" \
    > /etc/systemd/system/audit-door.socket
if command -v ufw >/dev/null && ufw status | grep -q "^Status: active"; then
    ufw allow from "$EDGE_NET" to "$DOCKER_HOST_IP" port 8445 proto tcp >/dev/null  # the gateway only
fi
systemctl daemon-reload
systemctl enable --now audit-firewall.service audit-door.socket \
    audit-deploy.timer audit-backup.timer

# ---------------------------------------------------------------- 6. enrolment
say "6. Enrol the agent on AIMScribe"
if [ -z "${MACHINE_ID:-}" ]; then
    python3 /opt/aimscribe-agent/agent.py whoami --server "$AIMS_SERVER" | tee /tmp/audit-whoami
    echo
    grep sign_pubkey /etc/audit/agent-public.txt
    echo
    echo "Enrol it now: the snippet 'Enrol the audit agent' on the plan page, in the console of"
    echo "the signed-in dashboard of $AIMS_SERVER, with the sign_pubkey and the address above."
    ask "Paste the machine_id it answered (or press Enter to finish later)" MID optional
    if [ -n "$MID" ]; then
        [[ "$MID" =~ ^[0-9a-f-]{36}$ ]] || stop "that is not a machine_id"
        sed -i "s/^MACHINE_ID=.*/MACHINE_ID=$MID/" /etc/audit/agent.env
        MACHINE_ID=$MID
    fi
fi
if [ -n "${MACHINE_ID:-}" ]; then
    systemctl enable --now aimscribe-audit-agent.service aimscribe-audit-read.service
    echo "The agent and the read service are running (journalctl -u aimscribe-audit-agent -f)."
else
    echo "Run ./bootstrap.sh again once enrolled; every finished step is kept."
fi

say "Done"
echo "Releases: Dibya tags vX.Y.Z; within 2 minutes 'audit-deploy status' shows it running."
echo "Stop everything of his at once: audit-deploy stop  (jobs wait on AIMScribe)."
echo "His dashboard: https://<this host>:8444  (TCP 8444 open in DigitalOcean's firewall)."
echo "Who may open it: the beta dashboard's People page, role Auditor."
