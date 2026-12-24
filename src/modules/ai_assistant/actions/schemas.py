"""Schemas for pending AI actions: the confirmation-card state returned by
the action endpoints, embedded in message history, and (as the same shape)
streamed in the `action_proposed` SSE event.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from src.modules.ai_assistant.enums import PendingActionStatus, PendingActionType
from src.modules.ai_assistant.models import AIPendingAction
from src.modules.expenses.schemas import ExpenseResponse


class ActionExpenseValues(BaseModel):
    description: str
    amount: Decimal
    category: str
    spent_at: datetime


class ActionState(BaseModel):
    """`status` is the *effective* status: a still-`pending` action past
    its `expires_at` is reported `expired` even before anything has
    persisted that transition.
    """

    action_id: uuid.UUID
    action_type: PendingActionType
    status: PendingActionStatus
    summary: ActionExpenseValues
    previous: ActionExpenseValues | None
    expense_id: uuid.UUID | None
    chat_id: uuid.UUID
    message_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    resolved_at: datetime | None


class ActionResultResponse(BaseModel):
    """`expense` is the created/updated expense once `action.status` is
    `confirmed`, otherwise null.
    """

    action: ActionState
    expense: ExpenseResponse | None


def effective_status(action: AIPendingAction, now: datetime | None = None) -> PendingActionStatus:
    now = now or datetime.now(UTC)
    if action.status is PendingActionStatus.PENDING and action.expires_at <= now:
        return PendingActionStatus.EXPIRED
    return action.status


def _values(raw: dict[str, Any]) -> ActionExpenseValues:
    return ActionExpenseValues(
        description=raw["description"],
        amount=Decimal(raw["amount"]),
        category=raw["category_name"],
        spent_at=datetime.fromisoformat(raw["spent_at"]),
    )


def target_expense_id(action: AIPendingAction) -> uuid.UUID | None:
    if action.action_type is PendingActionType.UPDATE_EXPENSE:
        return uuid.UUID(action.payload["expense_id"])
    return action.result_expense_id


def to_action_state(action: AIPendingAction, now: datetime | None = None) -> ActionState:
    payload = action.payload
    is_update = action.action_type is PendingActionType.UPDATE_EXPENSE
    return ActionState(
        action_id=action.id,
        action_type=action.action_type,
        status=effective_status(action, now),
        summary=_values(payload["proposed"] if is_update else payload),
        previous=_values(payload["previous"]) if is_update else None,
        expense_id=target_expense_id(action),
        chat_id=action.chat_id,
        message_id=action.message_id,
        created_at=action.created_at,
        expires_at=action.expires_at,
        resolved_at=action.resolved_at,
    )
