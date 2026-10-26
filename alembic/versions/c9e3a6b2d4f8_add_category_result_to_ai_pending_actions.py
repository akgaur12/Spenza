"""add category result to ai pending actions

Revision ID: c9e3a6b2d4f8
Revises: b8d2f5a1c3e7
Create Date: 2026-09-04 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9e3a6b2d4f8"
down_revision: str | Sequence[str] | None = "b8d2f5a1c3e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("ai_pending_actions", sa.Column("result_category_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_ai_pending_actions_result_category_id",
        "ai_pending_actions",
        "categories",
        ["result_category_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(
        "fk_ai_pending_actions_result_category_id", "ai_pending_actions", type_="foreignkey"
    )
    op.drop_column("ai_pending_actions", "result_category_id")
