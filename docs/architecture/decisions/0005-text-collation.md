# 5. Text collation: byte order for identifiers

Date: 2026-11-24
Status: Accepted
Roadmap: M2-00 · Plan: `docs/plans/M2-implementation.md`

## Context
M2 adds text columns that are compared, indexed and enforced as unique: source record IDs,
platform and adapter identifiers, storage keys and SHA-256 hashes. The local Compose database
(PostgreSQL 18.7, observed 2026-11-24) uses the libc provider:

```
 datname | datcollate | datctype   | datlocprovider | datcollversion
 campnet | en_US.utf8 | en_US.utf8 | c              | 2.41
```

Under a deterministic collation such as this one, equality and uniqueness are already
byte-wise, so collation doesn't change *which* values count as duplicates. It does change:
- **sort order**: `en_US` ignores punctuation and case at the first level, so identifier order
  is surprising and differs between machines;
- **index stability**: a btree index on a libc-collated text column depends on glibc's sort
  rules. When an OS upgrade changes those rules, the index can silently go out of order, and a
  unique index can then miss duplicates.

Bangla-aware sorting for people (names, text) is a separate question, and no UI needs it yet.

## Decision
- **Identifier and key columns use `COLLATE "C"`** (byte order). That covers source and media
  IDs, platform and adapter identifiers, storage keys, hashes and author refs. Models declare it
  with `String(n, collation="C")` / `CHAR(64, collation="C")`, and migrations match.
- **Human-text columns keep the database default**: names, descriptions and post text.
- **Linguistic (Bangla-aware) sorting** will use an explicit ICU collation in the query
  (`ORDER BY name COLLATE "bn-x-icu"`) when a UI needs it (M4+), not a database default.
- **The database default stays as it is.** No volume rebuild.
- **Existing columns are unchanged:** `projects.slug` (ASCII only) and `lower(users.email)`.
  Their indexes are on the libc collation.

## Consequences
- Key comparisons, uniqueness and ordering are identical on every machine and immune to glibc
  upgrades.
- Integration tests assert `information_schema.columns.collation_name = 'C'` for the key
  columns. The migration drift test covers model/migration agreement.
- **Operations:** after an OS or glibc upgrade of the database host, compare
  `pg_database.datcollversion` with the library version (PostgreSQL warns on a mismatch), then
  `REINDEX` the indexes on libc-collated text (today: `uq_projects_slug`,
  `uq_users_email_lower`, `uq_data_sources_project_name`) and run
  `ALTER DATABASE … REFRESH COLLATION VERSION`.
