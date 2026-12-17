# Maintaining the annotation data on your laptop (G0)

For the maintainer. Plan: `docs/plans/ANN-label-studio-pipeline.md` · ADR 0009.
No real data in this file or anywhere in git. Everything real lives under `var/annotation/`,
which git ignores.

## 1. The one idea
**Only the 4 Label Studio databases change. Everything else is written once and never edited.**
If something breaks, you rebuild from files that never change, plus the last nightly snapshot.

```
var/annotation/                    ← the dataset's home (git-ignored, keep it private)
├── raw/                           Apify exports, copied in once, never edited
├── images/                        downloaded images, named by checksum, never edited
├── manifests/                     which post each image belongs to (written by the scripts)
├── samples/                       pilot1 / pilot2 / main lists + test split, fixed once made
├── ls/ann1 ls/ann2 ls/ann3 ls/adj the 4 Label Studio databases: the ONLY live data
├── snapshots/YYYY-MM-DD/          nightly exports + database backups + checksums
└── dataset/v1.0/                  the final dataset
```

| Instance | Who | On your laptop | Over Tailscale |
|---|---|---|---|
| `ls-ann1` | annotator 1 | http://127.0.0.1:18081 | `https://<machine>.<tailnet>.ts.net:8081` |
| `ls-ann2` | annotator 2 | http://127.0.0.1:18082 | `…:8082` |
| `ls-ann3` | annotator 3 | http://127.0.0.1:18083 | `…:8083` |
| `ls-adj` | you (adjudication, spot checks) | http://127.0.0.1:18084 | `…:8084` |

## 2. Never
- Never edit a Label Studio database by hand, delete tasks, or change a project's labelling
  setup once it's in use. A new codebook version gets new projects.
- Never put anything from `var/annotation/` into git, a chat, an email or a cloud drive that
  isn't approved for research data.
- Never run `docker compose down -v` (`-v` = also delete volumes). Plain `down` is safe.
- Never run the scripts' real-data commands through Claude's `!` prompt: their output lands in
  the chat. Run them in your own terminal (ADR 0007).

## 3. First-time setup (once)
All commands run inside `annotation/labelstudio/` unless stated otherwise.

1. **Create the secrets file and folders:** `./init-env.sh you@example.org`
   - `./` = run the script in this folder. It writes `.env` (readable only by you) with your
     admin password and one access key per instance, and creates `var/annotation/`.
   - Your admin password is the `LS_ADMIN_PASSWORD` line in `.env`.
2. **Start the four instances:** `docker compose up -d`
   - `up` = create and start; `-d` = detached (in the background).
   - The first start takes about a minute. `docker compose ps` shows them as running.
3. **Install Tailscale** (if you haven't yet) and connect:
   - `sudo pacman -S tailscale` (`-S` = sync: install)
   - `sudo systemctl enable --now tailscaled` (`enable` = at every boot, `--now` = start now)
   - `sudo tailscale up` (connects; open the login link it prints)
4. **In the Tailscale admin console** (login.tailscale.com, in the browser):
   - **Machines:** rename this laptop to something neutral (e.g. `ws-01`). Certificate names
     are public.
   - **DNS:** turn on MagicDNS and HTTPS Certificates.
5. **Publish the 4 instances inside Tailscale only** (not on the internet). Run all four:
   ```
   sudo tailscale serve --bg --https=8081 http://127.0.0.1:18081
   sudo tailscale serve --bg --https=8082 http://127.0.0.1:18082
   sudo tailscale serve --bg --https=8083 http://127.0.0.1:18083
   sudo tailscale serve --bg --https=8084 http://127.0.0.1:18084
   ```
   - `serve` = forward Tailscale HTTPS traffic to a local port; `--bg` = keep it running in the
     background (it survives reboots); `--https=8081` = the port annotators use.
   - `tailscale serve status` shows the full addresses.
6. **Put those addresses into `.env`** (`LS_ANN1_URL=https://ws-01.<tailnet>.ts.net:8081`, and
   so on), then `docker compose up -d` again. Changed settings make Docker recreate the
   containers; the data stays.
7. **Share the laptop with each annotator** once they send their Tailscale email: admin console →
   Machines → this laptop → `…` → Share. Then (Access controls) allow shared users only the
   ports 8081–8084. We'll do this step together and check it.
8. **Invite each annotator into their own instance:** open their instance → Organization → Add
   People → copy the invite link → send it to that annotator only, over a private channel. They
   choose their own password.

## 4. After every scrape (same day: image links expire about 4½ days later)
Run these in your own terminal, inside `annotation/` (the first run installs the tools):
1. **Count first:** `uv run campnet-download-images ~/Downloads/<export>.json --dry-run`
   - `uv run` = run a command from this project's own Python environment.
   - `--dry-run` = only count. It shows how many images were found per kind, which media types
     had no usable image, and when the links expire. Nothing is downloaded.
2. **Download:** the same command without `--dry-run`.
   - It copies the export into `var/annotation/raw/` once, read-only. If a *different* file with
     the same name is already there, it stops: rename the new export, e.g. add the scrape date.
   - It downloads the soonest-expiring links first and never touches an expired one. Each image
     is saved once as `images/<checksum>.jpg|png|webp|gif`, read-only.
   - Each image gets one line in `manifests/images.jsonl` (which post, outcome, size). Never edit
     that file.
   - It prints counts only. Exit status 1 means some images failed: just run it again.
     Already-stored images are skipped and failed ones retried.
3. If the export is older than about 4 days, the links are dead: scrape again. A new export of
   the same posts brings fresh links, and the command fills in what's missing.

## 5. Everyday routine
- **Before annotation hours:** plug in, run `./keep-awake.sh` in a terminal and leave it open
  (Ctrl+C stops it). It blocks sleep and the lid-close action; nothing else on this laptop
  suspends it.
- **Check the instances:** `docker compose ps`. All four should show `running`. After a reboot
  they start by themselves (Docker must be running: `systemctl is-active docker`).
- **Every night (automatic, from ANN-6):** each instance is exported, each database backed up,
  checksums written to `snapshots/<date>/`, and the snapshot copied to your off-laptop drive.
- **Every morning (about 5 minutes, from ANN-6):** run the progress check (posts done per
  annotator, rule problems). It prints counts, never text.
- **Weekly:** test a restore. Start an instance from last night's snapshot and open it. A backup
  you haven't restored is only a hope.

## 6. When something goes wrong
- **An annotator can't connect:** is the laptop awake and online (`tailscale status`)? Is their
  Tailscale switched on? Is the instance running (`docker compose ps`)?
- **One instance misbehaves:** `docker compose restart ls-ann2` restarts only that one. Data is
  kept.
- **Logs** (they can show real text: read them yourself, don't paste them):
  `docker compose logs --tail 50 ls-ann2`.
- **Stop everything:** `docker compose down`. Data is kept; `up -d` brings it back.
