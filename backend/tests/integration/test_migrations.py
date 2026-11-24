"""Migration checks on a fresh database: single head, up/down/up, no model drift."""

from collections.abc import Callable

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from psycopg import errors as pg_errors
from sqlalchemy import create_engine, inspect, pool, text
from sqlalchemy.exc import DBAPIError

from app.models import Base
from tests.support.alembic import alembic_config


def test_migrations_round_trip_and_match_models(make_database: Callable[[], str]) -> None:
    url = make_database()
    cfg = alembic_config(url)
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    has_revisions = any(True for _ in script.walk_revisions())
    assert len(heads) == (1 if has_revisions else 0), f"expected a single head, got {heads}"

    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        # A complete downgrade leaves nothing behind but Alembic's own table.
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) <= {"alembic_version"}
            user_enums = conn.execute(
                text(
                    "SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE t.typtype = 'e' AND n.nspname = 'public'"
                )
            ).scalar_one()
            assert user_enums == 0
        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            # Same comparison options as migrations/env.py.
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            assert set(context.get_current_heads()) == set(heads)
            # Every model change needs a migration (AGENTS.md).
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


def test_downgrading_posts_keeps_raw_records_append_only(make_database: Callable[[], str]) -> None:
    """The posts migration must not drop the trigger function that raw_records still uses."""
    url = make_database()
    cfg = alembic_config(url)
    engine = create_engine(url, poolclass=pool.NullPool)
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "3b14d2b19efc")  # fixed revision: later migrations can't break this
        with engine.begin() as conn:
            assert "posts" not in inspect(conn).get_table_names()
            constraints = set(
                conn.execute(text("SELECT conname FROM pg_constraint")).scalars().all()
            )
            assert "uq_data_sources_id_project_platform" not in constraints
            assert "uq_raw_records_id_project_source_id" not in constraints
            assert "uq_raw_records_id_project" in constraints
            assert (
                conn.execute(
                    text(
                        "SELECT count(*) FROM pg_proc WHERE proname = 'campnet_reject_modification'"
                    )
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM pg_trigger WHERE tgname = 'raw_records_append_only'")
                ).scalar_one()
                == 1
            )
            # A row trigger does not fire on an UPDATE that matches no rows, so insert one first.
            project = conn.execute(
                text(
                    "INSERT INTO projects (slug, name, default_language) "
                    "VALUES ('downgrade-check', 'Synthetic', 'bn') RETURNING id"
                )
            ).scalar_one()
            source = conn.execute(
                text(
                    "INSERT INTO data_sources (project_id, name, source_platform, adapter) "
                    "VALUES (:p, 'Synthetic source', 'facebook', 'apify.facebook_posts') "
                    "RETURNING id"
                ),
                {"p": project},
            ).scalar_one()
            batch = conn.execute(
                text(
                    "INSERT INTO import_batches (project_id, data_source_id, format, adapter, "
                    "adapter_version, app_version, language_tag, file_storage_key, file_sha256, "
                    "file_byte_size) VALUES (:p, :s, 'jsonl', 'apify.facebook_posts', 1, '0.1.0', "
                    "'bn', 'imports/' || md5('k'), repeat('a', 64), 1) RETURNING id"
                ),
                {"p": project, "s": source},
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO raw_records (project_id, import_batch_id, record_index, payload, "
                    "payload_sha256, content_sha256, source_record_id, outcome) "
                    "VALUES (:p, :b, 0, '{}'::jsonb, repeat('a', 64), repeat('b', 64), 'x', "
                    "'accepted')"
                ),
                {"p": project, "b": batch},
            )
        with pytest.raises(DBAPIError) as excinfo:
            with engine.begin() as conn:
                conn.execute(text("UPDATE raw_records SET outcome = 'accepted'"))
        orig = excinfo.value.orig
        assert isinstance(orig, pg_errors.Error)
        assert orig.sqlstate == "55000"
        assert orig.diag.message_primary == "UPDATE on append-only table raw_records"
    finally:
        engine.dispose()
