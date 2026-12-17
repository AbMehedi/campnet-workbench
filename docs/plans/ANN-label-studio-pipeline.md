# ANN — Annotation in Label Studio CE (dataset due 2027-01-25)
Status: **approved** (maintainer, 2026-12-11) · Date: 2026-12-11 · ADR 0009

## Goal
A curated, annotated Bangla multimodal dataset (v1.0) by **Mon 2027-01-25**:
- posts with their images and **human-corrected image text**
- each post labelled independently by 3 remote annotators in Label Studio Community Edition (CE),
  then adjudicated
- exported as JSONL with a provenance manifest and an agreement report

The Workbench (M2–M5) is paused until then (ADR 0009).

## Decisions (maintainer, 2026-12-11)
1. Annotation moves to Label Studio CE now.
2. The maintainer's laptop is the server (start fast). Annotators are remote.
3. One Label Studio instance per annotator, plus one for adjudication. CE has no roles: in a shared
   instance every user can see, edit and delete everyone's work.
4. Workbench feature work pauses until 2027-01-25. Every raw Apify export is kept so the Workbench
   can import it afterwards.
5. **OCR engine: EasyOCR** (Bangla + English), run on **20 images at a time**, on CPU or GPU
   (whichever the machine has). A VLM through Ollama stays a **backup**, built only if EasyOCR
   proves unusable.
   **OCR runs on the annotators' own laptops** (they are team members). Each annotator OCRs and
   then corrects the images assigned to them.
6. **OCR correction is a separate, mandatory step before annotation.** A post enters annotation
   only when every one of its images has corrected text, or a confirmed "no text".
7. The maintainer writes the codebook (1–2 days). This plan only needs its machine-readable
   structure (§Codebook file).

Proposed with this plan (confirm on approval):
- **(P2) Each image is OCR'd and corrected once,** by one annotator (images split evenly, fixed
  seed). The maintainer spot-checks about 10% in `ls-adj`. All 3 annotators then annotate the
  same frozen text.
- **(P3) Evidence rule:** text evidence is a **span**, whether in the post text or in the
  corrected image text. Visual evidence is a **box**. The modality then follows from the
  evidence (post-text span → `text`, image-text span → `image_text`, box → `image_visual`), plus
  a cross-modal checkbox.

## Design

### Pipeline: one live store, everything else write-once
```
Apify export ─► var/annotation/raw/                     never edited
  ANN-2 ─────► var/annotation/images/ + manifest        files named by SHA-256
  ANN-5a ────► var/annotation/samples/*.csv             fixed once made (sample, split)
             ─► correction tasks ─► ls-ann1/2/3 (each image to ONE annotator)
  ANN-4 ─────► on the annotator's laptop: 20 images ─► EasyOCR ─► prediction (raw OCR, never edited)
             ─► the annotator corrects in their instance (their annotation = corrected text)
  ANN-6 ─────► var/annotation/snapshots/YYYY-MM-DD/     nightly export + DB backup + checksums
  ANN-5b ────► corrected text v1 per image (from the snapshot) ─► GATE: post complete?
             ─► annotation tasks ─► ls-ann1/2/3 (identical; corrected text read-only)
  ANN-7/8/9 ─► agreement report, adjudication tasks (ls-adj), var/annotation/dataset/v1.0/
```
- The only stores that change are the 4 Label Studio databases.
- `var/` is git-ignored (AGENTS.md rule 1); no real data in git.
- Scripts print aggregates only (ADR 0007).
- **Join on our IDs, never Label Studio task IDs.** Every task carries `campnet_id`, the source
  post ID, `sample`, `split`, and for image text a `text_revision` ID.
- **Corrected text is frozen once annotation starts.** If an annotator finds an error, they flag
  it and don't edit it. The maintainer records a new text revision for the dataset. Spans keep
  pointing at the revision they were made on (AGENTS.md rule 4: corrections are new revisions).

### Label Studio stack (ANN-1)
- `annotation/labelstudio/compose.yaml`, a separate Compose project from the Workbench.
- 4 services `ls-ann1`, `ls-ann2`, `ls-ann3`, `ls-adj` from one pinned image version.
- Each has its own SQLite database (one user per instance) under `var/annotation/ls/<name>/`.
- `restart: unless-stopped`.
- Ports `127.0.0.1:8081–8084` only: Docker bypasses ufw, so nothing binds to `0.0.0.0`.
- Images are mounted read-only and served through Label Studio's local-files serving (only to
  logged-in users).
