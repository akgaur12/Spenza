"""Schemas for pending AI actions: the confirmation-card state returned by
the action endpoints, embedded in message history, and (as the same shape)
streamed in the `action_proposed` SSE event.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from src.modules.ai_assistant.enums import PendingActionStatus, PendingActionType
from src.modules.ai_assistant.models import AIPendingAction
from src.modules.expenses.schemas import ExpenseResponse
from src.modules.recurring_expenses.enums import Frequency, GenerationMode
from src.modules.recurring_expenses.schemas import RecurringExpenseResponse


class ActionExpenseValues(BaseModel):
    description: str
    amount: Decimal
    category: str
    spent_at: datetime


class ActionRecurringValues(BaseModel):
    description: str
    amount: Decimal
    category: str
    frequency: Frequency
    generation_mode: GenerationMode
    start_date: date
    end_date: date | None


class ActionState(BaseModel):
    """`status` is the *effective* status: a still-`pending` action past
    its `expires_at` is reported `expired` even before anything has
    persisted that transition.
    """

    action_id: uuid.UUID
    action_type: PendingActionType
    status: PendingActionStatus
    # Expense actions carry `spent_at`; recurring actions carry
    # `frequency`/`generation_mode`/`start_date`/`end_date` instead.
    summary: ActionExpenseValues | ActionRecurringValues
    previous: ActionExpenseValues | ActionRecurringValues | None
    expense_id: uuid.UUID | None
    recurring_expense_id: uuid.UUID | None
    chat_id: uuid.UUID
    message_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    resolved_at: datetime | None


class ActionResultResponse(BaseModel):
    """`expense` is the created/updated expense once `action.status` is
    `confirmed` for an expense action, otherwise null; likewise
    `recurring_expense` for a recurring-expense action.
    """

    action: ActionState
    expense: ExpenseResponse | None
    recurring_expense: RecurringExpenseResponse | None = None


def effective_status(action: AIPendingAction, now: datetime | None = None) -> PendingActionStatus:
    now = now or datetime.now(UTC)
    if action.status is PendingActionStatus.PENDING and action.expires_at <= now:
        return PendingActionStatus.EXPIRED
    return action.status


_UPDATE_TYPES = (PendingActionType.UPDATE_EXPENSE, PendingActionType.UPDATE_RECURRING_EXPENSE)
_RECURRING_TYPES = (
    PendingActionType.CREATE_RECURRING_EXPENSE,
    PendingActionType.UPDATE_RECURRING_EXPENSE,
)


def is_recurring(action_type: PendingActionType) -> bool:
    return action_type in _RECURRING_TYPES


def _values(raw: dict[str, Any], *, recurring: bool) -> ActionExpenseValues | ActionRecurringValues:
    if recurring:
        return ActionRecurringValues(
            description=raw["description"],
            amount=Decimal(raw["amount"]),
            category=raw["category_name"],
            frequency=Frequency(raw["frequency"]),
            generation_mode=GenerationMode(raw["generation_mode"]),
            start_date=date.fromisoformat(raw["start_date"]),
            end_date=date.fromisoformat(raw["end_date"]) if raw.get("end_date") else None,
        )
    return ActionExpenseValues(
        description=raw["description"],
        amount=Decimal(raw["amount"]),
        category=raw["category_name"],
        spent_at=datetime.fromisoformat(raw["spent_at"]),
    )


def target_ids(action: AIPendingAction) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """`(expense_id, recurring_expense_id)`: for updates the record being
    changed, for creates the new record once confirmed.
    """
    payload = action.payload
    match action.action_type:
        case PendingActionType.UPDATE_EXPENSE:
            return uuid.UUID(payload["expense_id"]), None
        case PendingActionType.UPDATE_RECURRING_EXPENSE:
            return None, uuid.UUID(payload["recurring_expense_id"])
        case PendingActionType.CREATE_RECURRING_EXPENSE:
            return None, action.result_recurring_expense_id
        case _:
            return action.result_expense_id, None


def to_action_state(action: AIPendingAction, now: datetime | None = None) -> ActionState:
    payload = action.payload
    is_update = action.action_type in _UPDATE_TYPES
    recurring = is_recurring(action.action_type)
    expense_id, recurring_expense_id = target_ids(action)
    return ActionState(
        action_id=action.id,
        action_type=action.action_type,
        status=effective_status(action, now),
        summary=_values(payload["proposed"] if is_update else payload, recurring=recurring),
        previous=_values(payload["previous"], recurring=recurring) if is_update else None,
        expense_id=expense_id,
        recurring_expense_id=recurring_expense_id,
        chat_id=action.chat_id,
        message_id=action.message_id,
        created_at=action.created_at,
        expires_at=action.expires_at,
        resolved_at=action.resolved_at,
    )
