# M2-04d — Synthetic Apify fixtures and an end-to-end import test

Status: **approved by the maintainer, 2026-11-25** (helper move yes; the in-file duplicate keeps
its changed text). Branch `feat/M2-04d-fixtures`, from
`main` (`0e2ba10`, M2-04c merged).
Part of [M2-implementation.md](M2-implementation.md), step 6. Step 6 was split on 2026-11-25
(maintainer's choice): this slice is the fixture files; M2-04e is the dev services and CLI;
M2-04f is the seeded demo generator. Decided with the maintainer: **no images and no Pillow**
(import ignores media; M2-07b adds both), and **static, committed files**.

## Goal
Give the project realistic export files and prove the whole chain on them for the first time:
file → `iter_records` → adapter → `run_import` → batch results. Until now each layer was tested
with records built in Python. The files are also what CP-1 and later slices can point at.

## Files
- `backend/tests/fixtures/apify/facebook_posts_small.json`: 6 records, a JSON array.
- `backend/tests/fixtures/apify/facebook_posts_small.jsonl`: the same 6 records, one per line.
- `backend/tests/fixtures/apify/facebook_posts_edge_cases.jsonl`: one record per case, below.
- `backend/tests/support/fixtures.py` (new, about 10 lines): `FIXTURES` path and
  `open_fixture(name) -> BinaryIO`.
- `backend/tests/unit/test_apify_fixtures.py` (new): file-level checks and the rule-1 guard,
  no database.
- `backend/tests/integration/test_import_fixtures.py` (new): the end-to-end tests.
- `backend/tests/integration/helpers.py`: **first commit, mechanical move, no renames, no logic
  change** of `Ids`, `Factory`, `_project`, `_another_batch`, `_outcomes`, `_count` and
  `_batch_row` out of `test_import_run.py`, which imports them. The new integration tests need
  the same committed-batch setup; importing from another test module is fragile.
- `docs/plans/ROADMAP.md`, `M2-implementation.md`: the 04d/04e/04f renumbering (done with this
  plan), then the tick.

No application code changes.

## The fixtures (AGENTS.md rule 1)
Every value is invented. Field names come from the adapter's mapping (the actor README); nothing
else is copied from it.
- Page names are `Synthetic Page A`, `Synthetic Page B`.
- Every ID (`postId`, `user.id`, `facebookId`, `media[].id`) is a string of 16 digits starting
  with `9`, except the one deliberate numeric `postId` in the edge-case file.
- Every URL is `https://www.example.com/...`. Photo URLs carry fake `oh=`/`oe=` parameters.
- Texts are fictional, and include the phrase "কাল্পনিক পোস্ট".
- Written once as static files (a throwaway script in the scratchpad produces the exact
  Bangla, ZWJ/ZWNJ and emoji bytes, then the output is reviewed and committed; the script is
  not committed). Raw characters in the file, not escapes, except in the edge-case lines that
  need an escape.

### `facebook_posts_small.*` (6 records)
| # | Case | Issues |
|---|---|---|
| 0 | two photos, the mixed text (combining marks, ZWJ, ZWNJ, emoji, Latin) | none |
| 1 | text only, `media: []` | none |
| 2 | no `text` key, one photo | none |
| 3 | Bangla text with combining marks, no media | none |
| 4 | one `Video` item and one `Photo` in `media` | `unsupported_media_type` |
| 5 | no `user` | `missing_author` |

Expected: 6 accepted, 0 duplicate, 0 rejected, 6 posts,
`issue_counts == {"unsupported_media_type": 1, "missing_author": 1}`.

### `facebook_posts_edge_cases.jsonl` (11 records on 12 lines)
JSONL only: one malformed element would fail a whole JSON array. Escapes are written as the
six-character text `\u0000` / `\ud800`, so no editor can strip them, and the file has no real
NUL byte.

| Index | Line | Case | Outcome | Issue |
|---|---|---|---|---|
| 0 | 1 | valid record | accepted | none |
| 1 | 2 | no `postId` | rejected | `missing_field` |
| 2 | 3 | numeric `postId` | rejected | `invalid_type` |
| 3 | 4 | naive `time`, valid `timestamp` | accepted | `naive_timestamp` |
| 4 | 5 | naive `time`, no `timestamp` | accepted | `naive_timestamp` |
| 5 | 6 | `time` and `timestamp` differ by hours | accepted | `timestamp_mismatch` |
| 6 | 7 | text with `"\u0000"` | rejected | `unsupported_null_character` |
| 7 | 8 | text with `"\ud800"` | rejected | `invalid_unicode` |
| 8 | 9 | a JSON array, not an object | rejected | `not_an_object` |
| 9 | 10 | malformed line | rejected | `invalid_json` |
| – | 11 | blank line | not a record | none |
| 10 | 12 | same `postId` as index 0, changed text | duplicate, `content_changed` true | none |

Expected: 4 accepted, 1 duplicate, 6 rejected, 4 posts, `issue_counts` with `missing_field`,
`invalid_type`, `unsupported_null_character`, `invalid_unicode`, `not_an_object` and
`invalid_json` once each, `naive_timestamp` twice and `timestamp_mismatch` once. The expected
values in the tests are written out by hand from this table, not computed from the output.
Index 3 gets `published_at` from the `timestamp`, index 4 gets none, and record 10 has line number
12 although it is the 11th record.

## Tests

Unit (`test_apify_fixtures.py`, no database):
- **JSON ≡ JSONL:** the small `.json` and `.jsonl` give the same payloads and the same
  `canonical_json_sha256` values, in order. Both pass their pre-pass (`validate_json_array`,
  `count_jsonl_records`) with 6 records; the edge-case file counts 11.
- **Parser-level facts of the edge-case file:** the rejected indexes and codes of the table.
- **Rule-1 guard,** over every string in every fixture payload:
  - every URL's host is exactly `www.example.com`;
  - `postId`, `id`, `facebookId` and `user.id` strings match `^9[0-9]{15}$`;
  - `pageName` and `user.name` start with `Synthetic`;
  - the Bangla marker "কাল্পনিক পোস্ট" appears in the small file's texts;
  - the files contain no raw NUL, and the edge-case file contains the escape text `\u0000` and
    `\ud800`.
- **Bytes survive:** the small file's record 0 text equals `MIXED_TEXT` and still contains ZWJ
  and ZWNJ (the guard against an editor stripping them).

Integration (`test_import_fixtures.py`, `committed_sessionmaker`; negatives assert codes):
- **Small file, JSONL and JSON:** `run_import` on each, in two projects: 6 accepted, the
  `issue_counts` above, 6 posts; the two runs give identical outcomes per record; the stored
  `payload` equals the parsed input; record 0's `posts.text_original` equals `MIXED_TEXT` byte
  for byte; the batch is finalized.
- **Re-import of the small file** (second batch, same data source): every record is a duplicate
  with `content_changed = false`, no new post, and the issues are stored again.
- **Edge-case file:** the outcome of every index and `content_changed` as in the table, the batch
  counts and `issue_counts`, line numbers (record 10 on line 12), `published_at` of records 3
  and 4, and that the two parser-rejected unstorable records have a NULL payload.
- **Resume on a real file:** the small file with `max_records=2` and a failure injected on the
  second chunk, then re-run: the same outcomes as a clean run (04c tested this with built
  records; this repeats it on the file).
- **Mutation check (not a test):** change one expected cell of the edge-case table, and the
  test names the index.

## Out of scope
Media files and images (M2-07), a generator (M2-04f), the CLI and the services (M2-04e), any HTTP
or job layer, and a real or realistic export from the actor (rule 1).

## Size
Fixtures: 3 data files (about 200 lines, mostly pretty-printed JSON). New code: none. Tests:
about 90 lines unit and about 130 lines integration, plus about 60 lines **moved** (not new).
That is about 220 new test lines, under the 400-line rule.

Built: 119 lines of unit tests, 167 of integration tests and 13 of support, about 300 new test
lines (the estimate was 220), 227 lines of fixtures, no change under `backend/app`. The guard
has its own negative test, so there is no manual check.

## Open questions for the maintainer (answered 2026-11-25)
Answers: 1 move the helpers; 2 keep the changed text, no identical duplicate in the file.

1. **The helper move.** *Recommended:* move the seven shared helpers into `helpers.py` in a
   separate first commit (mechanical, like the 04a move), then add the new tests. The
   alternative is a second copy of about 60 lines in the new file.
2. **Edge case 10.** The duplicate in the edge-case file has *changed* text, so it covers
   `content_changed = true` inside one file; `content_changed = false` is covered by the
   re-import test. Is that the split you want, or should the file's duplicate be identical?

## Done when
- `ruff format`, `ruff check`, `mypy` and the full suite pass.
- No file under `backend/app` changed (`git diff --stat -- backend/app` is empty).
- The rule-1 guard fails when a fixture gets a non-`example.com` URL (checked once by hand).
- The roadmap is ticked. Works in the local Docker stack: no code or migration change, the stack
  is healthy.