- Open signup is disabled. Each instance has one admin account (maintainer, for the API) and one
  annotator account. Passwords live in a git-ignored `.env`.
- Exact environment-variable names are checked against the pinned version's docs at build time.
- Each annotator instance holds two kinds of project: **OCR correction** (their share of images)
  and **annotation** (all posts of the phase). Each phase gets new projects; a configuration is
  never edited after use.

### Remote access: Tailscale, nothing on the open internet (ANN-1)
- Install Tailscale on the laptop, enable MagicDNS and HTTPS certificates, and give the machine a
  neutral name: certificate names are public in certificate-transparency logs.
- `tailscale serve` maps each local port to an HTTPS port on the laptop's `ts.net` name.
  Traffic is end-to-end encrypted (WireGuard).
- **Node sharing:** the laptop alone is shared with each annotator's own (free) Tailscale account.
  They see that one machine, not the rest of the network.
- Access rules: shared users can reach only the 4 Label Studio ports. The Workbench ports are
  already bound to `127.0.0.1`.
- Isolation: each annotator has credentials for their own instance only.
- To check on the test day: a shared user reaches the `ts.net` HTTPS name. Fallback: the
  laptop's `100.x` address over plain HTTP, which is still encrypted inside the tunnel.
- Uptime is the laptop's:
  - agreed working hours
  - plugged in, lid-close and idle sleep disabled while serving (`systemd-inhibit`)
  - containers restart after a reboot

### OCR on the annotators' laptops (ANN-4)
A small command-line tool, `campnet-ocr`, runs on each annotator's laptop (Windows or Linux) and
talks **only to that annotator's own Label Studio instance**, with their personal API token.

**One run:**
1. Fetch the next 20 of *their* correction tasks that have no OCR yet (pilot first).
2. Download those images over Tailscale into a temporary folder.
3. Run EasyOCR with `['bn', 'en']` (English covers Banglish written in Latin script), on the GPU
   if CUDA is present, otherwise the CPU.
4. Upload each result to Label Studio as a **prediction**: the pre-filled text, plus the raw blocks
   (box, text, confidence) and `model_version` = engine version + device.
5. Delete the temporary images. Print counts only, never text.

**Records:**
- The prediction is the raw OCR record. Annotators never edit it; their correction is a separate
  *annotation* on the same task. Both appear in every export and nightly snapshot.
- Re-running is safe: tasks that already have a prediction are skipped, so a crashed run simply
  continues.
- Model-file checksums are recorded, so we can show all 3 laptops used identical EasyOCR models.

**Installation:**
- `uv` (one command on Windows PowerShell or Linux) runs the tool with Python 3.12 pinned and
  installs EasyOCR + PyTorch into an isolated environment on first run.
- GPU: PyTorch's CUDA build (on Windows it comes from PyTorch's own package index). CPU always
  works as the fallback.
- EasyOCR downloads its models once (about 100 MB).
- The API token sits in a local config file on the annotator's laptop.

**Later:** `--engine ollama` is the backup (not built now).

**To verify at build time:** that Label Studio serves local-file images to API-token requests. If
not, fall back to a small per-annotator authenticated file endpoint on the maintainer's laptop.

### Correction interface (ANN-3)
- The image, plus a `TextArea` pre-filled with the OCR output. The annotator types the text
  exactly as shown, with no spelling fixes, in reading order.
- `No text in image` checkbox. `Unreadable / partly unreadable` checkbox + note.
- Correction needs Bangla typing: Avro Keyboard on Windows, OpenBangla Keyboard on Linux (guide
  G1).

### Annotation interface (ANN-3; final after the codebook)
- **Post text** (`Text`) and **corrected image text** (`Text`, read-only): select a span, then
  pick a technique (`Labels`).
- **Image** (`Image` + `RectangleLabels`, same techniques): draw a box for *visual* evidence, then
  pick a technique. Each box has a "works only together with the text" checkbox (cross-modal).
- **Post level:**
  - No technique (checkbox)
  - Script (single choice: `bengali`, `latin_bangla`, `mixed`, `english`, `other`)
  - Unsure (checkbox) + note
  - Other → which technique (required text)
  - "Image text has an error" flag + note
- **The post's labels are the union of its evidence labels.** There is no separate checklist, so
  labels and evidence can't contradict each other. The progress script flags anything a rule can't
  enforce.
