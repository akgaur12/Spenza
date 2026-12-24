"""add recurring support to ai pending actions

Revision ID: b8d2f5a1c3e7
Revises: a7c1e4d2b9f0
Create Date: 2026-09-03 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b8d2f5a1c3e7"
down_revision: str | Sequence[str] | None = "a7c1e4d2b9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # "CREATE_RECURRING_EXPENSE" (24 chars) no longer fits the original VARCHAR(20).
    op.alter_column(
        "ai_pending_actions",
        "action_type",
        existing_type=sa.String(length=20),
        type_=sa.String(length=40),
        existing_nullable=False,
    )
    op.add_column(
        "ai_pending_actions", sa.Column("result_recurring_expense_id", sa.Uuid(), nullable=True)
    )
    op.create_foreign_key(
        "fk_ai_pending_actions_result_recurring_expense_id",
        "ai_pending_actions",
        "recurring_expenses",
        ["result_recurring_expense_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "fk_ai_pending_actions_result_recurring_expense_id",
        "ai_pending_actions",
        type_="foreignkey",
    )
    op.drop_column("ai_pending_actions", "result_recurring_expense_id")
    # Rows of the recurring types can't fit the old length; drop them first.
    op.execute(
        "DELETE FROM ai_pending_actions WHERE action_type IN "
        "('CREATE_RECURRING_EXPENSE', 'UPDATE_RECURRING_EXPENSE')"
    )
    op.alter_column(
        "ai_pending_actions",
        "action_type",
        existing_type=sa.String(length=40),
        type_=sa.String(length=20),
        existing_nullable=False,
    )
