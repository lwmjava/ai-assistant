"""add approval approver_id

Revision ID: a7f2c9d41e05
Revises: c5d8e1a74b20
Create Date: 2026-12-22 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a7f2c9d41e05"
down_revision: str | None = "c5d8e1a74b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """记录批准/拒绝决定的管理员。已有行保持为空。"""
    op.add_column("action_approvals", sa.Column("approver_id", sa.String(), nullable=True))
    op.create_index("ix_action_approvals_approver_id", "action_approvals", ["approver_id"])


def downgrade() -> None:
    """去掉审批人列。"""
    op.drop_index("ix_action_approvals_approver_id", table_name="action_approvals")
    op.drop_column("action_approvals", "approver_id")
