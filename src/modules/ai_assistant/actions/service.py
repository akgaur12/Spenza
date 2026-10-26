"""The propose -> confirm lifecycle for AI-suggested expense writes.

`create_pending` is what the `propose_*` tools call: it only records a
proposal. `confirm` is the **only** code path in the assistant that writes
an expense, and it does so through the existing `ExpenseService` — so the
normal schema validation and category-ownership rules apply unchanged.
There is deliberately no delete action type and no auto-confirm.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.app_config import settings
from src.core.exceptions import AppError
from src.core.logger import get_logger
from src.modules.ai_assistant.actions.schemas import (
    ActionState,
    effective_status,
    target_ids,
    to_action_state,
)
from src.modules.ai_assistant.enums import PendingActionStatus, PendingActionType
from src.modules.ai_assistant.exceptions import (
    AIActionExpiredError,
    AIActionFailedError,
    AIActionNotFoundError,
    AIActionNotPendingError,
)
from src.modules.ai_assistant.models import AIPendingAction
from src.modules.ai_assistant.permissions.service import AIAssistantPermissionService
from src.modules.ai_assistant.repository import PendingActionRepository
from src.modules.categories.exceptions import CategoryNotFoundError
from src.modules.categories.models import Category
from src.modules.categories.schemas import CategoryCreate, CategoryUpdate
from src.modules.categories.service import CategoryService
from src.modules.expenses.exceptions import ExpenseNotFoundError
from src.modules.expenses.models import Expense
from src.modules.expenses.schemas import ExpenseCreate, ExpenseUpdate
from src.modules.expenses.service import ExpenseService
from src.modules.recurring_expenses.exceptions import RecurringExpenseNotFoundError
from src.modules.recurring_expenses.models import RecurringExpense
from src.modules.recurring_expenses.schemas import RecurringExpenseCreate, RecurringExpenseUpdate
from src.modules.recurring_expenses.service import RecurringExpenseService
from src.modules.users.models import User

logger = get_logger(__name__)


class ProposalRejectedError(Exception):
    """A proposal can't be recorded right now (too many open, or too
    frequent). The message is safe to show the model so it can tell the
    user.
    """


class PendingActionService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._actions = PendingActionRepository(session)
        self._expenses = ExpenseService(session)
        self._recurring = RecurringExpenseService(session)
        self._categories = CategoryService(session)
        self._permissions = AIAssistantPermissionService(session)

    # ── Propose (called from the LLM tools) ───────────────────────────────

    async def create_pending(
        self,
        user: User,
        *,
        chat_id: uuid.UUID,
        message_id: uuid.UUID | None,
        action_type: PendingActionType,
        payload: dict[str, Any],
    ) -> AIPendingAction:
        now = datetime.now(UTC)

        recent = await self._actions.count_created_since(user.id, now - timedelta(minutes=1))
        if recent >= settings.AI_ACTION_PROPOSALS_PER_MINUTE:
            raise ProposalRejectedError(
                "Too many proposals in the last minute. Ask the user to wait a moment."
            )

        await self._actions.expire_stale(user.id, now)
        if await self._actions.count_pending(user.id) >= settings.AI_MAX_PENDING_ACTIONS_PER_USER:
            raise ProposalRejectedError(
                "The user already has too many unconfirmed proposals. Ask them to confirm "
                "or cancel the existing ones first."
            )

        action = self._actions.create(
            user_id=user.id,
            chat_id=chat_id,
            message_id=message_id,
            action_type=action_type,
            payload=payload,
            expires_at=now + timedelta(minutes=settings.AI_ACTION_TTL_MINUTES),
        )
        await self._actions.flush()
        # Committed now (not at end of run) so the card's confirm call
        # works while the assistant's reply is still streaming.
        await self._session.commit()
        logger.info(
            "ai.action.proposed",
            user_id=str(user.id),
            action_id=str(action.id),
            action_type=action_type.value,
        )
        return action

    # ── Read ──────────────────────────────────────────────────────────────

    async def get_for_user(self, action_id: uuid.UUID, user: User) -> AIPendingAction:
        action = await self._actions.get_by_id_for_user(action_id, user.id)
        if action is None:
            raise AIActionNotFoundError()
        return await self._expire_if_due(action)

    async def get_state(
        self, action_id: uuid.UUID, user: User
    ) -> tuple[AIPendingAction, Expense | RecurringExpense | Category | None]:
        action = await self.get_for_user(action_id, user)
        return action, await self._load_result_expense(action, user)

    async def states_for_messages(
        self, message_ids: list[uuid.UUID], user: User
    ) -> dict[uuid.UUID, list[ActionState]]:
        """Read-only (never persists lazy expiry) — `to_action_state`
        already reports the effective status.
        """
        now = datetime.now(UTC)
        grouped: dict[uuid.UUID, list[ActionState]] = {}
        for action in await self._actions.list_for_messages(message_ids, user.id):
            if action.message_id is not None:
                grouped.setdefault(action.message_id, []).append(to_action_state(action, now))
        return grouped

    # ── Resolve (called from the REST endpoints) ──────────────────────────

    async def confirm(
        self, action_id: uuid.UUID, user: User
    ) -> tuple[AIPendingAction, Expense | RecurringExpense | Category | None]:
        await self._permissions.check_can_modify_expenses(user)
        user_id = user.id  # captured: `user` is expired by any rollback below
        action = await self.get_for_user(action_id, user)

        if action.status is PendingActionStatus.CONFIRMED:
            return action, await self._load_result_expense(action, user)  # idempotent
        self._raise_if_not_pending(action)

        now = datetime.now(UTC)
        claimed = await self._actions.transition_from_pending(
            action.id,
            user_id,
            to=PendingActionStatus.CONFIRMED,
            now=now,
            require_unexpired=True,
        )
        if not claimed:
            # Lost a race with a concurrent confirm/cancel/expiry.
            action = await self.get_for_user(action_id, user)
            if action.status is PendingActionStatus.CONFIRMED:
                return action, await self._load_result_expense(action, user)
            self._raise_if_not_pending(action)
            raise AIActionNotPendingError()

        action_type = action.action_type  # captured: `action` is expired by a rollback
        try:
            expense = await self._execute(action, user)
        except (AppError, ValidationError) as exc:
            # Undo the claim and any partial write, then record the failure.
            await self._session.rollback()
            await self._actions.mark_failed(action_id, datetime.now(UTC))
            await self._session.commit()
            logger.warning(
                "ai.action.failed",
                user_id=str(user_id),
                action_id=str(action_id),
                action_type=action_type.value,
                reason=type(exc).__name__,
            )
            raise AIActionFailedError(_failure_message(exc)) from exc

        if isinstance(expense, Category):
            await self._actions.set_result_category(action_id, expense.id)
        elif isinstance(expense, RecurringExpense):
            await self._actions.set_result_recurring_expense(action_id, expense.id)
        else:
            await self._actions.set_result_expense(action_id, expense.id)
        await self._session.commit()
        logger.info(
            "ai.action.confirmed",
            user_id=str(user_id),
            action_id=str(action_id),
            action_type=action_type.value,
        )
        action = await self.get_for_user(action_id, user)
        return action, expense

    async def cancel(self, action_id: uuid.UUID, user: User) -> AIPendingAction:
        action = await self.get_for_user(action_id, user)
        if action.status is PendingActionStatus.CANCELLED:
            return action  # idempotent
        self._raise_if_not_pending(action)

        cancelled = await self._actions.transition_from_pending(
            action.id,
            user.id,
            to=PendingActionStatus.CANCELLED,
            now=datetime.now(UTC),
            require_unexpired=False,
        )
        await self._session.commit()
        action = await self.get_for_user(action_id, user)
        if not cancelled and action.status is not PendingActionStatus.CANCELLED:
            raise AIActionNotPendingError()
        logger.info(
            "ai.action.cancelled",
            user_id=str(user.id),
            action_id=str(action.id),
            action_type=action.action_type.value,
        )
        return action

    # ── Internals ─────────────────────────────────────────────────────────

    async def _execute(
        self, action: AIPendingAction, user: User
    ) -> Expense | RecurringExpense | Category:
        payload = action.payload
        if action.action_type is PendingActionType.CREATE_EXPENSE:
            return await self._expenses.create_for_user(
                user,
                ExpenseCreate(
                    category_id=uuid.UUID(payload["category_id"]),
                    description=payload["description"],
                    amount=payload["amount"],
                    spent_at=datetime.fromisoformat(payload["spent_at"]),
                ),
            )
        if action.action_type is PendingActionType.UPDATE_EXPENSE:
            return await self._expenses.update_for_user(
                uuid.UUID(payload["expense_id"]),
                user,
                ExpenseUpdate(**payload["changes"]),
            )
        if action.action_type is PendingActionType.CREATE_RECURRING_EXPENSE:
            return await self._recurring.create_for_user(
                user,
                RecurringExpenseCreate(
                    category_id=uuid.UUID(payload["category_id"]),
                    description=payload["description"],
                    amount=payload["amount"],
                    frequency=payload["frequency"],
                    generation_mode=payload["generation_mode"],
                    start_date=payload["start_date"],
                    end_date=payload["end_date"],
                ),
            )
        if action.action_type is PendingActionType.UPDATE_RECURRING_EXPENSE:
            return await self._recurring.update_for_user(
                uuid.UUID(payload["recurring_expense_id"]),
                user,
                RecurringExpenseUpdate(**payload["changes"]),
            )
        if action.action_type is PendingActionType.CREATE_CATEGORY:
            return await self._categories.create_for_user(
                user, CategoryCreate(name=payload["name"], icon=payload.get("icon"))
            )
        if action.action_type is PendingActionType.UPDATE_CATEGORY:
            return await self._categories.update_for_user(
                uuid.UUID(payload["category_id"]), user, CategoryUpdate(**payload["changes"])
            )
        raise AIActionFailedError("Unsupported action type.")

    async def _load_result_expense(
        self, action: AIPendingAction, user: User
    ) -> Expense | RecurringExpense | Category | None:
        if action.status is not PendingActionStatus.CONFIRMED:
            return None
        expense_id, recurring_id, category_id = target_ids(action)
        try:
            if category_id is not None:
                return await self._categories.get_for_user(category_id, user)
            if recurring_id is not None:
                return await self._recurring.get_for_user(recurring_id, user)
            if expense_id is not None:
                return await self._expenses.get_for_user(expense_id, user)
        except (ExpenseNotFoundError, RecurringExpenseNotFoundError, CategoryNotFoundError):
            return None  # deleted since
        return None

    async def _expire_if_due(self, action: AIPendingAction) -> AIPendingAction:
        if effective_status(action) is PendingActionStatus.EXPIRED and (
            action.status is PendingActionStatus.PENDING
        ):
            await self._actions.expire_stale(action.user_id, datetime.now(UTC))
            await self._session.commit()
            refreshed = await self._actions.get_by_id_for_user(action.id, action.user_id)
            assert refreshed is not None
            return refreshed
        return action

    @staticmethod
    def _raise_if_not_pending(action: AIPendingAction) -> None:
        if action.status is PendingActionStatus.EXPIRED:
            raise AIActionExpiredError()
        if action.status is not PendingActionStatus.PENDING:
            raise AIActionNotPendingError(f"This action is already {action.status.value}.")


def _failure_message(exc: Exception) -> str:
    if isinstance(exc, AppError):
        return f"The change could not be applied: {exc.message}"
    return "The change could not be applied because its saved values are invalid."
