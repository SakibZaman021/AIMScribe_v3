# The audit compartment (Dibya's prescription-audit service)

Dibya's system compares CMED's prescription with the NER from Rahat's lab GPU and shows each
doctor's audit on its own dashboard, at `https://aimscribe.iriic.uiu.ac.bd:8444`. It runs on
droplet 1 in a compartment with hard limits, and Dibya holds no credential of ours: no login on
the server, no DigitalOcean, bucket or AIMScribe key. He releases by pushing a signed tag. The
server pulls the release, checks the signature, runs it under this folder's compose file and
rolls it back if it fails.

| Fence | Setting |
|---|---|
| CPU | `audit.slice`: 1.5 vCPU at most; weight 20, so AIMScribe (100) goes first |
| Memory | 2 GB for everything here; model 1100 MB, dashboard 320 MB, Postgres 256 MB |
| Disk | `/srv/audit`, a 15 GB file system of its own (`/var/lib/audit.img`); images under 3 GB |
| Network | `audit_model` 172.31.10.0/24, `audit_web` 172.31.20.0/24: no route out (`audit-firewall.sh`) |
| Privileges | read-only, user 10001, no capabilities, no-new-privileges, 256 processes, no Docker socket |
| Way in | the gateway's audit door, `:8444`: Google sign-in on the beta portal as an **Auditor** (or an admin) |

## AIMScribe comes first

Dibya's releases and his programs can never hold AIMScribe back. The deploy timer (`audit-deploy.sh`)
enforces this every 2 minutes:

| Rule | Setting |
|---|---|
| A release is installed only while AIMScribe is healthy | the real API answers `127.0.0.1:6001/health/ready` |
| ... and only with room to spare | at least 1500 MB of memory free and 15 GB free on the disk Docker uses |
| Only while clinics are closed, beta included | 20:30 to 07:00 Dhaka. This machine runs the clinics' server, so a release published at 14:00 waits for the evening while the running version carries on. (`RELEASE_WINDOW=any` in `release.conf` only on a droplet of its own.) |
| After a switch, AIMScribe must stay healthy | three checks over 30 seconds, or the release is rolled back |
| The guard | AIMScribe unhealthy, or memory below 500 MB, twice in a row (4 minutes): Dibya's containers **and** agent are switched off, so jobs wait on the server. Back on after 3 good runs in a row (6 minutes). |
| A refused release leaves nothing behind | its images are deleted at once |
| The owner's stop | `audit-deploy stop` switches off his containers and his agent together |

The only thing these cannot separate is the machine itself: both run on one Linux and one Docker. On the
real server, a droplet of its own for Dibya (the same `bootstrap.sh`) removes that last shared part.

## The audit door, in plain terms

1. A person opens `https://aimscribe.iriic.uiu.ac.bd:8444`.
2. The gateway (Caddy) asks AIMScribe who they are (`/auth/check-audit`).
   - Not signed in: they go to the Google sign-in, then come back.
   - Signed in but not an auditor or admin: refused.
3. The gateway passes the page request to Dibya's dashboard:
   - with the person's email in `X-Portal-Email`, set by the gateway itself;
   - without the login cookie, which is removed first.
4. The dashboard asks for a transcript at `/aimscribe/transcript/<rec>` on the same address.
   - The gateway sends that request to AIMScribe, not to Dibya's code, with the person's own sign-in.
   - AIMScribe logs the read under their email.
5. An auditor's login opens nothing else in AIMScribe: no recording dashboard, no database viewer, no admin tools.

Dibya's dashboard listens only on the droplet's loopback (127.0.0.1:8080). The relay
`audit-door.socket`, which is systemd's own socket proxy, lets the gateway reach it. The gateway
never joins Dibya's networks.

## Files

| File | What |
|---|---|
| `bootstrap.sh` | sets it all up; run once as root, after 20:30; safe to run again |
| `compose.yml` | the owner's compose file: Dibya chooses only the images (by digest) |
| `audit-deploy.sh` | the deploy timer (`/usr/local/sbin/audit-deploy`): check, status, pin, unpin, stop, start, logs, backup |
| `audit-firewall.sh` | the no-route-out rule for Dibya's networks |
| `systemd/` | the slice, the agent, its read service, the door's relay, firewall, deploy timer, nightly dump |
| `sample_inputs.json` | what `agent.py check-model` sends the model before every release goes live |

## Setting it up (owner)

1. On droplet 1, read-only checks:
   - `free -m`: at least 3000 MB available;
   - `df -h /`: at least 40 GB free.
2. DigitalOcean → Networking → Firewalls: allow inbound TCP 8444, as was done for 9443.
3. After 20:30, once the merge is deployed, run:
   `cd ~/AIMScribe_v3/deploy/audit && sudo ./bootstrap.sh`

   Have ready:
   - Dibya's GitHub user name;
   - his two image names;
   - his release workflow URL;
   - his `read:packages` token.
4. When the bootstrap prints the agent's `sign_pubkey` and address:
   - enrol the agent from the console of the signed-in beta dashboard (the snippet on the plan page);
   - paste the `machine_id` it answers back into the bootstrap.
5. Beta dashboard → People: add Dibya and each reviewer with the role **Auditor**.

## Day to day

```bash
audit-deploy status                 # running release, last attempt and why
audit-deploy logs                   # the last lines of the model and the dashboard
audit-deploy pin v1.3.0             # run that release, ignore newer tags
audit-deploy unpin
audit-deploy stop                   # take Dibya's containers down; jobs wait on AIMScribe
journalctl -u aimscribe-audit-agent -f
```

Dibya sees `status.json` and `logs.txt` on his dashboard's `/ops` page. They are mounted read-only
at `/run/deploy`.

To move the compartment to a droplet of its own later:
- run the same bootstrap there;
- point `AIMS_SERVER` at the public address;
- set the gateway's `AIMS_AUDIT_DASHBOARD` to that droplet;
- enrol the agent again and revoke the old one.
