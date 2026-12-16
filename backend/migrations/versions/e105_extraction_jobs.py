"""Add extraction_jobs table for durable extraction bridge persistence."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e105_extraction_jobs"
down_revision = "d104_portal_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "extraction_jobs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("job_id", sa.String(length=128), nullable=False, unique=True),
        sa.Column("client_job_key", sa.String(length=128), nullable=False, unique=True),
        sa.Column("document_id", sa.String(length=128), nullable=False),
        sa.Column("document_version", sa.String(length=100), nullable=False),
        sa.Column("source_type", sa.String(length=24), nullable=False),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("extracted_count", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("event_id", sa.String(length=128), nullable=True),
        sa.Column("result_sha256", sa.String(length=64), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_extraction_jobs_status", "extraction_jobs", ["status"])


def downgrade() -> None:
    op.drop_index("ix_extraction_jobs_status", table_name="extraction_jobs")
    op.drop_table("extraction_jobs")
