# 6. Ingestion: raw preservation, duplicates, jobs and the pre-auth import API

Date: 2026-11-24
Status: Accepted
Amended: 2026-11-24, M2-03a (§3 fingerprint without URLs; §9 no author fallback)
Amended: 2026-11-24, M2-04a (§3 what `content_changed` compares with, rejected records are not an
occurrence of their key; §4 rejected rows may carry a source ID)
Amended: 2026-12-10, ADR 0007 (erasure is required before a shared or deployed instance holds real data)
Amended: 2026-12-10, ADR 0008 (§8 media download policy decided; download is slice M2-08)
Amended: 2026-11-24, M2-03b (§2 posts are append-only; §4 posts' identity FK; §5 platform FK; open erasure covers `posts.source_metadata`)
Roadmap: M2 · Plan: `docs/plans/M2-implementation.md` (decisions D1–D8)

## Context
M2 imports Apify exports into projects. These choices define what "raw data is preserved" and
"no unintended duplicates" mean (design §4.1, §5.2, §17). They are hard to change once real data
exists. Authentication only arrives in M4.

## Decision
1. **Raw preservation (D3).** Each upload is stored byte-exact in private storage, and
   `import_batches.file_sha256` records its SHA-256. Every record of every batch gets one
   `raw_records` row with:
   - the parsed payload (`jsonb`), its position in the file and the SHA-256 of its canonical
     JSON;
   - the outcome (`accepted`, `duplicate` or `rejected`) and issue codes.

   JSONB doesn't keep key order or duplicate keys, and it can't store `\u0000` or lone
   surrogates. Such records are kept with `payload = NULL` and a rejection issue. The file is
   the exact record of what was received.
2. **Append-only raw records and posts.** `raw_records` rows are written once, with their
   outcome, and never changed. `posts` rows are append-only too (amended in M2-03b): a post and
   its link to its evidence never change, and corrections will be new revisions or events. A
   trigger on each table, both calling `campnet_reject_modification()`, rejects `UPDATE` and
   `DELETE` (SQLSTATE `55000`). `posts` has no `updated_at` until a slice makes posts mutable
   (for example a curator-confirmed language).
   - **This guards against bugs; it does not restrict privileges.** The table owner (today the
     application role) can disable triggers, and `TRUNCATE` and
     `session_replication_role = replica` bypass it.
   - **Migrations:** a future migration that has to backfill `raw_records` must disable and
     re-enable the trigger in the same transaction, and say so in its review.
   - **Later hardening:** separate owner and runtime roles, and revoke
     `UPDATE, DELETE, TRUNCATE` on `raw_records` and `posts` from the runtime role.
3. **Post identity and duplicates (D4).** A post is unique by
   `(project_id, source_platform, source_record_id)`.
   - **Duplicates:** a later record with the same key is a `duplicate`. It gets its own raw
     record, and no post is created or changed (`skip_existing`, the only policy in M2).
   - **`content_changed`:** (amended in M2-04a) a duplicate is compared with the fingerprint of
     the raw record that **created the post**, never with the latest duplicate. Posts are
     immutable, so that is the one fixed point: if scrapes 2 and 3 equal each other but differ
     from scrape 1, both are `content_changed = true`.
   - **Rejected records are not an occurrence of their key** (amended in M2-04a). A record
     rejected by the adapter may still carry its `source_record_id`, but it is neither entered
     in the in-batch comparison nor looked up among existing posts. A valid record that follows
     it with the same ID is `accepted` and gets a post.
   - **What is fingerprinted:** it compares an adapter-defined fingerprint of the *normalized
     content*: text, publication time and media references (position, type, source media ID).
     It excludes engagement counts, so a re-scrape with new like counts is not "changed". It
     also excludes **all URLs** (amended in M2-03a): the scraper's photo URLs are signed CDN
     links whose `oh=`/`oe=` (expiry) parameters change between scrapes, so including them
     would mark nearly every re-scraped photo post as changed. Changing an adapter's fingerprint
     definition needs a new adapter version.
   - **Retries:** re-running the same batch is idempotent via `(import_batch_id,
     record_index)`.
   - **Records without a source ID** are rejected (no fingerprint-based deduplication in M2).
4. **Project consistency in the database.** Child rows carry `project_id` and reference their
   parent through a composite FK to the parent's `(id, project_id)`. This covers
   `import_batches` → `data_sources` and `raw_records` → `import_batches`, and (amended in
   M2-03b) `posts`, which reference their raw record through
   `(raw_record_id, project_id, source_record_id)`: the database pins a post's identity to the
   evidence it came from, so a post can't carry another record's ID or point into another
   project. A rejected record may carry the `source_record_id` the adapter read (amended in M2-04a: it is
   kept for the report), and the database would let a post reference such a row; only the import
   service, which creates posts for accepted records alone, prevents it. A rejected record with
   no readable ID (NULL) can never be referenced. Posts carry
   `uq_posts_id_project` for project-scoped children (`post_media`), and processing jobs follow
   later. A row can't point into another project even if service code is wrong.
5. **A data source's `source_platform` and `adapter` are immutable** once it has an import
   batch, because posts copy the platform into their identity key. The data-source service
   enforces this, like the slug rule; there is no DB trigger in M2. Amended in M2-03b: once a
   data source has posts, the database also protects its platform. A post references
   `(data_source_id, project_id, source_platform)`, so the platform of a data source with posts
   can't change, and a post can't carry a platform different from its data source's. Between
   the first import batch and the first post the platform is still protected only by the
   service, and so is the immutability of `adapter` and the rule that the adapter's platform
   matches the data source's.
6. **Import API before authentication (D1).** The M2 ingestion routes are mounted only when
   `APP_ENV` is `development` or `test`, behind a single `get_current_actor` placeholder that
   M4-02 replaces. In production they don't exist (404). `uploaded_by_user_id` /
   `requested_by_user_id` stay NULL until then. Projects and data sources are created with a
   dev CLI.
7. **Jobs (D6).** A generic `processing_jobs` table tracks import (later media, OCR and export)
   jobs:
   - transitions are guarded and conditional (`queued → running` happens exactly once per
     attempt);
   - the job updates `heartbeat_at` as it works;
   - stale `running` jobs are marked `WORKER_LOST` and re-queued, up to `max_attempts` (3).
8. **Media (D5).** M2 registers media references from records and lets curators attach local
   files.
   - Downloading from source URLs needs its own policy decision first (platform terms, host
     allowlist, SSRF), so it is deferred (M2-08).
   - Media assets are deduplicated by source media ID only, never by file bytes. The same image
     across posts is a research observation.
9. **Author references (D8).** `posts.author_ref` stores the platform author ID as received.
   Pseudonymization is decided for exports (M5), where data leaves the system. The raw payload
   contains the ID anyway.
   - For `apify.facebook_posts` it is `user.id` only, with **no fallback** to `facebookId`
     (amended in M2-03a). The actor's README doesn't define `facebookId`; it may be the scraped
     page rather than the author, and a fallback could attribute a post to the wrong account.
     A missing author gives `author_ref = NULL` and a `missing_author` warning.
10. **`media[].ocrText`** from the Facebook posts scraper is the platform's generated image
    description, not OCR. It is kept as `source_metadata.platform_alt_text` and never treated as
    OCR output (M3).

## Consequences
- Every received record is traceable, including rejected ones, and the original file can be
  re-verified against its hash at any time.
- Re-imports grow `raw_records` (one row per record per batch). That is acceptable at the
  research scale of hundreds to thousands of records per batch.
- **Open (maintainer):** legal or ethical erasure. Removing a person's data will need an
  explicit, audited procedure that is allowed to bypass the append-only trigger. It must cover
  `raw_records`, `posts` (including `posts.source_metadata`, which holds `author_name`,
  `facebook_id` and `page_name` outside the raw payload) and the stored files, which application
  storage never deletes. It has
  to be designed before any shared or deployed instance holds real data (design §5.2, §11.4;
  amended by ADR 0007: until then, the maintainer's local stack is wiped as a whole).
