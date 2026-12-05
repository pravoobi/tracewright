"""Provenance for AI-authored artifacts: authoring_runs + test_cards links.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-05
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: Union[str, None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "authoring_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("step", sa.Text, nullable=False),
        sa.Column("subject", sa.Text),
        sa.Column("backend", sa.Text, nullable=False),
        sa.Column("auth_mode", sa.Text, nullable=False),
        sa.Column("agent_name", sa.Text),
        sa.Column("agent_version", sa.Text),
        sa.Column("model_id", sa.Text),
        sa.Column("prompt_template_hash", sa.Text, nullable=False),
        sa.Column("transcript_hash", sa.Text),
        sa.Column("transcript_ref", sa.Text),
        sa.Column("output_hash", sa.Text),
        sa.Column("tool_call_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("denied_tool_requests", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cache_hit", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("doc_version", sa.Text),
        sa.Column("environment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("environments.id")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_authoring_runs_tenant_created", "authoring_runs", ["tenant_id", "created_at"])
    op.add_column("test_cards", sa.Column("plan_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("authoring_runs.id")))
    op.add_column("test_cards", sa.Column("spec_run_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("authoring_runs.id")))


def downgrade() -> None:
    op.drop_column("test_cards", "spec_run_id")
    op.drop_column("test_cards", "plan_run_id")
    op.drop_index("ix_authoring_runs_tenant_created", table_name="authoring_runs")
    op.drop_table("authoring_runs")
