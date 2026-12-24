"""add ai pending actions and can_modify_expenses

Revision ID: a7c1e4d2b9f0
Revises: f3b09a730623
Create Date: 2026-09-02 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a7c1e4d2b9f0"
down_revision: str | Sequence[str] | None = "f3b09a730623"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "ai_assistant_permissions",
        sa.Column("can_modify_expenses", sa.Boolean(), server_default=sa.false(), nullable=False),
    )

    op.create_table(
        "ai_pending_actions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("message_id", sa.Uuid(), nullable=True),
        sa.Column(
            "action_type",
            sa.Enum(
                "CREATE_EXPENSE",
                "UPDATE_EXPENSE",
                name="pendingactiontype",
                native_enum=False,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column(
            "payload",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "PENDING",
                "CONFIRMED",
                "CANCELLED",
                "EXPIRED",
                "FAILED",
                name="pendingactionstatus",
                native_enum=False,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column("result_expense_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["message_id"], ["chat_messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["result_expense_id"], ["expenses.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_ai_pending_actions_message_id"), "ai_pending_actions", ["message_id"], unique=False
    )
    op.create_index(
        "ix_ai_pending_actions_user_id_status",
        "ai_pending_actions",
        ["user_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_ai_pending_actions_user_id_created_at",
        "ai_pending_actions",
        ["user_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_ai_pending_actions_user_id_created_at", table_name="ai_pending_actions")
    op.drop_index("ix_ai_pending_actions_user_id_status", table_name="ai_pending_actions")
    op.drop_index(op.f("ix_ai_pending_actions_message_id"), table_name="ai_pending_actions")
    op.drop_table("ai_pending_actions")
    op.drop_column("ai_assistant_permissions", "can_modify_expenses")