- Hotkeys for the labels.
- Multi-image posts: check `Image valueList` with boxes on the pinned version. If it doesn't work,
  the sample takes posts with at most 1 image and reports how many were left out.

### Codebook file (input to ANN-3)
`annotation/codebook/campnet-bn-<version>.yaml` holds IDs, English and Bangla names, coarse parents
(Ethos/Pathos/Logos), the merge target, hotkeys, and the post-level fields. It has no example
text, so it can live in git. The full Bangla codebook with real examples stays in
`docs/private/`.

### Scripts: `annotation/` (own `uv` project, synthetic-data tests)
| Slice | What | Needed by |
|---|---|---|
| ANN-1 | Label Studio stack + Tailscale + keep-awake | Dec 12 |
| ANN-2 | `download_images`: from an Apify export, download photos, video thumbnails and link previews. Rules from ADR 0008: https, `fbcdn.net` hosts only, no redirects, size limit, decode check, soonest expiry first. SHA-256 file names; a manifest; aggregates only | first scrape |
| ANN-3 | `make_config`: codebook YAML → Label Studio XML for correction and annotation, with validation | Dec 14 |
| ANN-4 | `push_corrections` (maintainer: correction tasks, split by annotator) + `campnet-ocr` (annotator laptops: 20 images per run, EasyOCR on CPU/GPU, predictions back to Label Studio) | Dec 14 |
| ANN-5 | `build_sample` (remove duplicates by post ID and pHash near-copies kept in one split; fixed-seed samples pilot1 = 100, pilot2 = 50, main = N; ~20% test split) + `push_tasks` (**the gate:** only posts whose images all have corrected text) | Dec 14 / Dec 16 |
| ANN-6 | `snapshot` (nightly timer) + `progress`: API export of every instance, SQLite online backup, SHA-256 checksums, **copy to an off-laptop drive**; progress per annotator and rule checks | Dec 16 |
| ANN-7 | `agreement`: Krippendorff's alpha per technique and per coarse class (bootstrap interval), raw agreement, positives (≥ 2 of 3), merge flags (alpha < 0.4 or < 5 positives), confusion pairs, Unsure rates | Dec 22 |
| ANN-8 | `adjudication`: posts with any disagreement → `ls-adj` tasks with the 3 annotations as predictions (one model version per annotator) | Jan 18 |
| ANN-9 | `build_dataset`: JSONL of raw OCR, corrected text revisions, every annotator's annotations and the adjudicated labels; span offsets converted to code points (Label Studio's are probably UTF-16: check, and verify each span's text); manifest + agreement report | Jan 22 |

Annotator guides (written once ANN-1 and ANN-3 run, checked against the real screen; no data,
so they can live in `docs/annotation/`):
- **G1 setup:** Tailscale, accept the share, open your link, log in, change your password, copy
  your API token, install `uv` + `campnet-ocr`, Bangla keyboard.
- **G2 correcting OCR**, then **G3 annotating:** the screens, the steps, rules (independence, no
  searching the post, no screenshots, breaks), and what to do when stuck. Bangla versions on
  request.

### Schedule
| When | What |
|---|---|
| Sat 12 Dec | ANN-1 stack + Tailscale (maintainer runs the `sudo` steps); ANN-2 downloader; scrape |
| Sun 13 Dec | Codebook v0 (maintainer); ANN-3 configs; ANN-4 OCR; ANN-6 snapshots |
| Mon 14 Dec | ANN-5 sample + correction tasks; test day: one Windows and one Linux annotator install and run a first batch |
| Tue 15 – Wed 16 Dec | **Pilot images OCR'd + corrected** by annotators (split by 3); onboarding + 10 practice posts; gate → pilot tasks |
| Thu 17 – Tue 22 Dec | Pilot 1 annotation (100 × 3); ANN-7 ready |
| Wed 23 – Sat 26 Dec | Agreement, merges, codebook v1. **Annotators correct re-pilot + main images** |
| Sun 27 – Thu 31 Dec | Re-pilot (50); main-image correction finishes; freeze v1.0 |
| Fri 1 – Mon 18 Jan | Main annotation; daily snapshot + progress |
| Tue 19 – Fri 22 Jan | ANN-8 adjudication; ANN-9 dataset |
| Sat 23 – Mon 25 Jan | Dataset v1.0 + report |

