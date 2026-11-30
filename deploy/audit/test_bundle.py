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
