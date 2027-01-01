"""Agents: approvals inbox (agent_actions), per-organization agent settings, nudge tracking on tasks

Revision ID: b5f1c8e2a7d4
Revises: e7b2a9c4d1f3
Create Date: 2026-12-03 10:00:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b5f1c8e2a7d4"
down_revision: Union[str, None] = "e7b2a9c4d1f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("organizations", sa.Column("agent_settings", JSONType, nullable=True))
    op.add_column("tasks", sa.Column("nudge_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("tasks", sa.Column("last_nudged_on", sa.Date(), nullable=True))
    op.create_table(
        "agent_actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("agent", sa.String(length=30), nullable=False),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("payload", JSONType, nullable=True),
        sa.Column("warnings", JSONType, nullable=True),
        sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("meeting_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("thread_id", sa.String(length=120), nullable=True),
        sa.Column("ai_model", sa.String(length=120), nullable=True),
        sa.Column("requested_by_id", sa.Uuid(), nullable=True),
        sa.Column("decided_by_id", sa.Uuid(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", JSONType, nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["meeting_id"], ["meetings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["requested_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["decided_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_actions_organization_id", "agent_actions", ["organization_id"])
    op.create_index("ix_agent_actions_status", "agent_actions", ["status"])
    op.create_index("ix_agent_actions_meeting_id", "agent_actions", ["meeting_id"])


def downgrade() -> None:
    op.drop_index("ix_agent_actions_meeting_id", table_name="agent_actions")
    op.drop_index("ix_agent_actions_status", table_name="agent_actions")
    op.drop_index("ix_agent_actions_organization_id", table_name="agent_actions")
    op.drop_table("agent_actions")
    op.drop_column("tasks", "last_nudged_on")
    op.drop_column("tasks", "nudge_count")
    op.drop_column("organizations", "agent_settings")
