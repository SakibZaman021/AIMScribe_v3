#!/usr/bin/env bash
# Installs the GitHub sync in Dibya's account (run as root): the script, his
# user timer, and a read-only GitHub key of his own. Prints the key to add to
# his repository's Deploy keys. Safe to run again.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
U=dibya; H=/home/dibya; UID_N=$(id -u "$U")
as_him() { sudo -u "$U" -H env XDG_RUNTIME_DIR="/run/user/$UID_N" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$UID_N/bus" "$@"; }
install -d -o "$U" -g "$U" -m 700 "$H/bin" "$H/.ssh"
install -d -o "$U" -g "$U" -m 755 "$H/.config" "$H/.config/systemd" "$H/.config/systemd/user"
install -o "$U" -g "$U" -m 755 "$HERE/autosync.sh" "$H/bin/autosync.sh"
install -o "$U" -g "$U" -m 644 "$HERE/autosync.service" "$HERE/autosync.timer" "$H/.config/systemd/user/"
[ -f "$H/.ssh/github_deploy" ] || as_him ssh-keygen -q -t ed25519 -N "" -C "dibya-space-deploy" -f "$H/.ssh/github_deploy"
if [ ! -f "$H/autosync.conf" ]; then
    printf '%s\n' "# Your GitHub repository (SSH form), then save. The sync starts within 2 minutes." \
        "REPO=" "BRANCH=main" "DIR=\$HOME/app" > "$H/autosync.conf"
    chown "$U:$U" "$H/autosync.conf"
fi
as_him systemctl --user daemon-reload
as_him systemctl --user enable --now autosync.timer
as_him systemctl --user is-active autosync.timer
echo "Add this read-only key to the repository (Settings -> Deploy keys -> Add deploy key, no write access):"
cat "$H/.ssh/github_deploy.pub"
