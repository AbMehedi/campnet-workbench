# 0003 — Users, projects and project memberships
Roadmap: M1-04 · Status: done · Date: 2026-11-24
Branch: `feat/M1-04-users-projects-memberships`

## Goal
The database has the identity and workspace boundary every later slice hangs off: users, research
projects, and project-scoped role assignments, with integrity enforced by PostgreSQL constraints
(design §5.1, §5.2, §5.3, §11.2).

## Scope
- In:
  - SQLAlchemy models `User`, `Project`, `ProjectMembership` + one reviewed Alembic migration
    (the first one).
  - `ProjectRole` enum: `admin`, `curator`, `annotator`, `reviewer`, `adjudicator` (design §1.4).
  - Integration tests for constraints, defaults and Unicode round-trip; unit tests for enums.
- Out (later slices):
  - Password hash / auth columns, platform-level "research administrator" flag, sessions
    (M4-01, needs an ADR).
  - Authorization checks and role matrix (M4-02).
  - API endpoints, services, repositories — nothing calls them yet (AGENTS.md rule 7).
  - Audit events for membership/role changes (M5-02); `granted_by`/`revoked_by` columns.
  - Timezone/language validation against IANA/BCP 47 lists; slug immutability rule (project API).

## Design

Agreed with the maintainer (Phase 0.5):
- **One row per (project, user, role).** A person holding several roles has several rows; no
  implied role hierarchy. Project `admin` does *not* imply annotation permissions (least
  privilege, §11.2).
- **Text + CHECK** for enumerated columns, not native PG enums (easier to evolve).
- **No hard deletes** of users/projects: `status` columns; FKs `ON DELETE RESTRICT`.
- Project `timezone` defaults to `Asia/Dhaka` (display only; all timestamps stored UTC).

Common:
- UUID primary keys: app-side `uuid.uuid7()` (Python 3.14) **and** `server_default uuidv7()`
  (PostgreSQL 18, used in Compose and CI) so raw-SQL inserts are time-ordered too.
- `created_at`/`updated_at` are `timestamptz NOT NULL DEFAULT now()`; `updated_at` is bumped by
  ORM `onupdate` only — Core/bulk updates skip it (a trigger can come later if needed).
- Models in `app/models/{user,project}.py`, shared column helpers in `app/models/mixins.py`,
  all imported in `app/models/__init__.py`. Default `__repr__` only; no email/name in reprs
  (rule 6).
- Relationships `Project.memberships` / `User.memberships` use `lazy="raise"` and
  `passive_deletes="all"`: no accidental N+1 loads, and the ORM never nulls FKs on delete, so
  RESTRICT is what fires.
- Model CHECKs are built from the Python enums; **the migration hardcodes literal values and
  imports nothing from `app`**, so adding a role later requires a new migration instead of
  silently rewriting history.
- Every CHECK has an explicit short name (required by the `ck_%(table_name)s_%(constraint_name)s`
  convention); all names below are under PostgreSQL's 63-char limit.
- "Not blank" means `col ~ '[^[:space:]]'` (rejects tab/newline-only too). NBSP/ZWNJ-only names
  are left to API validation later. Names are stored exactly as given (no normalization).

### `users`
| column | type | notes |
|---|---|---|
| id | uuid PK | |
| email | varchar(320) NOT NULL | unique index `uq_users_email_lower` on `lower(email)`; `ck_users_email_no_whitespace` (`email !~ '[[:space:]]'`); `ck_users_email_has_at` (`position('@' in email) > 1`) |
| display_name | varchar(200) NOT NULL | `ck_users_display_name_not_blank`; Unicode allowed |
| status | varchar(16) NOT NULL default `active` | `ck_users_status` in (`active`, `disabled`) |
| created_at, updated_at | timestamptz | |

### `projects`
| column | type | notes |
|---|---|---|
| id | uuid PK | |
| slug | varchar(63) NOT NULL, `uq_projects_slug` | `ck_projects_slug_format`: `^[a-z0-9]+(-[a-z0-9]+)*$` — ASCII only, so no collation question (M2-00) |
| name | varchar(200) NOT NULL | `ck_projects_name_not_blank`; Unicode allowed |
| description | text NOT NULL default `''` | |
| default_language | varchar(35) NOT NULL | BCP 47 tag; `ck_projects_default_language_not_blank`; **no DB default** — caller supplies it |
| timezone | varchar(64) NOT NULL default `Asia/Dhaka` | IANA name; validated at the API layer later |
| status | varchar(16) NOT NULL default `active` | `ck_projects_status` in (`active`, `archived`) |
| created_at, updated_at | timestamptz | |

### `project_memberships`
| column | type | notes |
|---|---|---|
| id | uuid PK | |
| project_id | uuid NOT NULL FK → projects ON DELETE RESTRICT | |
| user_id | uuid NOT NULL FK → users ON DELETE RESTRICT | index `ix_project_memberships_user_id` |
| role | varchar(16) NOT NULL | `ck_project_memberships_role` in `ProjectRole` values |
| created_at | timestamptz | granted at |
| revoked_at | timestamptz NULL | set on revoke; rows are never deleted |

