#!/usr/bin/env bash
# ================================================================
# Dibya's space on this server (the owner's decision, 4 Dec 2026).
# AIMScribe gives him three things and nothing more:
#   1. a share of this machine: user `dibya`, 2 CPU cores, 3 GB memory,
#      a 60 GB disk of his own (his home), his own rootless Docker;
#   2. port 8444: the gateway passes it to 127.0.0.1:8080 (his program)
#      through the relay dibya-door.socket;
#   3. the data: the delivery service puts each consultation's original
#      JSON, transcript and NER in /home/dibya/inbox (never audio).
# What he builds there is his decision. Run it as root, after 20:30:
#
#     sudo deploy/dibya/setup_space.sh                     # the space, the relay, the delivery keys
#     sudo deploy/dibya/setup_space.sh --key dibya.pub     # his SSH key (any time)
#     sudo deploy/dibya/setup_space.sh --machine <id>      # start the delivery, once enrolled
#
# Safe to run again: done steps are skipped. AIMScribe is not restarted.
# ================================================================
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
USER_NAME=dibya
HOME_DIR=/home/dibya
IMG=/var/lib/dibya-home.img
DISK_GB=60
CPU_QUOTA=200%
MEMORY=3G
DELIVER=aimscribe-deliver
SERVER=https://aimscribe.iriic.uiu.ac.bd
KEY="" MACHINE=""
while [ $# -gt 0 ]; do
    case "$1" in
        --key) KEY="$2"; shift 2 ;;
        --machine) MACHINE="$2"; shift 2 ;;
        *) echo "unknown option $1" >&2; exit 2 ;;
    esac
done
say() { printf '\n== %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "run it as root (sudo)" >&2; exit 1; }

say "1. Software"
DEBIAN_FRONTEND=noninteractive apt-get install -y -q uidmap slirp4netns acl dbus-user-session \
    python3-cryptography python3-requests >/dev/null
command -v dockerd-rootless-setuptool.sh >/dev/null || { echo "docker-ce-rootless-extras is missing" >&2; exit 1; }

say "2. His disk: $DISK_GB GB of its own, mounted as his home"
if [ ! -f "$IMG" ]; then
    fallocate -l "${DISK_GB}G" "$IMG"
    chmod 600 "$IMG"
    mkfs.ext4 -q -F -L dibya-home "$IMG"
fi
mkdir -p "$HOME_DIR"
grep -q "^$IMG " /etc/fstab || echo "$IMG $HOME_DIR ext4 loop,nodev,nosuid 0 2" >> /etc/fstab
mountpoint -q "$HOME_DIR" || mount "$HOME_DIR"

say "3. His user (no administrator rights, not in the docker group)"
if ! id "$USER_NAME" >/dev/null 2>&1; then
    useradd --home-dir "$HOME_DIR" --no-create-home --shell /bin/bash --user-group "$USER_NAME"
    cp -rT /etc/skel "$HOME_DIR"
fi
UID_N=$(id -u "$USER_NAME")
chown "$USER_NAME:$USER_NAME" "$HOME_DIR"
chmod 750 "$HOME_DIR"
rm -rf "$HOME_DIR/lost+found"
# AIMScribe's own data (/srv: archive copies, beta) was left readable by every
# user while aims was the only one. Closed to him alone, nothing else changes
# (4 Dec 2026: he could list 55 encrypted recordings there).
setfacl -m "u:$USER_NAME:---" /srv
if ! grep -q "^$USER_NAME:" /etc/subuid; then
    start=$(awk -F: 'BEGIN{m=100000} {e=$2+$3; if (e>m) m=e} END{print m}' /etc/subuid /etc/subgid)
    usermod --add-subuids "$start-$((start + 65535))" --add-subgids "$start-$((start + 65535))" "$USER_NAME"
fi

say "4. His share: $CPU_QUOTA CPU, $MEMORY memory (everything he runs, Docker included)"
mkdir -p "/etc/systemd/system/user-$UID_N.slice.d"
cat > "/etc/systemd/system/user-$UID_N.slice.d/50-dibya-share.conf" <<EOF
# Dibya's share of this machine (deploy/dibya/setup_space.sh)
[Slice]
CPUQuota=$CPU_QUOTA
MemoryMax=$MEMORY
MemorySwapMax=0
TasksMax=4096
EOF
systemctl daemon-reload
loginctl enable-linger "$USER_NAME"

say "5. His own Docker (rootless)"
if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null || echo 0)" = 1 ] \
        && [ ! -f /etc/apparmor.d/usr.bin.rootlesskit ]; then
    cat > /etc/apparmor.d/usr.bin.rootlesskit <<'EOF'
# rootless Docker needs user namespaces (Ubuntu 24.04 restricts them)
abi <abi/4.0>,
include <tunables/global>
/usr/bin/rootlesskit flags=(unconfined) {
  userns,
  include if exists <local/usr.bin.rootlesskit>
}
EOF
    systemctl reload apparmor
fi
for _ in $(seq 20); do [ -d "/run/user/$UID_N" ] && break; sleep 1; done
# His user manager may have started before dbus-user-session was installed: no bus,
# and the rootless installer then makes only a CLI context. Restart it once.
if [ ! -S "/run/user/$UID_N/bus" ]; then
    systemctl restart "user@$UID_N.service"
    for _ in $(seq 20); do [ -S "/run/user/$UID_N/bus" ] && break; sleep 1; done
