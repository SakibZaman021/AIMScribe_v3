# The audit compartment (Dibya's prescription-audit service)

Dibya's system compares CMED's prescription with the NER from Rahat's lab GPU and shows each
doctor's audit on its own dashboard. It runs on droplet 1 in a compartment with hard limits,
and Dibya holds no credential of ours: no login on the server, no DigitalOcean, Cloudflare,
bucket or AIMScribe key. He releases by pushing a signed tag. The server pulls the release,
checks the signature, runs it under this folder's compose file and rolls it back if it fails.

| Fence | Setting |
|---|---|
| CPU | `audit.slice`: 1.5 vCPU at most; weight 20, so AIMScribe (100) goes first |
| Memory | 2 GB for everything here; model 1100 MB, dashboard 320 MB, Postgres 256 MB |
| Disk | `/srv/audit`, a 15 GB file system of its own (`/var/lib/audit.img`); images under 3 GB |
| Network | `audit_model` 172.31.10.0/24, `audit_web` 172.31.20.0/24: no route out (`audit-firewall.sh`) |
| Privileges | read-only, user 10001, no capabilities, no-new-privileges, 256 processes, no Docker socket |
| Way in | Cloudflare Tunnel (`audit-cloudflared`, outbound only) + Cloudflare Access with named emails |

## Files

| File | What |
|---|---|
| `bootstrap.sh` | sets it all up; run once as root, after 20:30; safe to run again |
| `compose.yml` | the owner's compose file: Dibya chooses only the images (by digest) |
| `audit-deploy.sh` | the deploy timer (`/usr/local/sbin/audit-deploy`): check, status, pin, unpin, stop, start, logs, backup |
| `audit-firewall.sh` | the no-route-out rule for Dibya's networks |
| `systemd/` | the slice, the agent, its read service, cloudflared, firewall, deploy timer, nightly dump |
| `sample_inputs.json` | what `agent.py check-model` sends the model before every release goes live |

## Setting it up (owner)

1. On droplet 1, read-only: `free -m` (available ≥ 3000 MB) and `df -h /` (≥ 40 GB free).
2. Cloudflare Zero Trust:
   - pick a domain outside uiu.ac.bd;
   - create the tunnel `aimscribe-audit` and copy its token;
   - add the public hostname `audit.<domain>` pointing to `http://localhost:8080`;
   - add an Access application on it (Google login, the viewers' emails) and copy its AUD tag.
3. After 20:30: `cd ~/AIMScribe_v3/deploy/audit && sudo ./bootstrap.sh`. Have ready:
   - Dibya's GitHub user, his two image names and his workflow URL;
   - his `read:packages` token;
   - the tunnel token, the Access team name and the AUD tag;
   - the transcript readers' emails.
4. When it prints the agent's `sign_pubkey` and address, enrol the agent from the signed-in
   beta dashboard's console (the snippet on the plan page), then paste the `machine_id`.

## Day to day

```bash
audit-deploy status                 # running release, last attempt and why
audit-deploy logs                   # the last lines of the model and the dashboard
audit-deploy pin v1.3.0             # run that release, ignore newer tags
audit-deploy unpin
audit-deploy stop                   # take Dibya's containers down; jobs wait on AIMScribe
journalctl -u aimscribe-audit-agent -f
nano /etc/aimscribe-audit/transcript-readers.txt   # read at every request, no restart
```

Dibya sees `status.json` and `logs.txt` on his dashboard's `/ops` page: they are mounted
read-only at `/run/deploy`.

Moving the compartment to a droplet of its own later takes these steps:
- run the same bootstrap there;
- point `AIMS_SERVER` at the public address;
- enrol the agent with the new address and revoke the old one.