At most one **active** row per (project_id, user_id, role): partial unique index
`uq_project_memberships_active_role` on (project_id, user_id, role) `WHERE revoked_at IS NULL`
(explicit name; the convention only uses the first column). It serves *active* project-side
lookups only; add a plain `project_id` index when membership history/audit views arrive. `ck_project_memberships_revoked_after_created`
(`revoked_at IS NULL OR revoked_at >= created_at`).

### Migration
`uv run alembic revision --autogenerate -m "users projects memberships"`, then hand-review:
constraint names, server defaults, literal CHECK text, functional index, and a downgrade that
drops in reverse order. The existing migration test checks up/down/up and model drift.

## Tests
- Unit (`tests/unit/test_models.py`): `ProjectRole`/status enum values are exactly the agreed
  set.
- Integration (`tests/integration/test_identity_models.py`, uses `db_session`):
  - Every negative case runs inside `db_session.begin_nested()` and asserts the SQLSTATE
    (`23505` unique, `23514` check, `23001` restrict) **and** `exc.orig.diag.constraint_name`, so a
    test can't pass on the wrong error.
  - Parametrized: every `ProjectRole`, user status and project status value inserts
    successfully. This is the guard against enum/CHECK drift, which autogenerate doesn't compare.
  - Defaults applied (`active`, `Asia/Dhaka`, tz-aware timestamps); missing `default_language`
    rejected (NOT NULL); a raw-SQL insert gets a
    server-generated v7 UUID; `updated_at` advances on an ORM update.
  - Email uniqueness is case-insensitive (`A@x.org` vs `a@x.org`); whitespace-containing and `@`-less
    emails rejected.
  - Slug: rejects uppercase, spaces, leading/trailing/double `-`, Bangla, empty, 64 chars;
    accepts `camp-net-2026`.
  - Blank `display_name`/`name` (spaces, tab, newline) rejected; unknown status/role rejected.
  - The same user may hold `annotator` and `reviewer` in one project; a duplicate active triple
    is rejected; after revoking, the same role can be granted again (history kept);
    `revoked_at` before `created_at` rejected.
  - Deleting a user or project that still has memberships fails with the FK RESTRICT error.
  - Unicode round-trip of `display_name`/`name`/`description` with Bangla combining marks,
    ZWJ/ZWNJ, emoji and mixed script is byte-identical (synthetic strings only).
  - `test_migrations.py` (existing) checks round-trip and drift. Verified: Alembic 1.20 detects
    a missing `uq_users_email_lower` expression index and the partial unique index, and reports
    no spurious diff when they exist. It does **not** compare CHECK constraints or server
    defaults, hence the parametrized enum tests above.
- Research-specific checks (§10.2): #7 (cross-project access) needs authorization → M4-02; this
  slice only provides the schema it relies on.

## Decisions (maintainer, 2026-11-24)
1. **Membership history:** soft revoke — `revoked_at` + partial unique index; memberships are
   never deleted. `granted_by`/`revoked_by` come with auth (M4-01/M5-02).
2. **Slug immutability:** slugs are immutable once created; enforced by the project service when
   it exists.
3. **`default_language`:** no DB default; `NOT NULL`, supplied by the caller (settings/language
   pack later).
4. **Research administrator:** platform-level flag in M4-01, separate from project `admin`.

## Notes for later slices (from diff review)
- The revoke service must set `revoked_at` from DB time (`func.now()`), not `datetime.now()`,
  or app/DB clock skew can trip `ck_project_memberships_revoked_after_created`.
- Memberships are append-only by convention only. The M4-02 service must allow nothing but a
  one-time `revoked_at` NULL → timestamp change (or a trigger enforces it later).
- `updated_at` is ORM-maintained; Core/bulk updates must set it explicitly.

## Risks
- `lower()` in PostgreSQL is collation-dependent for non-ASCII emails; acceptable for uniqueness
  (DB is the single authority). Revisit with the M2-00 collation ADR if needed.

## Outcome
- Added `User`, `Project`, `ProjectMembership` models, `ProjectRole`/status enums and the first
  migration (`6839508a2a5f`), matching the design above with two build-time adjustments: the
  email whitespace CHECK is `email !~ '[[:space:]]'` (`btrim` missed newlines), and `ON DELETE
  RESTRICT` reports SQLSTATE `23001`, which the tests assert.
- Tests: 3 unit, ~50 integration (constraints, defaults, revoke/re-grant, RESTRICT, Unicode).
- Deferred: auth columns (M4-01); revoke/grant services and append-only enforcement (M4-02);
  audit events (M5-02); erasure/anonymisation process (open question, see below).
- Docker check (2026-11-24): migration applied in the backend container, `alembic check`
  clean, 58 integration tests passed in `backend-test`; dev DB downgraded back to base after.
- Open maintainer questions: (1) privacy/legal erasure by in-place anonymisation needs an ADR
  before M4-01; (2) ADR for the role model + soft revoke now, or at M4-02.
