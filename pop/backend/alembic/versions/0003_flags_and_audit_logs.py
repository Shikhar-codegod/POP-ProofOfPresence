"""Add flags and flag_audit_logs tables with active-flag deduplication index.

Revision ID: 0003_flags_and_audit_logs
Revises: 0002_camera_coverage_metadata
Create Date: 2026-12-09 00:32:00.000000 UTC

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003_flags_and_audit_logs"
down_revision: str | None = "0002_camera_coverage_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    flag_severity_enum = postgresql.ENUM("HIGH", "MEDIUM", "LOW", name="flag_severity_enum", create_type=False)
    flag_status_enum = postgresql.ENUM(
        "OPEN",
        "ASSIGNED",
        "CONFIRMED",
        "FALSE_POSITIVE",
        "RESOLVED",
        name="flag_status_enum",
        create_type=False,
    )

    postgresql.ENUM("HIGH", "MEDIUM", "LOW", name="flag_severity_enum").create(op.get_bind(), checkfirst=True)
    postgresql.ENUM(
        "OPEN",
        "ASSIGNED",
        "CONFIRMED",
        "FALSE_POSITIVE",
        "RESOLVED",
        name="flag_status_enum",
    ).create(op.get_bind(), checkfirst=True)

    op.create_table(
        "flags",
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
            sa.ForeignKey("cameras.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("flag_type", sa.String(length=64), nullable=False),
        sa.Column("severity", flag_severity_enum, nullable=False),
        sa.Column(
            "status",
            flag_status_enum,
            nullable=False,
            server_default=sa.text("'OPEN'"),
        ),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("official_count", sa.Integer(), nullable=True),
        sa.Column("observed_count", sa.Integer(), nullable=True),
        sa.Column(
            "assigned_to_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(op.f("ix_flags_centre_id"), "flags", ["centre_id"], unique=False)
    op.create_index(op.f("ix_flags_camera_id"), "flags", ["camera_id"], unique=False)
    op.create_index(op.f("ix_flags_flag_type"), "flags", ["flag_type"], unique=False)
    op.create_index(op.f("ix_flags_severity"), "flags", ["severity"], unique=False)
    op.create_index(op.f("ix_flags_status"), "flags", ["status"], unique=False)
    op.create_index(op.f("ix_flags_date"), "flags", ["date"], unique=False)
    op.create_index(op.f("ix_flags_assigned_to_id"), "flags", ["assigned_to_id"], unique=False)
    op.create_index(
        "uq_flags_active_dedup",
        "flags",
        [
            "centre_id",
            "flag_type",
            sa.text("COALESCE(camera_id, '00000000-0000-0000-0000-000000000000'::uuid)"),
        ],
        unique=True,
        postgresql_where=sa.text("status IN ('OPEN', 'ASSIGNED', 'CONFIRMED')"),
    )

    op.create_table(
        "flag_audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "flag_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("flags.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "actor_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("previous_status", sa.String(length=32), nullable=True),
        sa.Column("new_status", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(op.f("ix_flag_audit_logs_flag_id"), "flag_audit_logs", ["flag_id"], unique=False)
    op.create_index(op.f("ix_flag_audit_logs_actor_user_id"), "flag_audit_logs", ["actor_user_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_flag_audit_logs_actor_user_id"), table_name="flag_audit_logs")
    op.drop_index(op.f("ix_flag_audit_logs_flag_id"), table_name="flag_audit_logs")
    op.drop_table("flag_audit_logs")

    op.drop_index("uq_flags_active_dedup", table_name="flags")
    op.drop_index(op.f("ix_flags_assigned_to_id"), table_name="flags")
    op.drop_index(op.f("ix_flags_date"), table_name="flags")
    op.drop_index(op.f("ix_flags_status"), table_name="flags")
    op.drop_index(op.f("ix_flags_severity"), table_name="flags")
    op.drop_index(op.f("ix_flags_flag_type"), table_name="flags")
    op.drop_index(op.f("ix_flags_camera_id"), table_name="flags")
    op.drop_index(op.f("ix_flags_centre_id"), table_name="flags")
    op.drop_table("flags")

    op.execute("DROP TYPE IF EXISTS flag_status_enum")
    op.execute("DROP TYPE IF EXISTS flag_severity_enum")