fi
as_him() { sudo -u "$USER_NAME" -H env XDG_RUNTIME_DIR="/run/user/$UID_N" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_N/bus" "$@"; }
if [ ! -S "/run/user/$UID_N/docker.sock" ]; then
    as_him bash -c 'cd ~ && dockerd-rootless-setuptool.sh install' >/dev/null
fi
grep -q DOCKER_HOST "$HOME_DIR/.bashrc" || \
    echo "export DOCKER_HOST=unix:///run/user/$UID_N/docker.sock" >> "$HOME_DIR/.bashrc"
as_him docker -H "unix:///run/user/$UID_N/docker.sock" info --format 'his Docker: {{.ServerVersion}}, rootless {{.SecurityOptions}}' \
    | sed 's/name=//g' | cut -c1-120

say "6. Port 8444 -> his 127.0.0.1:8080 (the gateway reaches the relay on docker0)"
DOCKER0=$(ip -4 -o addr show docker0 | awk '{print $4}' | cut -d/ -f1)
EDGE=$(docker network inspect aims-edge -f '{{(index .IPAM.Config 0).Subnet}}')
sed "s/@DOCKER0@/$DOCKER0/" "$HERE/dibya-door.socket" > /etc/systemd/system/dibya-door.socket
install -m 0644 "$HERE/dibya-door.service" /etc/systemd/system/dibya-door.service
systemctl daemon-reload
systemctl enable --now dibya-door.socket
if ufw status | grep -q "^Status: active"; then
    ufw allow from "$EDGE" to "$DOCKER0" port 8445 proto tcp comment "8444 -> dibya" >/dev/null
fi

say "7. His inbox and the delivery service's keys"
id "$DELIVER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$DELIVER"
setfacl -m "u:$DELIVER:x" "$HOME_DIR"
install -d -o "$DELIVER" -g "$USER_NAME" -m 2770 "$HOME_DIR/inbox"
install -d -m 0755 /opt/aimscribe-deliver
install -m 0644 "$REPO/pipeline_agent/agent.py" "$REPO/pipeline_agent/pipeline_seal.py" /opt/aimscribe-deliver/
install -d -o "$DELIVER" -g "$DELIVER" -m 0700 /etc/aimscribe-deliver /var/lib/aimscribe-deliver
install -d -m 0700 /etc/credstore.encrypted
if [ ! -f /etc/aimscribe-deliver/sign.key ]; then
    # a passphrase nobody types or sees: kept only as this machine's encrypted credential
    PASS=$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')
    ( cd /tmp && sudo -u "$DELIVER" env AIMS_AGENT_PASSPHRASE="$PASS" \
        python3 /opt/aimscribe-deliver/agent.py keygen --keys /etc/aimscribe-deliver ) \
        | grep sign_pubkey > /etc/aimscribe-deliver/public.txt
    printf '%s' "$PASS" | systemd-creds encrypt --name=agent-passphrase - \
        /etc/credstore.encrypted/aimscribe-deliver-passphrase
    unset PASS
fi
cat /etc/aimscribe-deliver/public.txt
( cd /tmp && python3 /opt/aimscribe-deliver/agent.py whoami --server "$SERVER" ) | head -1 || true

say "8. SSH: he may log in with his key"
CONF=/etc/ssh/sshd_config.d/10-aimscribe.conf
if grep -q "^AllowUsers" "$CONF" && ! grep -q "^AllowUsers.*\b$USER_NAME\b" "$CONF"; then
    cp "$CONF" "$CONF.before-dibya"
    sed -i "s/^AllowUsers .*/& $USER_NAME/" "$CONF"
    if sshd -t; then systemctl reload ssh; else cp "$CONF.before-dibya" "$CONF"; echo "sshd refused the change; restored" >&2; exit 1; fi
fi
grep "^AllowUsers" "$CONF"
if [ -n "$KEY" ]; then
    install -d -o "$USER_NAME" -g "$USER_NAME" -m 700 "$HOME_DIR/.ssh"
    grep -qxF "$(cat "$KEY")" "$HOME_DIR/.ssh/authorized_keys" 2>/dev/null || cat "$KEY" >> "$HOME_DIR/.ssh/authorized_keys"
    chown "$USER_NAME:$USER_NAME" "$HOME_DIR/.ssh/authorized_keys"
    chmod 600 "$HOME_DIR/.ssh/authorized_keys"
    echo "his key is installed"
fi

if [ -n "$MACHINE" ]; then
    say "9. The delivery service"
    [[ "$MACHINE" =~ ^[0-9a-f-]{36}$ ]] || { echo "not a machine_id" >&2; exit 2; }
    sed "s/@MACHINE@/$MACHINE/" "$HERE/aimscribe-deliver.service" > /etc/systemd/system/aimscribe-deliver.service
    systemctl daemon-reload
    systemctl enable --now aimscribe-deliver.service
    systemctl is-active aimscribe-deliver.service
fi

say "Done"
echo "His login: ssh dibya@aimscribe.iriic.uiu.ac.bd   His inbox: $HOME_DIR/inbox   His port: 127.0.0.1:8080 -> :8444"
