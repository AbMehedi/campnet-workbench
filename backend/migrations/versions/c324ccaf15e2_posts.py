"""posts (plan M2-implementation step 4b, roadmap M2-03b)

CHECK values are literals on purpose: never import app enums into migrations. Identifier columns
use COLLATE "C" (ADR 0005). posts is append-only like raw_records: a trigger rejects UPDATE and
DELETE (AGENTS.md rule 4, ADR 0006), reusing campnet_reject_modification() from 3b14d2b19efc,
which owns that function and is not dropped here.

Also adds the two unique constraints the posts foreign keys point at, and replaces
uq_raw_records_id_project (no consumer once posts use the three-column key) with
uq_raw_records_id_project_source_id. Adding or dropping a constraint does not fire the row
trigger and modifies no row.

Revision ID: c324ccaf15e2
Revises: 3b14d2b19efc
Create Date: 2026-11-24 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c324ccaf15e2"
down_revision: str | Sequence[str] | None = "3b14d2b19efc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

POSTS_TRIGGER = """
CREATE TRIGGER posts_append_only BEFORE UPDATE OR DELETE ON posts
FOR EACH ROW EXECUTE FUNCTION campnet_reject_modification()
"""


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_data_sources_id_project_platform",
        "data_sources",
        ["id", "project_id", "source_platform"],
    )
    op.create_unique_constraint(
        "uq_raw_records_id_project_source_id",
        "raw_records",
        ["id", "project_id", "source_record_id"],
    )
    op.drop_constraint("uq_raw_records_id_project", "raw_records", type_="unique")
    op.create_table(
        "posts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("data_source_id", sa.Uuid(), nullable=False),
        sa.Column("raw_record_id", sa.Uuid(), nullable=False),
        sa.Column("source_platform", sa.String(length=32, collation="C"), nullable=False),
        sa.Column("source_record_id", sa.String(length=256, collation="C"), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("text_original", sa.Text(), nullable=True),
        sa.Column("language_tag", sa.String(length=35), nullable=False),
        sa.Column("author_ref", sa.String(length=256, collation="C"), nullable=True),
        sa.Column(
            "source_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source_platform ~ '^[a-z0-9_]+$'", name=op.f("ck_posts_platform_format")
        ),
        sa.CheckConstraint(
            "source_record_id ~ '[^[:space:]]'", name=op.f("ck_posts_source_record_id_not_blank")
        ),
        sa.CheckConstraint(
            "language_tag ~ '[^[:space:]]'", name=op.f("ck_posts_language_tag_not_blank")
        ),
        sa.CheckConstraint(
            "author_ref IS NULL OR author_ref ~ '[^[:space:]]'",
            name=op.f("ck_posts_author_ref_not_blank"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(source_metadata) = 'object'",
            name=op.f("ck_posts_source_metadata_object"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_posts_project_id_projects"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["raw_record_id", "project_id", "source_record_id"],
            ["raw_records.id", "raw_records.project_id", "raw_records.source_record_id"],
            name="fk_posts_raw_record_identity",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id", "project_id", "source_platform"],
            ["data_sources.id", "data_sources.project_id", "data_sources.source_platform"],
            name="fk_posts_data_source_project_platform",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_posts")),
        sa.UniqueConstraint(
            "project_id", "source_platform", "source_record_id", name="uq_posts_source_identity"
        ),
        sa.UniqueConstraint("raw_record_id", name="uq_posts_raw_record_id"),
        sa.UniqueConstraint("id", "project_id", name="uq_posts_id_project"),
    )
    op.execute(POSTS_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER posts_append_only ON posts")
    op.drop_table("posts")
    op.create_unique_constraint("uq_raw_records_id_project", "raw_records", ["id", "project_id"])
    op.drop_constraint("uq_raw_records_id_project_source_id", "raw_records", type_="unique")
    op.drop_constraint("uq_data_sources_id_project_platform", "data_sources", type_="unique")
