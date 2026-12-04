"""
Dibya's space (deploy/dibya): the pieces that protect AIMScribe.

    cd deploy/dibya && python -m pytest -q test_space.py
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None,
                    reason="needs a Linux bash (GitHub runs it)")
def test_the_setup_script_parses():
    assert b"\r" not in (HERE / "setup_space.sh").read_bytes()
    subprocess.run(["bash", "-n", str(HERE / "setup_space.sh")], check=True)


def test_port_8444_reaches_only_his_program_and_only_from_the_gateway():
    caddy = (HERE.parent / "uiu" / "Caddyfile").read_text(encoding="utf-8")
    door = caddy[caddy.index("{$AIMS_PUBLIC_HOST}:8444 {"):]
    socket = (HERE / "dibya-door.socket").read_text(encoding="utf-8")
    proxy = (HERE / "dibya-door.service").read_text(encoding="utf-8")
    assert "reverse_proxy {$AIMS_DIBYA_UPSTREAM:host.docker.internal:8445}" in door
    assert "ListenStream=@DOCKER0@:8445" in socket                 # never 0.0.0.0
    assert "systemd-socket-proxyd 127.0.0.1:8080" in proxy
    assert "DynamicUser=yes" in proxy


def test_the_delivery_can_write_only_the_inbox_and_never_asks_for_audio():
    unit = (HERE / "aimscribe-deliver.service").read_text(encoding="utf-8")
    assert "--role metrics" in unit and "--deliver-dir /home/dibya/inbox" in unit
    assert "ProtectSystem=strict" in unit
    assert "ReadWritePaths=/home/dibya/inbox /var/lib/aimscribe-deliver /etc/aimscribe-deliver" in unit
    assert "User=aimscribe-deliver" in unit


def test_his_share_is_capped_and_he_gets_no_administrator_rights():
    script = (HERE / "setup_space.sh").read_text(encoding="utf-8")
    assert "CPU_QUOTA=200%" in script and "MEMORY=3G" in script and "DISK_GB=60" in script
    assert "MemoryMax=$MEMORY" in script and "CPUQuota=$CPU_QUOTA" in script
    for grant in ("-aG docker", "-aG sudo", "sudoers", "-G docker", "-G sudo"):
        assert grant not in script
    assert "sshd -t" in script                         # an SSH change is checked before reload
    assert 'setfacl -m "u:$USER_NAME:---" /srv' in script   # AIMScribe's data is closed to him


def test_his_github_sync_runs_as_him_and_touches_only_his_space():
    sync = (HERE / "autosync" / "autosync.sh").read_text(encoding="utf-8")
    assert "sudo" not in sync and "/srv" not in sync and "/home/aims" not in sync
    assert 'DOCKER_HOST="unix:///run/user/$(id -u)/docker.sock"' in sync   # his rootless Docker only
    assert "github_deploy" in sync
    install = (HERE / "autosync" / "install.sh").read_text(encoding="utf-8")
    assert "systemctl --user enable --now autosync.timer" in install       # a timer in HIS account
    assert "no write access" in install                                    # a read-only deploy key
