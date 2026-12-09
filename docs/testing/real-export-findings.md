# Real-export findings (aggregates only)

Results of `app.devtools.check_export` (M2-04g) on real Apify exports, under ADR 0007: counts and
field names only, skimmed by the maintainer before sharing. No values, URLs, names or dates.
Each run lists what is needed to repeat it.

## How to repeat a run
1. Export the Apify dataset as JSON or JSONL and keep the scrape time (Apify's dataset file name
   carries it in UTC).
2. `mkdir -p var/real && cp -p <export> var/real/` (`-p` keeps the file time; `var/` is
   git-ignored).
3. `cd backend && uv run python -m app.devtools.check_export ../var/real/<export>
   --scraped-at <scrape time, UTC, e.g. 2026-12-09T19:11:28Z>`
4. Skim the report, then record the aggregates here with the commit the tool ran at.

## Run 1 — 2026-12-10
Tool at commit `46a45ab` · actor: Apify Facebook posts scraper · format JSON · 40 posts ·
lifetimes from `--scraped-at`.

| Check | Result |
|---|---|
| Parser rejections | none |
| Adapter `apify.facebook_posts` v1 | 40 accepted, 0 rejected; 22 with warnings, all `unsupported_media_type` (23 media items) |
| Duplicates in the file | 0 |
| Media items by `__typename` | Photo 18 · Video 9 · other 13 · missing 1 |
| Posts with a registered image | 18 of 40 (each has 1); 22 have none |
| Photo references | 18, all with ID, URL and both dimensions |
| Image link lifetime (`oe`) | 18 of 18 have it; **4 d 8 h – 4 d 11 h after the scrape** (median 4 d 10 h), none expired |
| Link host | `fbcdn.net` 18 of 18 |
| Link query parameters | `oe`, `oh`, `ccb`, `cstp`, `ctp`, `stp` and nine `_nc_*`, each on all 18 |

Unknown fields (kept in `raw_records.payload` only):
- top level: `collaborators`, `feedbackId`, `isVideo`, `liveViewerCount`, `pageAdLibrary`,
  `paidPartnership`, `previewDescription`, `previewSource`, `previewTarget`, `previewTitle`,
  `textReferences`, `topComments` (third-party comments), `videoPostViewCount`;
- `user`: `profilePic`, `profileUrl`;
- `media[]`: video fields (`thumbnailImage`, `videoId`, `playable_duration_in_ms`, …) and
  link-preview images (`large_share_image`, 13); more than 40 distinct keys, so the rest were
  counted together.

### What follows from it (maintainer decisions, 2026-12-10)
1. **Signed image links live about 4½ days** from the scrape. M2-08 downloads must start right
   after import, soonest expiry first, and an import should follow a scrape within days.
2. **URLs are used exactly as given:** they are signed (`oh`, `_nc_*`), so never rebuilt or
   cleaned. All hosts were `fbcdn.net`, which supports a CDN host allowlist.
3. **Reproducibility: keep every image a post showed.** Besides photos, video thumbnails (9) and
   link-preview images (13) are registered and downloaded. This changes the media mapping and the
   content fingerprint, so it needs `apify.facebook_posts` **v2** (ADR 0006: v1 semantics never
   change), before M2-07a registers media. The 13 `<other>` types must be named first: a second
   run with the `__typename` allowlist extended (they are GraphQL type names, not content).
   **Thumbnails are optional:** not every video or preview has one, so a missing thumbnail is
   recorded, not an error. **Video files themselves are future scope** (larger, only linked);
   they get their own slice after M2-08.
4. Unknown fields stay raw-only for now; `paidPartnership`, `pageAdLibrary` and `topComments`
   (third-party personal data) are decided with the codebook.
