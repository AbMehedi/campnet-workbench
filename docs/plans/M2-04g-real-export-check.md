# M2-04g — Real-export check (aggregates only)
Roadmap: M2-04g · Status: done (approved by the maintainer, 2026-12-10; skims each report before pasting) · Date: 2026-12-10

Branch `feat/M2-04g-real-export-check`, from `main` (`82b7655`). Follows ADR 0007 (real data in
local development, never in git; agents see aggregates only). Comes before M2-04f.

## Goal
The maintainer runs one local command on a real Apify export and learns, without any post,
name, ID or URL being printed: whether `apify.facebook_posts` v1 fits it, which fields we ignore,
how many posts repeat, and how long the image links that M2-08 will download stay valid. The
output is meant to be pasted into a chat; the maintainer skims it once before pasting.

```sh
cd backend
uv run python -m app.devtools.check_export ../var/real/<file>.json [--format json|jsonl]
    [--scraped-at 2026-12-10T09:00Z]
```

## Scope
- In: `backend/app/devtools/check_export.py`, a read-only pass over one JSON or JSONL file with
  the existing parser and adapter, printing a fixed-shape text report.
- Out: the database, settings, logging and Docker (none are touched); any network request;
  CSV/Excel; adapter changes; publication dates (see decision 5); the demo generator (M2-04f).

## Decisions (agreed with the maintainer, 2026-12-10, plus the advisor review)
1. A separate module, `python -m app.devtools.check_export`, not a CLI subcommand: no settings or
   database, so it runs anywhere with `uv`. It configures no logging (ADR 0007 §5).
2. Link lifetimes are measured from a reference time: the file's modification time by default,
   `--scraped-at` (ISO 8601 with an offset or `Z`) to override. The report labels which one was
   used (`file mtime` or `--scraped-at`), never the time itself. Copying a file (`cp`, `rsync`
   without `-t`) resets its modification time, which makes lifetimes look shorter. Time left from
   now is shown too.
3. JSON and JSONL only, chosen by extension (`.json`, `.jsonl`); `--format` overrides it.
4. **Bounded names.** Every printed name (key, `__typename`, query parameter, host) is either from
   a fixed allowlist or identifier-shaped (`[A-Za-z_][A-Za-z0-9_]{0,31}`), and at most 40
   distinct names are printed per place; everything else is counted under `<other>`.
5. **No publication dates.** Monthly counts would show the collection window and event focus,
   and the goal doesn't need them. Missing dates already show as `missing_timestamp`.
6. **Nothing but counts on failure.** Any unexpected exception prints
   `campnet: unexpected error: <ExceptionType>` and exits 3; never the message, `repr` or a
   traceback (an adapter bug on real content could put post text into them).

## Design

### Reading
- Two passes, as an import does: the pre-pass (`validate_json_array` or `count_jsonl_records`)
  over the opened file, then `seek(0)` and `iter_records`. Both decode every record, so a
  100,000-record file takes about twice as long as one pass; that is fine.
- `ImportFileError` → `file error: <CODE>`, exit 1. In a JSON array a grammar error fails the
  whole file here; per-record parser rejections are mostly a JSONL matter. An unopenable file →
  `campnet: cannot read the file`, exit 1 (no path, no `OSError` text). Usage → argparse, exit 2.
  Unexpected → decision 6, exit 3.
- Each `ParsedRecord` with an `issue` is a parser rejection. Every other payload goes through
  `get_adapter("apify.facebook_posts").normalize(payload)`.
- Memory: counters only, plus a set of `source_record_id` values for duplicates (bounded by
  `MAX_RECORDS_PER_IMPORT`, never printed).

### The report (stdout, fixed order)
1. **File:** format; records; reference used for lifetimes (`file mtime` or `--scraped-at`).
2. **Parser:** rejected records by issue code.
3. **Adapter:** accepted, rejected, accepted with warnings; a table of
   `severity code field-path count`, list indexes collapsed (`media[3].id` → `media[].id`). Field
   paths come from the adapter, which only builds them from its own field names.
4. **Duplicates** (what an import would skip): accepted records whose `source_record_id` was
   already seen in this file, and how many of those have a different `content_sha256`.
5. **Field inventory** for the top level, `user`, `media[]` and `media[].photo_image`: key, how
   many records or items have it, JSON types seen, `known`/`unknown` to the adapter (decision 4
   applies). The known list lives in `check_export.py`, built from the adapter's constants
   (`_ENGAGEMENT_KEYS`, `_REACTION_COUNT`, `_METADATA_KEYS`) plus the literal keys it reads; a
   test fails if the adapter reads a key the list lacks.
6. **Media**, counted from the adapter's result, so a rejected record's media are not counted:
   images per post (0, 1, 2, 3, 4–9, 10+); raw `__typename` counts from an allowlist (`Photo`,
   `Video`, `Album`; others are `<other>`); how many refs have an ID, a URL and both dimensions.
