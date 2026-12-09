# 8. Media download from source URLs

Date: 2026-12-10
Status: Accepted (maintainer, 2026-12-10)
Amends: ADR 0006 §8 (download is no longer deferred without a policy)
Roadmap: M2-08 (after M2-06, M2-05a, M2-05b, M2-04h, M2-04i, M2-07a) · Findings:
`docs/testing/real-export-findings.md`

## Context
Imports register media references (M2-07a) but never fetch them (ADR 0006 §8). Without the
image bytes nothing can be OCR'd or annotated, and the references do not last: the first real
export (run 1) showed that every photo link is a signed `fbcdn.net` URL whose `oe` parameter
expires **4 d 8 h – 4 d 11 h after the scrape**. Once it expires the image is lost to the dataset
unless the post is scraped again.

Fetching URLs taken from imported data is the risk the design warns about (§11.3): a crafted
record could point the worker at internal services (SSRF), and downloaded files are untrusted
input. The design also asks that the research team, not the software, answer for platform terms
and ethics (§11.4, ADR 0007 §8).

## Decision
1. **Responsibility.** Platform terms, lawful basis, ethics approval and consent for each scrape
   are the researcher's responsibility (ADR 0007 §8). The software takes no position on them; it
   only fetches what the import references, under the rules below.
2. **What is downloaded.** Every image a post showed: photos, video thumbnails and link-preview
   images (as mapped by `apify.facebook_posts` v2, M2-04i). A missing thumbnail or preview is
   recorded, not an error. Video files are out of scope (a later slice after M2-08).
3. **When.** A media download job is enqueued automatically when an import batch completes.
   Downloads run **soonest `oe` expiry first** (the `oe` parameter read as a hexadecimal Unix
   time; links without one go last). A dev CLI command re-runs downloads for `pending` and
   `failed` media of a project or batch.
4. **Where.** The download job and CLI run only when `APP_ENV` is `development` or `test`, like
   the M2 import API (ADR 0006 §6). Revisit with authentication (M4) and the erasure procedure.
5. **URLs are used exactly as given.** Signed URLs (`oh`, `oe`, `_nc_*`) are never rebuilt,
   cleaned or re-encoded.
6. **Host allowlist, fixed in code per adapter.** For `apify.facebook_posts`: scheme `https`,
   port 443 (or none), host equal to `fbcdn.net` or ending in `.fbcdn.net`, no user info in the
   URL. The allowlist is not configurable by environment variable, so configuration cannot widen
   it; changing it is a code change with review. A URL outside it is never fetched.
7. **SSRF protection.**
   - The worker resolves the host itself and refuses the attempt if **any** resolved address is
     loopback, private, link-local, multicast, unspecified, reserved, carrier-grade NAT or
     otherwise not globally routable (IPv4 and IPv6, including IPv4-mapped IPv6).
   - It connects to the address it checked (no second lookup, so DNS rebinding cannot swap it),
     with TLS verification and SNI for the original host name.
   - **Redirects are refused**: a 3xx answer fails the attempt (`redirect_not_allowed`). Relaxed
     only if real runs show `fbcdn.net` redirects, by amending this ADR.
   - No proxy from the environment, no cookies, no authentication headers.
8. **Honest client.** Requests identify as `CampNetWorkbench/<version>`. The client does not
   pretend to be a browser and does not try to get around blocking or rate limits; a refusal is
   recorded as a failure.
9. **Downloaded files are untrusted.**
   - Size cap of 25 MiB, enforced while streaming (the `Content-Length` header is not trusted);
     connect and total timeouts.
   - Allowed formats: JPEG, PNG, WebP and GIF, recognised from the file's own bytes, never from
     `Content-Type` or the URL.
   - The image is decoded (Pillow, decompression-bomb limit on) to verify it and read its real
     width and height.
   - The bytes are stored **exactly as received** (no re-encoding, no metadata stripping) under
     an internal storage key (`media/<32 hex>`), with their SHA-256.
10. **Politeness and retries.** At most 2 requests in flight per host. Timeouts, connection
    errors, 5xx and 429 are retried with backoff (honouring `Retry-After` within limits), but
    never after the link's `oe` time. 403, 404 and 410 are not retried. A link already expired
    when the job reaches it is not fetched.
11. **Status and provenance.**
    - `media_assets.file_status` becomes `pending → stored | failed | skipped`; `failed` and
      `skipped` carry a reason code (for example `link_expired`, `host_not_allowed`,
      `address_not_allowed`, `redirect_not_allowed`, `http_status`, `too_large`,
      `unsupported_format`, `decode_failed`).
    - Every attempt is kept in an append-only `media_download_attempts` table: asset, the URL
      used and the `raw_records` row it came from, start and end times, HTTP status, outcome
      code and bytes received. Like other append-only tables it is guarded by
      `campnet_reject_modification()`.
12. **Fresh URLs from later imports.** A duplicate record from a later scrape (its own
    `raw_records` row, ADR 0006 §3) may carry a fresh signed URL for a media item already
    registered by source media ID. A `pending` or `failed` asset may be downloaded from that
    fresh URL; the attempt records which raw record the URL came from.
    `media_assets.source_url` keeps the URL of the import that registered the asset. A `stored`
    asset is never downloaded again.
13. **Tests make no network calls.** Unit and integration tests use a fake transport and an
    injected address resolver with synthetic URLs. Checks against real exports run only in the
    maintainer's local stack and print aggregates only (ADR 0007 §6): counts by outcome code,
    sizes and formats, never URLs or file contents.

## Consequences
- The worker needs outbound HTTPS in the local stack, and the backend gains an HTTP client and
  Pillow as dependencies (Pillow is also needed by M2-07b).
- An import should follow a scrape within days; the job's expiry ordering only helps if it runs.
- Images can still be lost (expiry, CDN refusals); each loss is visible per asset with a reason
  and the full attempt history, and a re-scrape can recover it (§12).
- Media stored from real data falls under ADR 0007: never in git, and removed only by wiping the
  local media volume until the erasure procedure exists.
- Revisit before any shared or deployed instance downloads media, when another platform or
  adapter is added (its own allowlist), or if real runs show redirects or other CDN hosts.