The main sample size is set on Dec 23 from pilot 1's measured minutes per image (correction) and
per post (annotation).

## Tests
- Synthetic fixtures only.
- Each script has unit tests: URL rules, manifest, config generation from a sample codebook, OCR
  run batching and record format (with a fake engine), the gate, fixed-seed sampling, duplicate
  grouping, alpha on known-answer tables, offset conversion with Bangla combining marks, ZWJ/ZWNJ,
  emoji and mixed script.
- ANN-1: a test day with one annotator, plus a restore test: start Label Studio from a snapshot
  and open it.

## Risks / open points
- **Laptop = single point of failure** (sleep, power, network, theft). Snapshots must leave the
  laptop every night (external drive or institutional storage: **maintainer to choose**).
- **EasyOCR quality on real Bangla images** is modest. Correction carries the quality, so it is
  mandatory and spot-checked. Ollama (a small VLM on a 4 GB annotator GPU) is the backup, after a
  20-image comparison, if correcting EasyOCR output turns out too slow.
- **Images are processed on annotators' laptops** (temporary copies, deleted after each run). The
  ethics approval should cover team members processing data on their own devices. Recommend disk
  encryption (BitLocker / LUKS) on those laptops.
- **Windows + GPU install** is the fiddliest step (CUDA build of PyTorch). Test day: one Windows
  and one Linux annotator run a first batch of 20 with the maintainer. CPU is the fallback.
- **Speed:** each run of 20 is timed and reported (images per minute, device).
- **Correction workload** is unknown until the pilot. Typing Bangla is slow, and the time goes into
  the main-sample sizing.
- **Annotations can be edited in place** in Label Studio (AGENTS.md rule 4). Nightly snapshots keep
  the history at daily granularity. After a phase closes, its projects are archived (no more
  edits).
- **No server-side workflow enforcement** (rule 5) in Label Studio: instance isolation, the gate
  and the scripts' rule checks stand in for it until the Workbench returns.
- **Removing a post** (takedown or ethics request): delete it from raw, images, OCR, samples, all
  4 instances and future snapshots. The steps are written down before the pilot.
- Ask the co-supervisor: is EasyOCR + correction acceptable instead of VLM OCR for v1.0 (it was
  their fallback)?
- Open for the codebook: show the page name to annotators? Include video posts (thumbnail + text
  only) or leave them out?

## Paused (resume after 2027-01-25)
Roadmap M2-05b1b onward, M3–M6. OCR runs, text revisions and the dataset keep IDs and formats that
the Workbench's `ocr_runs` / `text_revisions` (M3) can import later.

## Implementation notes

### ANN-1 (2026-12-11): built; Tailscale check pending
- **Image:** `heartexlabs/label-studio` 1.23.0, pinned by digest. Default single-container mode,
  i.e. Label Studio's own server, as in its Docker quick start. That is enough for one user per
  instance on a private network; uWSGI would need 4 extra nginx containers.
- **Settings checked against the image's source:**
  - `LABEL_STUDIO_` prefix; local-files serving and document root
  - `DISABLE_SIGNUP_WITHOUT_LINK`
  - `COLLECT_ANALYTICS=false`, `LATEST_VERSION_CHECK=false`
  - `ENABLE_LEGACY_API_TOKEN` + `USER_TOKEN` give the admin a fixed API token
  - `CSRF_TRUSTED_ORIGINS` for the HTTPS origin behind `tailscale serve`
- **Checked on a throwaway instance:**
  - health OK; data files owned by the host user (`user: "<uid>:0"`); the secret key persists in
    the data folder, so logins survive restarts
  - signup without an invite is refused (403)
  - the admin token reaches the API
  - `/data/local-files/` returns the exact image bytes to a token request (200), refuses an
    anonymous one (401), and refuses a path outside the root
  - images are mounted read-only
  - about 260 MB of memory per instance
  - **So ANN-4 fetches images through Label Studio; no fallback file server is needed.**
- **Projects:** each project needs a local-files storage entry (`path=/label-studio/files/images`)
  for its images to be served.
- **Laptop:** lid close suspends by default and nothing else does. `keep-awake.sh`
  (`systemd-inhibit`, no root) blocks sleep, idle and the lid action while it runs.
- **Exposure over Tailscale:** only LLMNR (port 5355) listens on all interfaces; everything else
  is loopback. Access rules still limit shared users to 8081–8084.
