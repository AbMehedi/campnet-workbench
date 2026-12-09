# CampNet Data Workbench

An open-source, reproducible platform for ingesting, processing, annotating, reviewing, and
exporting multimodal research datasets, with local and cloud deployment options.

> **Status:** Milestone 1 scaffold (backend foundation). Most features in the design are not
> implemented yet. The full design document is kept privately by the maintainers
> (`docs/private/DEVELOPER_DOCUMENTATION.md`, git-ignored); public decisions are recorded as ADRs
> in `docs/architecture/decisions/`.

**Open-source the infrastructure. Protect the research data. Make the methodology reproducible.**
Never commit real research data, media, annotations, or credentials to this repository.

## Stack

| Part      | Tech                                                    |
|-----------|---------------------------------------------------------|
| API       | Python 3.14, FastAPI, Pydantic, SQLAlchemy 2, Alembic   |
| Worker    | RQ on Redis — `backend/app/worker.py`, shares the backend image |
| Database  | PostgreSQL                                              |
| Frontend  | React + TypeScript (Vite)                               |
| Dev stack | Docker Compose                                          |

## Quick start (Docker)

```sh
cp .env.example .env          # then set APP_SECRET_KEY and POSTGRES_PASSWORD
docker compose up --build -d
docker compose exec backend alembic upgrade head
docker compose ps
```

- API: http://localhost:8000/api/v1/health/ready (docs at `/api/docs`)
- The `change-me` placeholders in `.env.example` work only with `APP_ENV=development` (or
  `test`). With any other `APP_ENV`, the API, worker and Alembic refuse to start until
  `APP_SECRET_KEY` is a real key of at least 32 characters and the database password isn't a
  placeholder ([ADR 0004](docs/architecture/decisions/0004-production-configuration-guard.md)).
  Generate a key with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
- Frontend: http://localhost:5173

Create a project and a data source (development and test only: the commands are refused when
`APP_ENV=production`; there is no authentication yet). Each command prints the new ID and
nothing else on stdout:

```sh
docker compose exec backend python -m app.cli create-project --slug demo --name "Synthetic demo" --language bn
docker compose exec backend python -m app.cli create-data-source --project demo --name "Synthetic source" --adapter apify.facebook_posts
```

A value that starts with `-` must be written `--name=-x`. Exit codes: 0 success, 1 refused, 2 usage
error, 3 unexpected error.

Stop with `docker compose down`. Avoid `down -v` unless you mean to delete the local database
and media volumes.

## Running without Docker

Requires [uv](https://docs.astral.sh/uv/) and Node.js 24+. Postgres and Redis must be running
(e.g. `docker compose up -d db redis`).

```sh
# backend
cd backend
uv sync
uv run uvicorn app.main:app --reload
uv run python -m app.worker          # in another terminal

# frontend
cd frontend
npm install
npm run dev
```

## Checks

```sh
cd backend && uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run pytest
cd frontend && npm run lint && npm run build
```

## Layout

```
backend/     FastAPI app (app/), Alembic migrations, tests
             └─ app/worker.py   background worker (RQ), run with `python -m app.worker`
frontend/    React + TypeScript UI
configs/     Language packs and example configuration
docs/        Design documentation and architecture decision records (ADRs)
```

Modules are added as their milestone is implemented rather than created up front.

## License

Not yet chosen (see ADR backlog in `docs/architecture/decisions/`). Until a license is added,
no reuse rights are granted.
