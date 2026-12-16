"""Add nullable Camera.last_telemetry_at column to separate device connectivity from frame availability.

Revision ID: 0006_camera_telemetry_timestamp
Revises: 0005_camera_health
Create Date: 2026-12-16 00:15:00.000000 UTC

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_camera_telemetry_timestamp"
down_revision: str | None = "0005_camera_health"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cameras", sa.Column("last_telemetry_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f("ix_cameras_last_telemetry_at"), "cameras", ["last_telemetry_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_cameras_last_telemetry_at"), table_name="cameras")
    op.drop_column("cameras", "last_telemetry_at")