- **Still to check on the test day:** `tailscale serve` on ports 8081–8084, the CSRF/HTTPS
  login, invite links showing the `ts.net` address, and a shared user's access.

### ANN-2 (2026-12-11): built; first real-export run pending
- **Code:** `annotation/` is its own `uv` project (`campnet-annotation`: httpx, Pillow; dev:
  ruff, strict mypy, pytest). Command: `uv run campnet-download-images <export> [--dry-run]`.
- **Image fields:**
  - photos: `photo_image.uri`, then `thumbnail` (as the adapter v1 does)
  - video thumbnails: `thumbnailImage`; link previews: `large_share_image`
  - both accepted as a URL string or a mapping with `uri`/`url`, since their real shape is
    unconfirmed
  - anything else is counted by `__typename`, so the first real dry run also does M2-04h's job
    of naming the unknown types
- **ADR 0008 rules:**
  - https, `fbcdn.net`, port 443, no user info
  - resolve once; refuse if any address is not global (IPv4-mapped IPv6 included)
  - connect to the checked address with SNI and Host set to the real host name
  - no redirects, no environment proxy, cookies cleared, honest User-Agent
  - 25 MiB cap while streaming
  - format from the bytes, then a Pillow verify + decode
  - bytes kept exactly as received
  - 403/404/410 are final; timeouts, network errors, 5xx and 429 get up to 3 attempts with
    backoff (Retry-After up to 60 s), never after `oe`
  - sequential, soonest expiry first
- **Files:**
  - `raw/` gets one read-only copy of the export; a different file with the same name is refused
  - `images/<sha256>.<ext>` is written once, read-only, through a temporary file and an
    atomic rename
  - `manifests/images.jsonl` is append-only, one line per image per run (post ID, media index,
    kind, field, typename, outcome, reason, attempts, sha256, format, size, dimensions, link
    expiry, export file + sha256, run ID); URLs are not copied
  - a lock file stops parallel runs; already-stored images are skipped, failed ones retried
- **Found while testing:** with httpx's connection pool, a second host on the same address reused
  the first host's TLS connection. Its certificate was never checked. The pool keys by address,
  not by SNI. Keep-alive is therefore off. Checked against a public site: right name OK, wrong
  name refused at TLS.
- **Tests:** 42 unit tests on synthetic data, with no network calls (`httpx.MockTransport`, an
  injected resolver and clock).

### ANN-1 follow-up (2026-12-18): live on Tailscale; cookies and Sentry fixed
- **Live:**
  - Tailscale host `campnet-ls` with MagicDNS and HTTPS; `tailscale serve` on 8081–8084,
    tailnet only; addresses in `.env`
  - grants: own devices have full access; `autogroup:shared` gets only `tcp:8081-8084` on the
    laptop
  - every copy checked over https: health and login page 200, API with key 200, without key 401
- **Cookies:**
  - **Problem:** all copies share one host name, and browsers scope cookies by host, not port.
    So logging in to one copy logged the browser out of the others.
  - **Fix:** `campnet_ls_settings.py` gives each copy its own cookie names
    (`<copy>_sessionid`, `<copy>_csrftoken`) and makes them Secure.
  - **How it loads:** it names the stock settings module while importing it. The stock module
    reads `django.conf.settings` during import, for Sentry set-up.
  - **Checked:**
    - the cookie names and the settings Label Studio sees: same apps, middleware, session
      engine and database as stock
    - logging in to all 4 copies in one browser session keeps all 4 logged in
  - **Not affected:** the web app reads the CSRF token from the page, not from the cookie by
    name; the bundle has no "csrftoken" string.
- **Sentry (correction to the ANN-1 notes):** the stock `label_studio.py` settings point
  `SENTRY_DSN` and `FRONTEND_SENTRY_DSN` at Heartex's Sentry by default.
  - Both are now blank, in `compose.yaml` and in the settings file.
  - Checked: the Sentry client is inactive, and the pages no longer contain a Sentry address.
  - Before the fix the copies held no real data, so no research data could have been sent.
- **Real-annotator check (2026-12-18):** one remote annotator on Windows reached her copy
  through Tailscale node sharing. The share invite was accepted; the host name resolves to
  the laptop's Tailscale address through Tailscale DNS; ping replies; Label Studio opened.
  ANN-1 is done. Annotator-guide fixes from her feedback are still to come.
