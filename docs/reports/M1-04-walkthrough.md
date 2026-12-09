# M1-04 walkthrough: users, projects and project memberships

**Audience:** developers new to the CampNet Workbench backend
**Branch:** `feat/M1-04-users-projects-memberships` · **Plan:** [0003](../plans/0003-users-projects-memberships.md)
**Status:** code complete and tests green. Waiting on maintainer code review and the Docker
smoke check. Not merged, not pushed.

---

## 1. The short version

We added the first three database tables:

| Table | What it holds |
|---|---|
| `users` | A person: email, display name, active/disabled |
| `projects` | A research workspace: slug, name, language, timezone, active/archived |
| `project_memberships` | "User X has role Y in project Z", with grant and revoke times |

There is no API, no login and no UI yet. That's deliberate: this slice only lays the
foundation. Every later feature (imports, OCR, annotation, review, export) belongs to a
project, and every permission check asks "what roles does this user have in this project?".
Those questions need these tables first.

## 2. Why the database does the enforcing

The project rule is: *the server is the authority, and raw research history is never
silently rewritten.* We push as many rules as possible into **PostgreSQL constraints**, not
just Python code, because:

- Every write path is covered: the API, a worker job, a seed script, or someone running SQL by
  hand.
- A bug in one service can't create bad data the rest of the system has to tolerate.
- The tests can prove each rule with a real database error.

So when you read the models, most of the interesting lines are `CheckConstraint`, `Index` and
`ForeignKey` declarations.

## 3. Design decisions and the reasons for them

### 3.1 One row per role, no hierarchy
A person can be both `annotator` and `reviewer` in the same project. That's stored as **two
rows**, not one row with a list. Roles are `admin`, `curator`, `annotator`, `reviewer` and
`adjudicator`.

> Project `admin` does **not** automatically get annotation rights. This is *least
> privilege*: administering a project and producing research judgements are separate powers.
> Later permission code must check for the exact role.

### 3.2 Revoking keeps history ("soft revoke")
Revoking a role sets `revoked_at`; the row is never deleted. Research reproducibility needs
answers like "was this person a reviewer when they accepted that annotation?".

To still prevent duplicate *active* grants, we use a **partial unique index**:

```sql
CREATE UNIQUE INDEX uq_project_memberships_active_role
  ON project_memberships (project_id, user_id, role)
  WHERE revoked_at IS NULL;
```

Read it as: "among rows that aren't revoked, (project, user, role) must be unique". Revoked
rows don't count, so you can revoke a role and grant it again later, and both rows remain.

### 3.3 No hard deletes of users or projects
Users and projects have a `status` column instead (`disabled`, `archived`). The foreign keys
use `ON DELETE RESTRICT`, so PostgreSQL refuses to delete a user or project that still has
memberships.

**Gotcha we hit:** Postgres reports this with SQLSTATE `23001` (restrict_violation), not
`23503` (foreign_key_violation) as you might guess. The tests assert the real code.

### 3.4 Enumerated values are text with CHECK constraints, not Postgres ENUMs
Native Postgres ENUM types are awkward to change in migrations. A `varchar` with a
`CHECK (role IN (...))` is easy to evolve.

In the **models**, the CHECK is built from the Python `StrEnum` (`one_of("role", ProjectRole)`
in `mixins.py`), so the model has a single source of truth.

In the **migration**, the values are written out **as literals**, and the migration imports
nothing from `app`. If the migration imported `ProjectRole`, adding a role to the enum would
silently change what this *old* migration creates. Fresh test databases would get the new
CHECK, while existing databases would keep the old one. **Rule: migrations are frozen
history. Changing allowed values means writing a new migration.**

### 3.5 Other column choices

| Choice | Why |
|---|---|
| UUIDv7 primary keys (`uuid.uuid7()` in Python **and** `uuidv7()` as a server default) | Time-ordered IDs keep B-tree indexes compact. The server default also covers raw-SQL inserts. Needs Python 3.14 and Postgres 18. |
| Unique index on `lower(email)` | `Alice@x.org` and `alice@x.org` are the same person. The database enforces it, so app-side normalisation bugs can't create duplicates. |
| `email !~ '[[:space:]]'` | We first used `email = btrim(email)`, but `btrim` only strips spaces, so a trailing newline got through. A test caught it. |
| Slug `^[a-z0-9]+(-[a-z0-9]+)*$` | URL-safe, ASCII-only (avoids the open Bangla collation question, M2-00). Slugs will be immutable once created (enforced later in a service). |
| `default_language` has **no** DB default | Language is configuration-driven (`configs/languages/`). We don't hard-code Bangla into the schema. |
| `timezone` defaults to `Asia/Dhaka` | Only for display; all timestamps are stored as UTC `timestamptz`. |
| "Not blank" = `col ~ '[^[:space:]]'` | Rejects `""`, spaces, tabs and newlines. |

### 3.6 ORM relationships that refuse to be clever
```python
memberships: Mapped[list[ProjectMembership]] = relationship(
    back_populates="project", lazy="raise", passive_deletes="all"
)
```
- `lazy="raise"`: accessing `project.memberships` without loading it explicitly raises an
  error instead of quietly running one query per row (the "N+1" problem).
