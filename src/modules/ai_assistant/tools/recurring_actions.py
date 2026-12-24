"""Recurring-expense write *proposal* tools — the same propose -> confirm
flow as `expense_actions`, for recurring definitions. Nothing here writes a
`recurring_expenses` row: confirming goes through `RecurringExpenseService`
(see `actions.service`). Only create and edit are offered — no delete,
pause, resume, cancel or run-now.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from langchain_core.tools import BaseTool
from pydantic import ValidationError

from src.core.exceptions import AppError
from src.core.timezone import APP_TIMEZONE
from src.modules.ai_assistant.enums import PendingActionType
from src.modules.ai_assistant.tools.binding import bind_tool
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.expense_actions import (
    _error,
    _money,
    _proper_case,
    _record,
    _unknown_category,
    _validation_message,
)
from src.modules.ai_assistant.tools.expenses import _resolve_category_id
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateRecurringExpenseArgs,
    ProposeUpdateRecurringExpenseArgs,
)
from src.modules.recurring_expenses.enums import Frequency, GenerationMode, RecurringExpenseStatus
from src.modules.recurring_expenses.exceptions import RecurringExpenseNotFoundError
from src.modules.recurring_expenses.models import RecurringExpense
from src.modules.recurring_expenses.schemas import RecurringExpenseCreate, RecurringExpenseUpdate
from src.modules.recurring_expenses.service import RecurringExpenseService
from src.modules.recurring_expenses.validators import validate_date_range

_TERMINAL = (RecurringExpenseStatus.COMPLETED, RecurringExpenseStatus.CANCELLED)


def _parse_choice(value: str, enum: type[Frequency] | type[GenerationMode], label: str) -> Any:
    try:
        return enum(value.strip().lower())
    except ValueError:
        allowed = ", ".join(m.value for m in enum)
        raise ValueError(f"{label} must be one of: {allowed}") from None


def _parse_date(value: str, label: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"{label} must be an ISO date (YYYY-MM-DD)") from None


def _today() -> date:
    return datetime.now(APP_TIMEZONE).date()


def _values(recurring: RecurringExpense) -> dict[str, Any]:
    return {
        "description": recurring.description,
        "amount": _money(recurring.amount),
        "category_id": str(recurring.category_id),
        "category_name": recurring.category.name,
        "frequency": recurring.frequency.value,
        "generation_mode": recurring.generation_mode.value,
        "start_date": recurring.start_date.isoformat(),
        "end_date": recurring.end_date.isoformat() if recurring.end_date else None,
    }


def _problem(exc: Exception) -> str:
    return _validation_message(exc) if isinstance(exc, ValidationError) else str(exc)


async def propose_create_recurring_expense(
    ctx: ToolContext, args: ProposeCreateRecurringExpenseArgs
) -> str:
    category_id, category_name = await _resolve_category_id(ctx, args.category)
    if category_id is None or category_name is None:
        return await _unknown_category(ctx, args.category)

    try:
        data = RecurringExpenseCreate(
            category_id=category_id,
            description=_proper_case(args.description),
            amount=Decimal(str(args.amount)),
            frequency=_parse_choice(args.frequency, Frequency, "frequency"),
            generation_mode=(
                _parse_choice(args.generation_mode, GenerationMode, "generation_mode")
                if args.generation_mode
                else GenerationMode.AUTO
            ),
            start_date=_parse_date(args.start_date, "start_date") if args.start_date else _today(),
            end_date=_parse_date(args.end_date, "end_date") if args.end_date else None,
        )
    except AppError as exc:
        return _error(f"Invalid recurring expense: {exc.message}")
    except ValueError as exc:  # includes pydantic `ValidationError`
        return _error(f"Invalid recurring expense: {_problem(exc)}")

    payload = {
        "description": data.description,
        "amount": _money(data.amount),
        "category_id": str(category_id),
        "category_name": category_name,
        "frequency": data.frequency.value,
        "generation_mode": data.generation_mode.value,
        "start_date": data.start_date.isoformat(),
        "end_date": data.end_date.isoformat() if data.end_date else None,
    }
    return await _record(ctx, PendingActionType.CREATE_RECURRING_EXPENSE, payload)


async def propose_update_recurring_expense(
    ctx: ToolContext, args: ProposeUpdateRecurringExpenseArgs
) -> str:
    try:
        recurring_id = uuid.UUID(args.recurring_expense_id)
    except ValueError:
        return _error("recurring_expense_id is not a valid id. Look it up first.")
    try:
        recurring = await RecurringExpenseService(ctx.session).get_for_user(recurring_id, ctx.user)
    except RecurringExpenseNotFoundError:
        return _error("Recurring expense not found. Look it up again; do not guess an id.")
    if recurring.status in _TERMINAL:
        return _error(f"This recurring expense is {recurring.status.value} and can't be edited.")

    previous = _values(recurring)
    proposed = dict(previous)
    changes: dict[str, Any] = {}

    try:
        if args.category is not None:
            category_id, category_name = await _resolve_category_id(ctx, args.category)
            if category_id is None or category_name is None:
                return await _unknown_category(ctx, args.category)
            if str(category_id) != previous["category_id"]:
                changes["category_id"] = category_id
                proposed.update(category_id=str(category_id), category_name=category_name)
        if args.description is not None:
            changes["description"] = _proper_case(args.description)
        if args.amount is not None:
            changes["amount"] = Decimal(str(args.amount))
        if args.frequency is not None:
            changes["frequency"] = _parse_choice(args.frequency, Frequency, "frequency")
        if args.generation_mode is not None:
            changes["generation_mode"] = _parse_choice(
                args.generation_mode, GenerationMode, "generation_mode"
            )
        if args.end_date is not None:
            changes["end_date"] = _parse_date(args.end_date, "end_date")
        validated = RecurringExpenseUpdate(**changes).model_dump(exclude_unset=True)
        if "end_date" in validated:
            validate_date_range(recurring.start_date, validated["end_date"])
    except AppError as exc:
        return _error(f"Invalid change: {exc.message}")
    except ValueError as exc:
        return _error(f"Invalid change: {_problem(exc)}")

    current = {
        "description": recurring.description,
        "amount": recurring.amount,
        "frequency": recurring.frequency,
        "generation_mode": recurring.generation_mode,
        "end_date": recurring.end_date,
    }
    for field, old in current.items():
        if field in validated and validated[field] == old:
            del validated[field]
    if not validated:
        return _error(
            "Nothing would change: the recurring expense already has those values (or no new "
            "values were given). Ask the user what they want to change."
        )

    stored: dict[str, Any] = {}
    for field, value in validated.items():
        if field == "category_id":
            stored[field] = str(value)
        elif field == "amount":
            stored[field] = proposed[field] = _money(value)
        elif field in ("frequency", "generation_mode"):
            stored[field] = proposed[field] = value.value
        elif field == "end_date":
            stored[field] = proposed[field] = value.isoformat()
        else:
            stored[field] = proposed[field] = value

    payload = {
        "recurring_expense_id": str(recurring.id),
        "changes": stored,
        "previous": previous,
        "proposed": proposed,
    }
    return await _record(ctx, PendingActionType.UPDATE_RECURRING_EXPENSE, payload)


def build_tools(ctx: ToolContext) -> list[BaseTool]:
    return [
        bind_tool(
            name="propose_create_recurring_expense",
            description=(
                "PROPOSE a new recurring expense (e.g. a monthly subscription or rent). "
                "Does NOT save anything: the user must confirm it on a card first. Needs a "
                "description, an amount (INR), a category name from the user's categories "
                "and a frequency; ask the user if any is missing."
            ),
            args_schema=ProposeCreateRecurringExpenseArgs,
            handler=propose_create_recurring_expense,
            ctx=ctx,
            handle_validation_error=True,
        ),
        bind_tool(
            name="propose_update_recurring_expense",
            description=(
                "PROPOSE editing an existing recurring expense (description, amount, "
                "category, frequency, mode or end date). Does NOT save anything: the user "
                "must confirm it on a card first. Needs the exact recurring_expense_id "
                "(look it up first) and at least one field to change."
            ),
            args_schema=ProposeUpdateRecurringExpenseArgs,
            handler=propose_update_recurring_expense,
            ctx=ctx,
            handle_validation_error=True,
        ),
    ]
