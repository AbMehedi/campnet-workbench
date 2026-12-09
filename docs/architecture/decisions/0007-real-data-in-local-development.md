# 7. Real data in local development, never in git

Date: 2026-12-10
Status: Accepted (maintainer, 2026-12-10)
Amends: ADR 0003 (consequence "must not run development against real data"), ADR 0004
(consequence "development is never for real data"), ADR 0006 (erasure "before real data is
imported"), AGENTS.md rules 1 and 6.

## Context
Some behavior can only be checked with a real Apify export: the exact field shapes, how long the
signed image links (`oe=` expiry) stay valid, and how the CDN answers. The image links expire,
so downloading (M2-08, moved to right after M2-07a) must be designed and tested against real
exports. The maintainer (project owner) scrapes test datasets with Apify and decided on
2026-12-10 that real data may be used in the local `development` stack, but never in git.

Until now three ADRs and AGENTS.md said `development` is never for real data, because it logs
full tracebacks (ADR 0003), accepts placeholder secrets (ADR 0004), and real data could not be
removed again before an erasure procedure exists (ADR 0006).

## Decision
1. **Real data may be used in the maintainer's local development stack** (`APP_ENV=development`,
   ports bound to `127.0.0.1` as in `compose.yaml`). Not on a shared, exposed or deployed
   instance: those stay strict (ADR 0004) and wait for M4 and the erasure procedure.
2. **Never in git.** Real exports, media, OCR output, annotations, database dumps and logs are
   never committed, pushed or attached to issues or PRs. Real export files live under `var/real/`
   (git-ignored with `var/`). The commit guard hook stays as it is.
3. **Tests, fixtures and CI stay synthetic** (design §10.2 #11). A test never reads `var/real/`.
4. **Secrets are real even in development** when real data is loaded: a generated
   `APP_SECRET_KEY` and a non-placeholder database password in `.env`. The settings guard does
   not enforce this in development; the maintainer does.
5. **Development logs count as real data.** With tracebacks on (ADR 0003), a log line can hold
   post text. `docker compose logs` output from a stack with real data is not pasted into chats,
   issues or commits.
6. **AI agents don't read real content.** Coding agents (Claude Code and others) do not open real
   export files, media, logs, or query results that contain post text or author data, because
   that would send it to an outside service. Tools written for real-data checks print aggregates
   only (counts, issue codes, field names, durations), and the maintainer shares only that output.
7. **Removal until the erasure procedure exists:** the append-only rows can't be deleted one by
   one, so the only way to remove real data is to delete the whole local database and media
   volumes, which only the maintainer runs. The erasure procedure (ADR 0006) remains required
   before any shared or deployed instance holds real data.
8. **The researcher is responsible** for platform terms, ethics approval and consent for each
   scrape. The software takes no position on them.

## Consequences
- The dev CLI (M2-04e2) may create projects for real data in development. It stays refused in
  strict environments until M4.
- `InsecureSettingsWarning` no longer says "never use it with real data"; it says to set real
  secrets before loading real data.
- The roadmap moves M2-08 (media download and its policy ADR) to right after M2-07a.
- Protection of real data on the maintainer's machine relies on that machine: disk encryption is
  recommended, and volume backups are real data too.
- Revisit when the project has more than one person with access, or before any deployment.
