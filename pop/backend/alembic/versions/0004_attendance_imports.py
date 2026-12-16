"""Add attendance_imports audit table for admin official-attendance CSV uploads.

Revision ID: 0004_attendance_imports
Revises: 0003_flags_and_audit_logs
Create Date: 2026-12-09 01:42:00.000000 UTC

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0004_attendance_imports"
down_revision: str | None = "0003_flags_and_audit_logs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "attendance_imports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "uploaded_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("evaluation_status", sa.String(length=32), nullable=False),
        sa.Column("total_rows", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("inserted_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("unchanged_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("flags_created", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("flags_refreshed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "error_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "evaluation_errors",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(op.f("ix_attendance_imports_uploaded_by_id"), "attendance_imports", ["uploaded_by_id"], unique=False)
    op.create_index(op.f("ix_attendance_imports_status"), "attendance_imports", ["status"], unique=False)
    op.create_index(
        op.f("ix_attendance_imports_evaluation_status"),
        "attendance_imports",
        ["evaluation_status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_attendance_imports_evaluation_status"), table_name="attendance_imports")
    op.drop_index(op.f("ix_attendance_imports_status"), table_name="attendance_imports")
    op.drop_index(op.f("ix_attendance_imports_uploaded_by_id"), table_name="attendance_imports")
    op.drop_table("attendance_imports")
