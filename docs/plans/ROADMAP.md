# Roadmap — small feature slices

Each item is one `/feature` run: plan → build → test → commit. Tick items when done and link the
plan file. Split anything that feels bigger than one sitting. Milestones follow the design doc §17.

**Manual checkpoints (`CP-n`)** are user-perspective tests, run by hand from a short written
script ("do X, expect Y") that is kept under `docs/testing/`, with results recorded there.
Tests, fixtures and CI use synthetic data only (AGENTS.md rule 1). Real data may be used in the
maintainer's local development stack, never in git (ADR 0007).

**Paused until 2027-01-25 (maintainer, 2026-12-11).** The first dataset is annotated in Label
Studio CE: [ANN plan](ANN-label-studio-pipeline.md), [ADR 0009](../architecture/decisions/0009-annotation-in-label-studio.md).
Workbench work resumes at M2-05b1b afterwards.

## ANN — Dataset v1.0 in Label Studio (due 2027-01-25)

- [x] ANN-1 Label Studio stack (4 instances, 127.0.0.1) + Tailscale access + keep-awake (2026-12-18: first annotator reached her copy over Tailscale)
- [ ] ANN-2 Image downloader + manifest (ADR 0008 rules)
- [ ] ANN-3 Codebook YAML → Label Studio configs (correction, annotation)
- [ ] ANN-4 Correction tasks + `campnet-ocr` (EasyOCR on annotator laptops, 20 per run)
- [ ] ANN-5 Sample builder + task push with the correction gate
- [ ] ANN-6 Nightly snapshots (off-laptop copy) + progress checks
- [ ] ANN-7 Agreement script
- [ ] ANN-8 Adjudication tasks
- [ ] ANN-9 Dataset builder + manifest

## M1 — Backend foundation (finish)

- [x] M1-00 Repository scaffold: FastAPI, settings, health checks, worker, Compose, CI
- [x] M1-01 Verify full Docker stack locally (compose up, migrate, health ready, frontend loads); fix anything found
- [x] M1-02 Structured JSON logging with request IDs + standard error envelope (design §6.5, §14.1) — [plan](0001-logging-error-envelope.md)
- [x] M1-03 Integration test harness: pytest fixtures for a throwaway Postgres DB + Redis; run in CI with service containers — [plan](0002-integration-test-harness.md)
- [x] M1-04 First migration: `users`, `projects`, `project_memberships` with roles (design §5.1, §5.3) — [plan](0003-users-projects-memberships.md)
- [x] M1-05 Worker health check: enqueue a no-op job and report worker status (design §14.2); add `job_id` to worker logs — [plan](0004-worker-health.md)
- [x] M1-06 Refuse to start in production with the default `APP_SECRET_KEY` (and placeholder DB password) — [plan](0005-secret-key-guard.md)

## M2 — Ingestion and media

One plan for the whole milestone: [M2-implementation.md](M2-implementation.md) (one branch per item).
Order changed on 2026-11-24: storage (M2-06) comes before the import job/API, because the worker
reads the uploaded file from storage.

- [x] M2-00 ADRs: [text collation](../architecture/decisions/0005-text-collation.md); [ingestion provenance, duplicates, dev-only import API, author refs](../architecture/decisions/0006-ingestion-provenance-and-duplicates.md)
- [x] M2-01 `data_sources`, `import_batches`, `raw_records` models + migration (raw_records append-only trigger)
- [x] M2-02 Streaming JSON/JSONL parser + record issue codes (pure, synthetic fixtures)
- [x] M2-03a Adapter registry + `apify.facebook_posts` v1 normalizer (pure, unit tests)
- [x] M2-03b `posts` model + migration (append-only trigger, composite FKs)
- [x] M2-04a Import chunk: `import_chunk` decides accepted/duplicate/rejected, writes raw records and posts; adapter check; no commit — [plan](M2-04a-import-chunk.md)
- [x] M2-04b Finalize batch: `finalize_batch` writes counts, issue counts and `completed_at` once; `existing_record_indexes` — [plan](M2-04b-finalize-batch.md)
- [x] M2-04c Import run: `run_import` (chunking by count and bytes, retry idempotency), per-project concurrency, committed-session test fixture — [plan](M2-04c-run-import.md)
- [x] M2-04d Synthetic Apify fixture files (small JSON/JSONL, edge cases) + an end-to-end import test + a rule-1 guard — [plan](M2-04d-fixtures.md)
- [x] M2-04e Dev services: `create_project`, `create_data_source` with validated input — [plan](M2-04e-dev-services.md)
- [x] M2-04e2 Dev CLI: `python -m app.cli create-project / create-data-source` on the services — [plan](M2-04e2-dev-cli.md)
- [x] M2-04g Real-export check: `python -m app.devtools.check_export` prints aggregates only (ADR 0007) — [plan](M2-04g-real-export-check.md)

