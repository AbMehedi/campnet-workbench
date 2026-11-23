# Roadmap — small feature slices

Each item is one `/feature` run: plan → build → test → commit. Tick items when done and link the
plan file. Split anything that feels bigger than one sitting. Milestones follow the design doc §17.

**Manual checkpoints (`CP-n`)** are user-perspective tests, run by hand from a short written
script ("do X, expect Y") that is kept under `docs/testing/`, with results recorded there.
Synthetic data only (AGENTS.md rule 1); never in `APP_ENV=development` with real data.

## M1 — Backend foundation (finish)

- [x] M1-00 Repository scaffold: FastAPI, settings, health checks, worker, Compose, CI
- [x] M1-01 Verify full Docker stack locally (compose up, migrate, health ready, frontend loads); fix anything found
- [x] M1-02 Structured JSON logging with request IDs + standard error envelope (design §6.5, §14.1) — [plan](0001-logging-error-envelope.md)
- [x] M1-03 Integration test harness: pytest fixtures for a throwaway Postgres DB + Redis; run in CI with service containers — [plan](0002-integration-test-harness.md)
- [x] M1-04 First migration: `users`, `projects`, `project_memberships` with roles (design §5.1, §5.3) — [plan](0003-users-projects-memberships.md)
- [x] M1-05 Worker health check: enqueue a no-op job and report worker status (design §14.2); add `job_id` to worker logs — [plan](0004-worker-health.md)
- [x] M1-06 Refuse to start in production with the default `APP_SECRET_KEY` (and placeholder DB password) — [plan](0005-secret-key-guard.md)

## M2 — Ingestion and media

- [ ] M2-00 ADR: PostgreSQL collation for Bangla text (ICU vs libc) — before M2-03 sorts or enforces uniqueness on text
- [ ] M2-01 `data_sources`, `import_batches`, `raw_records` models + migration
- [ ] M2-02 Apify JSON/JSONL parser with streaming + per-record validation report (synthetic fixtures)
- [ ] M2-03 Normalizer: raw record → `posts` (UTC timestamps, source metadata JSON); raw stays unchanged
- [ ] M2-04 Duplicate policy (`skip_existing`) + idempotent re-import test
- [ ] M2-04a Synthetic demo dataset for manual tests: fake Bangla/mixed-script posts + images in Apify format (early subset of M6-02)
- [ ] M2-05 Import API: upload file → import batch → queued job → status/report endpoint; recover jobs left "started" by a killed worker (found in M1-05)
- [ ] CP-1 Curator checkpoint: import the synthetic dataset via the API docs, follow the job, read the validation report, re-import and confirm duplicates are skipped
- [ ] M2-06 Storage interface + local filesystem adapter (internal keys, MIME/size checks, no path traversal)
- [ ] M2-07 `media_assets` + `post_media` (ordering) + media registration/download job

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
- [ ] M4-06 Frontend: login, task queue, post/media viewer
- [ ] M4-07 Frontend: text-span and image-region selection, submit annotation
- [ ] CP-3 Annotator/reviewer checkpoint (first browser test by non-developers): log in, task queue, text-span + image-region evidence, submit; a second user cannot see another project

## M5 — Review and export

- [ ] M5-01 Review / revision request / adjudication with preserved history
- [ ] M5-02 Audit events for key actions
- [ ] M5-03 JSONL/CSV export job + provenance manifest
- [ ] CP-4 Researcher checkpoint: export, then verify the provenance manifest against what was annotated and reviewed

## M6 — Release readiness

- [ ] M6-01 Choose license (ADR) and add LICENSE
- [ ] M6-02 Synthetic demo project + seed script (builds on M2-04a)
- [ ] M6-03 Backup/restore script and guide; deployment guide
- [ ] M6-04 Production image without dev dependencies (`uv sync --no-dev` build target)