7. **Link lifetime**, on `MediaRef.source_url` only, the one URL per image that M2-08 will
   download (the adapter picks `photo_image.uri`, else `thumbnail`):
   - with `oe`, without, unparseable (`oe` must be 1–16 hex digits, appear once, and fall before
     2100-01-01 like the adapter's `LATEST_EXCLUSIVE`);
   - shortest, median and longest lifetime from the reference, and how many had already expired;
     the same from now. Kept as an hour-bucket `Counter`, printed in whole hours.
8. **Media URL shape** (same URLs): hosts by an allowlist of registrable domains (`fbcdn.net`,
   `fbsbx.com`, `facebook.com`); everything else is `<other-host>`, an IP address `<ip>`. Query
   parameter names (decision 4) with counts. Never a full host, path or value.

Nothing else is printed: no text, names, IDs, URLs, file paths or record positions.

### Files
- `backend/app/devtools/__init__.py`, `backend/app/devtools/check_export.py` (about 250 lines).
- `backend/tests/unit/test_check_export.py` (about 250 lines). Over the ~400 guideline in total;
  if the module grows past 300, the field inventory (§5) moves to a follow-up slice.
- `docs/plans/ROADMAP.md`: add and tick M2-04g. `docs/plans/M2-04e2-dev-cli.md`: the Outcome's
  manual check is done (maintainer, 2026-12-09).

No migration, no model change, no new dependency.

## Tests (unit, no database; synthetic data only; stdout **and** stderr checked)
- **No leak (the main test):** synthetic records whose every string, unknown key's value, user
  name, ID, URL subdomain, path and query value are distinctive sentinels (`Zq7…`); a
  non-identifier key; a 33-character identifier key; 41 distinct identifier keys (cap); a
  sentinel `__typename`; a sentinel in a `thumbnail` that fails URL validation; a media host
  outside the allowlist; a sentinel in the file name. No sentinel appears in stdout or stderr.
- **Unexpected error:** the adapter monkeypatched to raise `ValueError("Zq7…")` → exit 3, the
  fixed line, no sentinel anywhere.
- Counts on the committed fixtures: `facebook_posts_small.jsonl` and `.json` give the same report
  except the format line; `facebook_posts_edge_cases.jsonl` gives the codes and paths M2-04d
  expects, including its duplicate `postId`.
- File errors: empty file, a JSON file that is not an array, more than `MAX_RECORDS_PER_IMPORT`
  records → `file error: <CODE>`, exit 1; a missing file → exit 1 with the fixed line.
- Lifetimes: `oe` at reference + 2 h, + 3 days, + 10 days, one already expired, one missing, one
  `zz`, one `ffffffffffffffff`, one URL with `oe` twice → counts and min/median/max.
- `--scraped-at` overrides the file's modification time (set with `os.utime`); a bad value is a
  usage error (2). `--format` overrides the extension; an unknown extension without it is 2.
- Duplicates: the same `postId` twice with the same and with different text.
- A record rejected for `postId` with media contributes no media counts.
- Known keys: a payload with every known key marks none as unknown; a `reactionWowCount` key is
  known.
- Host buckets: `scontent.xx-1.fna.fbcdn.net` → `fbcdn.net`, `127.0.0.1` → `<ip>`,
  `cdn.example.org` → `<other-host>`.
- Bangla text with combining marks, ZWJ/ZWNJ and emoji parses and never appears in the output.
- Importing the module in a subprocess with no `.env` and no `DATABASE_URL` works.

## Risks / open questions
- `oe` as hex Unix seconds is what the parameter looks like in public examples; the first real
  run shows whether that holds (unparseable values are counted).
- An identifier-shaped key that is itself data (an object keyed by user handles) could still be
  printed, up to the cap. The inventory covers only four fixed places, where Apify uses field
  names, and the maintainer skims the report before pasting.

## Outcome (2026-12-10)
- Built as planned: `app/devtools/check_export.py` (397 lines) and 26 unit tests (374 lines).
  **Kept whole although over the 300-line split point:** the advisor's diff review found that
  removing the field inventory saves only about 65 lines (the module would still be over 300,
  and `Names` is shared with the query-parameter counts), and the inventory answers "which fields
  do we ignore", which is part of the goal.
- Advisor diff review: approve, no must-fix. Applied:
  - argparse no longer echoes paths or values: any usage error prints usage and one fixed line;
  - fixed row order for images per post and media references (zeros included);
  - a `<missing>` `__typename` bucket, and the header says typename counts come from raw items,
    before the adapter skips any (so they can differ from the reference counts);
  - `file error:` goes to stderr like the other failure lines;
  - the leak test also covers parser-rejected lines; a report-body test covers the buckets,
    typenames, references, known/unknown rows and the 40-name cap for `user` and parameters;
  - the known-key guard records `in` as well as `get`/`[]`.
  Left: `oe_expiry`'s `"bad"` sentinel (style only). The median of an even count is the upper
  middle value.
- Mutation checks: loosening the name pattern, removing host bucketing, or using the plain
  argparse parser each fail tests.
- Runs on the maintainer's machine with `uv` (checked on the synthetic fixtures). Checks: ruff,
  mypy and the full suite in the test container (see the commit).
