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
from src.modules.categories.schemas import CategoryResponse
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


class ActionCategoryValues(BaseModel):
    name: str
    icon: str | None


class ActionState(BaseModel):
    """`status` is the *effective* status: a still-`pending` action past
    its `expires_at` is reported `expired` even before anything has
    persisted that transition.
    """

    action_id: uuid.UUID
    action_type: PendingActionType
    status: PendingActionStatus
    # Expense actions carry `spent_at`; recurring actions carry
    # `frequency`/`generation_mode`/`start_date`/`end_date`; category actions
    # carry just `name`/`icon`. Tell them apart by `action_type`.
    summary: ActionExpenseValues | ActionRecurringValues | ActionCategoryValues
    previous: ActionExpenseValues | ActionRecurringValues | ActionCategoryValues | None
    expense_id: uuid.UUID | None
    recurring_expense_id: uuid.UUID | None
    category_id: uuid.UUID | None
    chat_id: uuid.UUID
    message_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    resolved_at: datetime | None


class ActionResultResponse(BaseModel):
    """`expense` is the created/updated expense once `action.status` is
    `confirmed` for an expense action, otherwise null; likewise
    `recurring_expense` for a recurring-expense action and `category` for a
    category action.
    """

    action: ActionState
    expense: ExpenseResponse | None
    recurring_expense: RecurringExpenseResponse | None = None
    category: CategoryResponse | None = None


def effective_status(action: AIPendingAction, now: datetime | None = None) -> PendingActionStatus:
    now = now or datetime.now(UTC)
    if action.status is PendingActionStatus.PENDING and action.expires_at <= now:
        return PendingActionStatus.EXPIRED
    return action.status


_UPDATE_TYPES = (
    PendingActionType.UPDATE_EXPENSE,
    PendingActionType.UPDATE_RECURRING_EXPENSE,
    PendingActionType.UPDATE_CATEGORY,
)
_RECURRING_TYPES = (
    PendingActionType.CREATE_RECURRING_EXPENSE,
    PendingActionType.UPDATE_RECURRING_EXPENSE,
)


_CATEGORY_TYPES = (PendingActionType.CREATE_CATEGORY, PendingActionType.UPDATE_CATEGORY)


def is_recurring(action_type: PendingActionType) -> bool:
    return action_type in _RECURRING_TYPES


def _values(
    raw: dict[str, Any], *, kind: PendingActionType
) -> ActionExpenseValues | ActionRecurringValues | ActionCategoryValues:
    if kind in _CATEGORY_TYPES:
        return ActionCategoryValues(name=raw["name"], icon=raw.get("icon"))
    if kind in _RECURRING_TYPES:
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


def target_ids(
    action: AIPendingAction,
) -> tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None]:
    """`(expense_id, recurring_expense_id, category_id)`: for updates the
    record being changed, for creates the new record once confirmed.
    """
    payload = action.payload
    match action.action_type:
        case PendingActionType.UPDATE_EXPENSE:
            return uuid.UUID(payload["expense_id"]), None, None
        case PendingActionType.UPDATE_RECURRING_EXPENSE:
            return None, uuid.UUID(payload["recurring_expense_id"]), None
        case PendingActionType.CREATE_RECURRING_EXPENSE:
            return None, action.result_recurring_expense_id, None
        case PendingActionType.UPDATE_CATEGORY:
            return None, None, uuid.UUID(payload["category_id"])
        case PendingActionType.CREATE_CATEGORY:
            return None, None, action.result_category_id
        case _:
            return action.result_expense_id, None, None


def to_action_state(action: AIPendingAction, now: datetime | None = None) -> ActionState:
    payload = action.payload
    kind = action.action_type
    is_update = kind in _UPDATE_TYPES
    expense_id, recurring_expense_id, category_id = target_ids(action)
    return ActionState(
        action_id=action.id,
        action_type=kind,
        status=effective_status(action, now),
        summary=_values(payload["proposed"] if is_update else payload, kind=kind),
        previous=_values(payload["previous"], kind=kind) if is_update else None,
        expense_id=expense_id,
        recurring_expense_id=recurring_expense_id,
        category_id=category_id,
        chat_id=action.chat_id,
        message_id=action.message_id,
        created_at=action.created_at,
        expires_at=action.expires_at,
        resolved_at=action.resolved_at,
    )
