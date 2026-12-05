"""Authoring cache ("plan once, replay") + source_run_id on cache-hit runs.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-05
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("authoring_runs", sa.Column("source_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("authoring_runs.id")))
    op.create_table(
        "authoring_cache",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("step", sa.Text, nullable=False),
        sa.Column("subject", sa.Text, nullable=False),
        sa.Column("cache_key", sa.Text, nullable=False),
        sa.Column("value", postgresql.JSONB, nullable=False),
        sa.Column("card_ids", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("authoring_runs.id"), nullable=False),
        sa.Column("hit_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_hit_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "step", "cache_key", name="uq_authoring_cache_key"),
    )
    op.create_index("ix_authoring_cache_subject", "authoring_cache", ["tenant_id", "step", "subject"])


def downgrade() -> None:
    op.drop_index("ix_authoring_cache_subject", table_name="authoring_cache")
    op.drop_table("authoring_cache")
    op.drop_column("authoring_runs", "source_run_id")
