"""
The audit compartment's files say what the plan promises: every container of
Dibya's fenced (slice, memory, read-only, no privileges, no route but its own),
everything else of the compartment in the same slice, ceilings that add up,
and shell that parses. Run: cd deploy/audit && python -m pytest -q
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "pipeline_agent"))
import agent  # noqa: E402

COMPOSE = yaml.safe_load((HERE / "compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
DIBYA = ("model", "dashboard")


def _mb(value: str) -> int:
    number, unit = re.fullmatch(r"(\d+)([mg])", value).groups()
    return int(number) * (1024 if unit == "g" else 1)


def test_every_container_is_in_the_compartment_with_a_memory_ceiling():
    for name, svc in SERVICES.items():
        assert svc["cgroup_parent"] == "audit.slice", name
        assert svc["mem_limit"] == svc["memswap_limit"], name          # no swap past it
        assert svc["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in svc["security_opt"], name
        assert not svc.get("privileged") and svc.get("network_mode") != "host", name
        for volume in svc.get("volumes", []):
            assert "docker.sock" not in volume and volume.startswith("/srv/audit/"), name


def test_dibyas_containers_run_read_only_as_a_plain_user_and_publish_only_to_this_host():
    for name in DIBYA:
        svc = SERVICES[name]
        assert svc["read_only"] is True and svc["user"] == "10001:10001", name
        assert svc["pids_limit"] <= 256, name
        assert "${" in svc["image"], name                 # the deploy timer fills it in
        for port in svc.get("ports", []):
            assert port.startswith("127.0.0.1:"), (name, port)
    assert "ports" not in SERVICES["postgres"]
    assert SERVICES["dashboard"]["volumes"] == ["/srv/audit/deploy/public:/run/deploy:ro"]


def test_the_ceilings_add_up_inside_the_slice():
    slice_text = (HERE / "systemd" / "audit.slice").read_text(encoding="utf-8")
    assert "CPUQuota=150%" in slice_text and "MemoryMax=2G" in slice_text
    containers = sum(_mb(s["mem_limit"]) for s in SERVICES.values())
    assert containers <= 1800, containers        # leaves room for the host services


def test_dibyas_networks_are_the_ones_the_firewall_closes():
    nets = {n: c["ipam"]["config"][0]["subnet"] for n, c in COMPOSE["networks"].items()}
    assert nets == {"audit_model": "172.31.10.0/24", "audit_web": "172.31.20.0/24"}
    firewall = (HERE / "audit-firewall.sh").read_text(encoding="utf-8")
    for subnet in nets.values():
        assert subnet in firewall
    assert SERVICES["model"]["networks"] == ["audit_model"]
    assert set(SERVICES["dashboard"]["networks"]) == {"audit_web"}


def test_every_service_of_the_compartment_runs_in_its_slice():
    for unit in (HERE / "systemd").glob("*.service"):
        text = unit.read_text(encoding="utf-8")
        if unit.name == "audit-firewall.service":
            continue                                    # a rule, not a process
        assert "Slice=audit.slice" in text, unit.name
    for name in ("aimscribe-audit-agent.service", "aimscribe-audit-read.service"):
        text = (HERE / "systemd" / name).read_text(encoding="utf-8")
        assert "User=aimscribe-audit" in text and "LoadCredentialEncrypted=" in text
        assert "ProtectSystem=strict" in text and "NoNewPrivileges=yes" in text


def test_the_read_service_listens_where_the_dashboard_is_told_to_look():
    read = (HERE / "systemd" / "aimscribe-audit-read.service").read_text(encoding="utf-8")
    boot = (HERE / "bootstrap.sh").read_text(encoding="utf-8")
    assert "--listen 172.31.20.1:7070" in read
    assert "AIMS_READ_URL=http://172.31.20.1:7070" in boot
    assert COMPOSE["networks"]["audit_web"]["ipam"]["config"][0]["gateway"] == "172.31.20.1"


def test_the_sample_is_what_a_release_is_checked_with_and_its_answer_passes():
    inputs = json.loads((HERE / "sample_inputs.json").read_text(encoding="utf-8"))
    assert set(inputs) == {"job_id", "rec", "prescription", "ner"}
    assert not {"patient_id", "patient_name", "mobile", "encounter_id"} & set(inputs["prescription"])
    answer = json.loads((HERE / "sample_metrics.json").read_text(encoding="utf-8"))
    assert agent.check_metrics(answer) == []


def test_a_release_must_be_signed_by_the_release_workflow_for_a_version_tag():
    deploy = (HERE / "audit-deploy.sh").read_text(encoding="utf-8")
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in deploy
    assert '"^${CERT_IDENTITY}@refs/tags/v"' in deploy
    assert "^v[0-9]+\\.[0-9]+\\.[0-9]+$" in deploy
    assert "check-model" in deploy and "--expect-version" in deploy


@pytest.mark.skipif(shutil.which("bash") is None or sys.platform == "win32",
                    reason="needs a Linux bash (GitHub runs it)")
@pytest.mark.parametrize("script", ["bootstrap.sh", "audit-deploy.sh", "audit-firewall.sh"])
def test_the_shell_parses(script):
    assert b"\r" not in (HERE / script).read_bytes()
    subprocess.run(["bash", "-n", str(HERE / script)], check=True)


def test_the_gateway_reaches_the_dashboard_only_through_the_relay():
    caddy = (HERE.parent / "uiu" / "Caddyfile").read_text(encoding="utf-8")
    door = caddy[caddy.index("{$AIMS_PUBLIC_HOST}:8444 {"):]
    socket = (HERE / "systemd" / "audit-door.socket").read_text(encoding="utf-8")
    proxy = (HERE / "systemd" / "audit-door.service").read_text(encoding="utf-8")
    assert "reverse_proxy {$AIMS_AUDIT_DASHBOARD:host.docker.internal:8445}" in door
    assert "ListenStream=@DOCKER_HOST_IP@:8445" in socket        # never 0.0.0.0
    assert "systemd-socket-proxyd" in proxy
    assert "127.0.0.1:8080" in proxy
    assert SERVICES["dashboard"]["ports"] == ["127.0.0.1:8080:8080"]
    boot = (HERE / "bootstrap.sh").read_text(encoding="utf-8")
    assert 'ufw allow from "$EDGE_NET" to "$DOCKER_HOST_IP" port 8445' in boot


def test_nothing_of_cloudflare_is_left():
    for path in HERE.rglob("*"):
        if path.is_file() and path.suffix in (".sh", ".yml", ".service", ".socket", ".timer"):
            assert "cloudflare" not in path.read_text(encoding="utf-8").lower(), path.name


# ---- 2 Dec 2026: AIMScribe comes first (the release window, the install check, the guard) ----

def _bash():
    """A Linux-style bash: GitHub's, or Git for Windows' when AUDIT_TEST_BASH names it."""
    import os
    chosen = os.environ.get("AUDIT_TEST_BASH")
    if chosen:
        return chosen
    if sys.platform != "win32" and shutil.which("bash"):
        return shutil.which("bash")
    return None


needs_bash = pytest.mark.skipif(_bash() is None, reason="needs a Linux bash (GitHub runs it)")

STUBS = {
    "curl": '#!/bin/sh\nexit "$(cat "$STUB/curl_rc" 2>/dev/null || echo 0)"\n',
    "docker": '#!/bin/sh\necho "$*" >> "$STUB/docker.log"\n'
              '[ "$1" = info ] && echo /var/lib/docker\nexit 0\n',
    "df": '#!/bin/sh\necho Avail\necho "  $(cat "$STUB/free_gb")G"\n',
    "systemctl": '#!/bin/sh\necho "$*" >> "$STUB/systemctl.log"\n',
    "jq": "#!/bin/sh\necho '{}'\n",
}


class Box:
    """The deploy script's functions, with docker, curl, df and the clock stood in."""

    def __init__(self, tmp_path, server="https://aimscribe.iriic.uiu.ac.bd", window=""):
        self.tmp = tmp_path
        self.stub = tmp_path / "stub"
        self.stub.mkdir()
        for name, body in STUBS.items():
            path = self.stub / name
            path.write_bytes(body.encode())
            path.chmod(0o755)
        (tmp_path / "state" / "public").mkdir(parents=True)
        (tmp_path / "state" / "release.env").write_text("RELEASE=v0.1.0\n")
        (tmp_path / "agent.env").write_text(f"AIMS_SERVER={server}\nMACHINE_ID=abc\n")
        self.window = window
        self.set(aims_ok=True, mem_mb=4000, free_gb=60)

    def set(self, aims_ok=None, mem_mb=None, free_gb=None):
        if aims_ok is not None:
            (self.stub / "curl_rc").write_text("0" if aims_ok else "7")
        if mem_mb is not None:
            (self.tmp / "meminfo").write_text(f"MemTotal: 8000000 kB\nMemAvailable: {mem_mb * 1024} kB\n")
        if free_gb is not None:
            (self.stub / "free_gb").write_text(str(free_gb))

    def run(self, snippet):
        import os

        def unix(path):              # Git for Windows: E:/x -> /e/x (a colon would split PATH)
            text = Path(path).as_posix()
            return f"/{text[0].lower()}{text[2:]}" if len(text) > 1 and text[1] == ":" else text

        env = {**os.environ, "STUB": unix(self.stub), "AUDIT_STATE": unix(self.tmp / "state"),
               "AUDIT_AGENT_ENV": unix(self.tmp / "agent.env"), "AUDIT_COMPOSE": "/dev/null",
               "MEMINFO": unix(self.tmp / "meminfo"), "RELEASE_WINDOW": self.window,
               "STAY_SLEEP": "0"}
        script = unix(HERE / "audit-deploy.sh")
        out = subprocess.run([_bash(), "-c", f'export PATH="$STUB:$PATH"; source "{script}"; {snippet}'],
                             env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        return out.stdout.strip()

    def log(self, name):
        path = self.stub / f"{name}.log"
        return path.read_text() if path.exists() else ""

    def state(self, name):
        return (self.tmp / "state" / name).exists()


@needs_bash
def test_releases_install_only_while_clinics_are_closed(tmp_path):
    box = Box(tmp_path)
    times = {"2100": "IN", "2030": "IN", "0000": "IN", "0659": "IN",
             "0700": "OUT", "1200": "OUT", "2029": "OUT"}
    got = box.run("; ".join(f'in_window {t} && echo {t}=IN || echo {t}=OUT' for t in times))
    assert dict(line.split("=") for line in got.splitlines()) == times
    assert box.run("window") == "2030-0700"


@needs_bash
def test_beta_waits_for_the_night_too_and_the_window_can_be_set(tmp_path):
    """Beta shares this machine with the clinics' server: a release at 14:00 waits."""
    beta = Box(tmp_path, server="https://aimscribe.iriic.uiu.ac.bd:9443")
    assert beta.run("window; in_window 1400 || echo OUT") == "2030-0700\nOUT"
    (tmp_path / "set").mkdir()
    custom = Box(tmp_path / "set", window="0100-0500")
    assert custom.run("in_window 0200 && echo IN; in_window 0600 || echo OUT") == "IN\nOUT"


@needs_bash
def test_a_release_waits_while_aimscribe_is_unwell_or_the_machine_is_short(tmp_path):
    box = Box(tmp_path)
    check = 'ready_to_install && echo READY || true'
    assert box.run(check) == "READY"
    box.set(aims_ok=False)
    assert "AIMScribe is not healthy" in box.run(check)
    box.set(aims_ok=True, mem_mb=1000)
    assert "1000 MB of memory free" in box.run(check)
    box.set(mem_mb=4000, free_gb=10)
    assert "10 GB free; needs 15" in box.run(check)


@needs_bash
def test_the_guard_switches_dibya_off_while_aimscribe_suffers_and_back_on_after(tmp_path):
    box = Box(tmp_path)
    guard = 'guard && echo GO || echo HOLD'
    assert box.run(guard) == "GO"                       # all well: carry on
    box.set(aims_ok=False)
    assert box.run(guard) == "HOLD"                     # once: could be AIMScribe's own restart
    assert not box.state("guard-stopped") and "stop" not in box.log("docker")
    assert box.run(guard) == "HOLD"                     # twice in a row: off
    assert box.state("guard-stopped")
    assert "stop model dashboard" in box.log("docker")
    assert "stop aimscribe-audit-agent.service aimscribe-audit-read.service" in box.log("systemctl")
    box.set(aims_ok=True)
    for _ in range(2):
        assert box.run(guard) == "HOLD"                 # well again, but not yet for long
        assert box.state("guard-stopped")
    assert box.run(guard) == "HOLD"                     # third good run: back on
    assert not box.state("guard-stopped")
    assert "up -d" in box.log("docker")
    assert "start aimscribe-audit-agent.service" in box.log("systemctl")
    assert box.run(guard) == "GO"


@needs_bash
def test_the_guard_also_steps_in_when_memory_runs_low(tmp_path):
    box = Box(tmp_path)
    box.set(mem_mb=300)
    box.run('guard || true; guard || true')
    assert box.state("guard-stopped")
    assert "memory" in (tmp_path / "state" / "guard-stopped").read_text()


@needs_bash
def test_the_agent_is_not_started_before_it_is_enrolled(tmp_path):
    box = Box(tmp_path)
    (tmp_path / "agent.env").write_text("AIMS_SERVER=https://x\nMACHINE_ID=\n")
    box.run("section_on")
    assert "start" not in box.log("systemctl")


def test_a_refused_release_is_deleted_at_once_and_owner_stop_also_stops_the_agent():
    deploy = (HERE / "audit-deploy.sh").read_text(encoding="utf-8")
    refuse = deploy[deploy.index("refuse() {"):deploy.index("prune() {")]
    assert "prune" in refuse
    stop = deploy[deploy.index("        stop)"):deploy.index("        start)")]
    assert "section_off" in stop
    assert 'elif ! stays_healthy; then' in deploy       # rolled back if AIMScribe suffers after