Order changed 2026-12-10 (maintainer): the media path first, because real image links expire about 4½ days after a scrape (`docs/testing/real-export-findings.md`). M2-05b moves with it: imports need a way in before M2-08 can download.

- [x] M2-06 Storage interface + local filesystem adapter (moved before M2-05: the worker reads uploads) — [plan](M2-06-storage.md)
- [x] M2-05a1 `processing_jobs` table + job state service: guarded transitions, stale-job recovery (split from M2-05a, 2026-12-10) — [plan](M2-05a1-processing-jobs.md)
- [x] M2-05a2 Import job function + worker sweeps (startup and periodic) + logging + end-to-end tests — [plan](M2-05a2-import-job.md)
- [x] M2-05b1a Import upload API (dev/test only): upload → batch → job, size limits, error codes (split from M2-05b, 2026-12-10) — [plan](M2-05b1a-import-upload.md)
- [ ] M2-05b1b `GET /imports/{id}` and `GET /jobs/{id}`: status, progress, counts, a failed batch's stored records
- [ ] M2-05b2 Imports list (keyset pagination) and per-record report (outcomes and issue codes, never payloads)
- [ ] M2-04h Name the unknown media types: extend the export check's `__typename` allowlist after one look at the type names (findings: `docs/testing/real-export-findings.md`)
- [ ] M2-04i `apify.facebook_posts` v2: also map video thumbnails and link-preview images when present (optional: a missing one is not an error; every image a post showed, for reproducibility), new fingerprint, v1 unchanged (ADR 0006)
- [ ] M2-07a `media_assets` + `post_media` (ordering) + registration during import
- [ ] M2-08 Media download job, moved here 2026-12-10: signed image links (`oe=`) expire, so downloads start right after import, soonest expiry first. Policy: [ADR 0008](../architecture/decisions/0008-media-download-policy.md) (platform terms, host allowlist, SSRF)
- [ ] M2-04f Seeded demo dataset generator (JSONL only) + `make-demo-dataset`; images wait for M2-07b (after the media path, 2026-12-10)
- [ ] CP-1 Curator checkpoint (script in `docs/testing/CP-1-import.md`): import the synthetic dataset via the API docs, follow the job, read the validation report, re-import and confirm duplicates are skipped
- [ ] M2-07b Attach media files (dev-only API + CLI bulk attach) with MIME/size/dimension validation
- [ ] (future) Video files: download and store the videos themselves, after M2-08 (only thumbnails before that)
- [ ] (open, before any shared or deployed instance holds real data) Legal/ethical erasure procedure (ADR 0006, 0007)

## M3 — OCR and text correction

- [ ] M3-01 OCR adapter interface + fake adapter for tests
- [ ] M3-02 `ocr_runs` / `ocr_blocks` persistence and OCR job
- [ ] M3-03 Tesseract (`ben`) adapter — record engine/model versions
- [ ] M3-04 `text_revisions` + correction endpoint; Unicode offset test suite (Bangla, ZWJ/ZWNJ, emoji)
- [ ] CP-2 OCR checkpoint: OCR synthetic Bangla images, correct text, confirm originals are unchanged and offsets survive combining marks / ZWJ / ZWNJ / emoji

## M4 — Annotation (auth first)

- [ ] M4-01 Authentication (decide session model → ADR), Argon2id, login rate limit
- [ ] M4-02 Central project-scoped authorization + cross-project access tests
- [ ] M4-03 Codebook versions + technique labels (config-driven)
- [ ] M4-04 Annotation tasks, assignments, server-enforced state machine
- [ ] M4-05 Annotations + evidence (text span, image region) with validation
- [ ] M4-06 Frontend: login, task queue, post/media viewer (+ backend post-list endpoint and its posts-by-date index, deferred from M2-03b)
- [ ] M4-07 Frontend: text-span and image-region selection, submit annotation
- [ ] CP-3 Annotator/reviewer checkpoint (first browser test by non-developers): log in, task queue, text-span + image-region evidence, submit; a second user cannot see another project

## M5 — Review and export

- [ ] M5-01 Review / revision request / adjudication with preserved history
- [ ] M5-02 Audit events for key actions
- [ ] M5-03 JSONL/CSV export job + provenance manifest
- [ ] CP-4 Researcher checkpoint: export, then verify the provenance manifest against what was annotated and reviewed

## M6 — Release readiness

- [ ] M6-01 Choose license (ADR) and add LICENSE
- [ ] M6-02 Synthetic demo project + seed script (builds on M2-04f)
- [ ] M6-03 Backup/restore script and guide; deployment guide
- [ ] M6-04 Production image without dev dependencies (`uv sync --no-dev` build target)
