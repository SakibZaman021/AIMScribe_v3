# Dibya's space on this server

The owner's decision (4 December 2026): AIMScribe gives Dibya's audit system three
things, and decides nothing else about it.

| What | How |
|---|---|
| A share of this machine | user `dibya`; 2 CPU cores, 3 GB memory (systemd `user-<uid>.slice`), a 60 GB disk of his own mounted as his home (`/var/lib/dibya-home.img`); his own rootless Docker; no administrator rights, not in the `docker` group; `/srv` (AIMScribe's data) closed to him by ACL |
| Port 8444 | the gateway adds HTTPS and passes everything to `127.0.0.1:8080` through `dibya-door.socket`; no sign-in of ours. It only removes AIMScribe's `aims_*` cookies (a browser sends them to every port) and stops his program from setting one |
| The data | `aimscribe-deliver.service` (the pipeline agent, role `metrics`, `--deliver-dir`) writes each consultation's original clinical JSON, transcript and NER into `/home/dibya/inbox`, under the archive's folders and names. Never audio: a metrics machine cannot fetch it |

His guide: `AIMScribe_Dibya_Space_on_the_Server.pdf` (edition 5).

## Setting it up (owner, after 20:30)

```bash
cd ~/AIMScribe_v3 && sudo deploy/dibya/setup_space.sh
```

It prints the delivery service's `sign_pubkey` and address. Enrol them as a `metrics`
machine (no `box_pubkey`), then:

```bash
sudo deploy/dibya/setup_space.sh --machine <machine_id>
sudo deploy/dibya/setup_space.sh --key dibya.pub          # when his SSH key arrives
```

Enrolling the first metrics machine makes a compare job for every consultation the lab
has finished, so the inbox fills with the earlier ones first.

## His GitHub sync (like the owner's deployer, inside his account)

`sudo deploy/dibya/autosync/install.sh` installs `~/bin/autosync.sh` and a user timer
(every 2 minutes) in his account, and makes a read-only GitHub key `~/.ssh/github_deploy`.
He adds its `.pub` to his repository's Deploy keys and writes `REPO=` in
`~/autosync.conf`; then each commit is pulled and `docker compose up -d --build` runs
in his rootless Docker. It runs as him, so it can touch nothing outside his space.

## Day to day

```bash
systemctl status aimscribe-deliver            # the delivery
journalctl -u aimscribe-deliver -f
systemctl status user-$(id -u dibya).slice    # his share in use
sudo systemctl stop aimscribe-deliver         # stop the data; jobs wait on the server
sudo loginctl terminate-user dibya            # stop everything of his at once
```
