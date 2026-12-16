"""Add camera coverage metadata and partial unique index for separate zones.

Revision ID: 0002_camera_coverage_metadata
Revises: 0001_initial_schema
Create Date: 2026-12-09 00:20:00.000000 UTC

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002_camera_coverage_metadata"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    coverage_enum = postgresql.ENUM(
        "unknown",
        "separate",
        "overlapping",
        name="camera_coverage_type_enum",
        create_type=False,
    )
    postgresql.ENUM(
        "unknown",
        "separate",
        "overlapping",
        name="camera_coverage_type_enum",
    ).create(op.get_bind(), checkfirst=True)

    op.add_column(
        "cameras",
        sa.Column(
            "coverage_type",
            coverage_enum,
            nullable=False,
            server_default=sa.text("'unknown'"),
        ),
    )
    op.add_column(
        "cameras",
        sa.Column("coverage_zone", sa.String(length=128), nullable=True),
    )
    op.create_index(op.f("ix_cameras_coverage_type"), "cameras", ["coverage_type"], unique=False)
    op.create_index(
        "uq_cameras_separate_zone",
        "cameras",
        ["centre_id", sa.text("lower(btrim(coverage_zone))")],
        unique=True,
        postgresql_where=sa.text(
            "coverage_type = 'separate' AND is_active = true AND coverage_zone IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_cameras_separate_zone", table_name="cameras")
    op.drop_index(op.f("ix_cameras_coverage_type"), table_name="cameras")
    op.drop_column("cameras", "coverage_zone")
    op.drop_column("cameras", "coverage_type")
    op.execute("DROP TYPE IF EXISTS camera_coverage_type_enum")