- `passive_deletes="all"`: without this, `session.delete(project)` would make SQLAlchemy try
  to set each membership's `project_id` to NULL first. We'd get a NOT NULL error instead of
  the RESTRICT error, and a test could pass for the wrong reason.

## 4. How it's tested

**Unit** (`tests/unit/test_models.py`, no database): the role and status sets are exactly the
agreed values.

**Integration** (`tests/integration/test_identity_models.py`, real Postgres): about 50 cases.
Patterns worth copying:

1. **Every negative test checks *which* rule failed.** The `_expect_violation` helper asserts
   both the SQLSTATE (e.g. `23514` = check violation) and the constraint name. A test that
   only says "some IntegrityError happened" can pass for the wrong reason.
2. **Savepoints.** Each failing statement runs inside `db_session.begin_nested()`, so one test
   can try several bad inserts. The whole test is rolled back at the end anyway, so tests
   never leave data behind.
3. **Drift guard.** Alembic's autogenerate (and our "models match migrations" test) does
   **not** compare CHECK constraints or server defaults. So we have parametrized tests that
   insert *every* enum value. If someone adds a role to the enum without a migration, those
   tests fail.
4. **Unicode round-trip.** Names with Bangla combining marks, ZWJ/ZWNJ, emoji and mixed script
   come back byte-identical. ZWJ/ZWNJ are written as `‍`/`‌` escapes, because
   editors can silently strip invisible characters.
5. **Synthetic data only.** No real names, emails or posts, ever (AGENTS.md rule 1).

Run them:
```sh
cd backend
uv run ruff format . && uv run ruff check . && uv run mypy
uv run pytest -q -m "not integration"   # fast, no services needed
# integration: see tests/integration/README.md for TEST_DATABASE_URL / TEST_REDIS_URL
uv run pytest -q -m integration
```
Current result: **109 passed**, lint and type checks clean.

## 5. How we worked (the process)

1. **Picked the next roadmap item** (M1-04) and agreed scope with the maintainer *before*
   writing a plan.
2. **Wrote the plan** (`docs/plans/0003-…`). An advisor review caught real issues *before any
   code existed*: unnamed CHECK constraints would fail with our naming convention, the
   migration-imports-enum trap, and tests that could pass for the wrong error.
3. **Maintainer decisions** went into the plan: soft revoke, no language default, immutable
   slugs, `Asia/Dhaka`.
4. **Built it tests-first**, generated the migration with Alembic, then **hand-edited it**.
   Never trust autogenerate blindly.
5. **Second advisor review** of the finished diff led to test hardening and "notes for later
   slices".
6. **Maintainer reviews the code before anything is committed or pushed.**

## 6. What's deliberately *not* here

| Not yet | Comes in |
|---|---|
| Passwords, login, sessions, platform "research administrator" flag | M4-01 |
| Permission checks ("can this user see this project?") | M4-02 |
| Grant/revoke API and services | with M4-02 |
| Audit events for role changes, `granted_by` / `revoked_by` | M5-02 |

Rules the future services **must** follow (written in the plan so they aren't lost):
- Set `revoked_at` using database time (`func.now()`), not `datetime.now()`. Clock skew
  between app and DB could trip the "revoked after created" check.
- A membership row may only change once: `revoked_at` goes from NULL to a timestamp. No
  editing roles, no un-revoking. Grant a new row instead.
- `updated_at` is maintained by the ORM; bulk/Core `UPDATE`s must set it explicitly.

## 7. Next goals

1. **Finish M1-04:**
   - Maintainer code review.
   - Docker smoke check: `docker compose up --build -d`, `alembic upgrade head`, run the
     integration tests in the `backend-test` container.
   - Tick the roadmap, then push and open a PR (only with the maintainer's permission).
2. **M1-05: worker health check.** Enqueue a no-op RQ job, report worker status in the
   readiness check, and add `job_id` to worker logs.
3. **M1-06:** refuse to start in production with the default `APP_SECRET_KEY`.
4. **Open questions for the maintainer** (may become ADRs):
   - How do we handle a privacy or legal erasure request when we never hard-delete users?
     Anonymise in place? The current CHECKs constrain what an anonymised row can look like.
     This should be decided before M4-01.
   - Should the role model and soft revoke get an ADR now or at M4-02?

## 8. Files to read, in this order

1. [backend/app/models/mixins.py](../../backend/app/models/mixins.py): shared column helpers
2. [backend/app/models/user.py](../../backend/app/models/user.py)
3. [backend/app/models/project.py](../../backend/app/models/project.py)
4. [backend/migrations/versions/6839508a2a5f_users_projects_memberships.py](../../backend/migrations/versions/6839508a2a5f_users_projects_memberships.py)
5. [backend/tests/integration/test_identity_models.py](../../backend/tests/integration/test_identity_models.py)
6. [docs/plans/0003-users-projects-memberships.md](../plans/0003-users-projects-memberships.md)
