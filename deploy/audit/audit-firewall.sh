#!/usr/bin/env bash
# ================================================================
# Dibya's two Docker networks reach nothing outside themselves: no internet,
# no AIMScribe container. Replies to the host (the agent calling the model,
# the door's relay calling the dashboard) and the dashboard's calls to the read
# service on the host itself do not pass through FORWARD, so they still work.
# Idempotent; run by audit-firewall.service after Docker starts.
# ================================================================
set -euo pipefail
for net in 172.31.10.0/24 172.31.20.0/24; do
    if ! iptables -C DOCKER-USER -s "$net" ! -d "$net" -j DROP 2>/dev/null; then
        iptables -I DOCKER-USER -s "$net" ! -d "$net" -j DROP
    fi
done
# The read service listens on the audit_web bridge; ufw (if on) must let the
# dashboard reach it, and nothing else.
if command -v ufw >/dev/null && ufw status | grep -q "^Status: active"; then
    ufw allow in on br-audit-web to 172.31.20.1 port 7070 proto tcp >/dev/null
fi
echo "audit-firewall: Dibya's networks have no route out"
