"""Add camera_health_observations table and nullable Camera.last_seen_at column.

Revision ID: 0005_camera_health
Revises: 0004_attendance_imports
Create Date: 2026-12-15 18:00:00.000000 UTC

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0005_camera_health"
down_revision: str | None = "0004_attendance_imports"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cameras", sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(op.f("ix_cameras_last_seen_at"), "cameras", ["last_seen_at"], unique=False)

    op.create_table(
        "camera_health_observations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "centre_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("centres.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "camera_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("cameras.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("schema_version", sa.String(length=16), nullable=False, server_default=sa.text("'1.0'")),
        sa.Column("health_status", sa.String(length=32), nullable=False),
        sa.Column("frame_captured", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("frame_quality", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("brightness_score", sa.Float(), nullable=False),
        sa.Column("mean_luminance", sa.Float(), nullable=False),
        sa.Column("sharpness_score", sa.Float(), nullable=False),
        sa.Column("laplacian_variance", sa.Float(), nullable=False),
        sa.Column("dark_pixel_ratio", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("texture_std", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("black_frame_detected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("blurred_detected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("obstruction_suspected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("scene_change_score", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("scene_change_detected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("frame_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("perceptual_hash", sa.String(length=32), nullable=True),
        sa.Column("repeated_frame_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("loop_suspected", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "reason_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("camera_id", "timestamp", name="uq_camera_health_camera_timestamp"),
    )
    op.create_index(op.f("ix_camera_health_observations_centre_id"), "camera_health_observations", ["centre_id"], unique=False)
    op.create_index(op.f("ix_camera_health_observations_camera_id"), "camera_health_observations", ["camera_id"], unique=False)
    op.create_index(op.f("ix_camera_health_observations_timestamp"), "camera_health_observations", ["timestamp"], unique=False)
    op.create_index(op.f("ix_camera_health_observations_health_status"), "camera_health_observations", ["health_status"], unique=False)
    op.create_index("ix_camera_health_centre_ts", "camera_health_observations", ["centre_id", "timestamp"], unique=False)
    op.create_index("ix_camera_health_camera_ts", "camera_health_observations", ["camera_id", "timestamp"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_camera_health_camera_ts", table_name="camera_health_observations")
    op.drop_index("ix_camera_health_centre_ts", table_name="camera_health_observations")
    op.drop_index(op.f("ix_camera_health_observations_health_status"), table_name="camera_health_observations")
    op.drop_index(op.f("ix_camera_health_observations_timestamp"), table_name="camera_health_observations")
    op.drop_index(op.f("ix_camera_health_observations_camera_id"), table_name="camera_health_observations")
    op.drop_index(op.f("ix_camera_health_observations_centre_id"), table_name="camera_health_observations")
    op.drop_table("camera_health_observations")
    op.drop_index(op.f("ix_cameras_last_seen_at"), table_name="cameras")
    op.drop_column("cameras", "last_seen_at")
