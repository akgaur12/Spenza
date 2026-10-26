"""Write *proposal* tools: `propose_create_expense`/`propose_update_expense`.

These never touch `expenses`. They validate the model's arguments with the
same schemas the REST API uses (`ExpenseCreate`/`ExpenseUpdate`), resolve a
category *name* to one of the user's own categories (never guessing or
creating one), and record an `AIPendingAction`. Only the user confirming it
through `POST /ai-assistant/actions/{id}/confirm` performs the write (see
`actions.service`). There is intentionally no delete tool.

Business problems (unknown category, bad amount, nothing to change, ...)
come back as `{"error": ...}` results the model can act on, not exceptions.
"""

import uuid
from datetime import UTC
from decimal import Decimal
from typing import Any

from langchain_core.tools import BaseTool
from pydantic import ValidationError

from src.modules.ai_assistant.actions.schemas import to_action_state
from src.modules.ai_assistant.actions.service import PendingActionService, ProposalRejectedError
from src.modules.ai_assistant.enums import PendingActionType
from src.modules.ai_assistant.models import AIPendingAction
from src.modules.ai_assistant.tools.binding import bind_tool
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.expenses import _resolve_category_id
from src.modules.ai_assistant.tools.period_utils import resolve_spent_at
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateExpenseArgs,
    ProposeUpdateExpenseArgs,
)
from src.modules.ai_assistant.tools.serialization import to_tool_result
from src.modules.categories.service import CategoryService
from src.modules.expenses.exceptions import ExpenseNotFoundError
from src.modules.expenses.models import Expense
from src.modules.expenses.schemas import ExpenseCreate, ExpenseUpdate
from src.modules.expenses.service import ExpenseService

PENDING_CONFIRMATION = "pending_confirmation"


def _error(message: str, **extra: Any) -> str:
    return to_tool_result({"error": message, **extra})


def _validation_message(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'value'}: {e['msg']}" for e in exc.errors()
    )


def _proper_case(description: str) -> str:
    """ "gaming subscription" -> "Gaming Subscription". Only all-lowercase
    words are capitalized, so what the user deliberately cased ("UPI",
    "iPhone", "McDonald's") is left alone.
    """
    return " ".join(w[:1].upper() + w[1:] if w.islower() else w for w in description.split())


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


async def _unknown_category(ctx: ToolContext, requested: str) -> str:
    categories = await CategoryService(ctx.session).list_for_user(ctx.user, search=None)
    return _error(
        f"No category matches {requested!r}. Ask the user which of their categories to use; "
        "do not guess or create one.",
        available_categories=[c.name for c in categories],
    )


def _proposal_result(action: AIPendingAction) -> str:
    state = to_action_state(action)
    result: dict[str, Any] = {
        "proposal_id": str(action.id),
        "status": PENDING_CONFIRMATION,
        "action_type": action.action_type.value,
        "summary": state.summary.model_dump(mode="json"),
        "expense_id": str(state.expense_id) if state.expense_id else None,
        "recurring_expense_id": (
            str(state.recurring_expense_id) if state.recurring_expense_id else None
        ),
        "category_id": str(state.category_id) if state.category_id else None,
        "expires_at": action.expires_at.isoformat(),
        "note": (
            "NOT saved yet. Tell the user to review and confirm the card; "
            "nothing changes until they do."
        ),
    }
    if state.previous is not None:
        result["previous"] = state.previous.model_dump(mode="json")
    return to_tool_result(result)


async def _record(ctx: ToolContext, action_type: PendingActionType, payload: dict[str, Any]) -> str:
    if ctx.chat_id is None:
        return _error("Proposals are unavailable outside a chat.")
    try:
        action = await PendingActionService(ctx.session).create_pending(
            ctx.user,
            chat_id=ctx.chat_id,
            message_id=ctx.message_id,
            action_type=action_type,
            payload=payload,
        )
    except ProposalRejectedError as exc:
        return _error(str(exc))
    return _proposal_result(action)


def _expense_values(expense: Expense) -> dict[str, Any]:
    return {
        "description": expense.description,
        "amount": _money(expense.amount),
        "category_id": str(expense.category_id),
        "category_name": expense.category.name,
        "spent_at": expense.spent_at.astimezone(UTC).isoformat(),
    }


async def propose_create_expense(ctx: ToolContext, args: ProposeCreateExpenseArgs) -> str:
    category_id, category_name = await _resolve_category_id(ctx, args.category)
    if category_id is None or category_name is None:
        return await _unknown_category(ctx, args.category)

    try:
        spent_at = resolve_spent_at(args.spent_at)
        data = ExpenseCreate(
            category_id=category_id,
            description=_proper_case(args.description),
            amount=Decimal(str(args.amount)),
            spent_at=spent_at,
        )
    except ValueError as exc:  # `ValidationError` is a `ValueError`
        message = _validation_message(exc) if isinstance(exc, ValidationError) else str(exc)
        return _error(f"Invalid expense: {message}")

    payload = {
        "description": data.description,
        "amount": _money(data.amount),
        "category_id": str(category_id),
        "category_name": category_name,
        "spent_at": data.spent_at.astimezone(UTC).isoformat(),
    }
    return await _record(ctx, PendingActionType.CREATE_EXPENSE, payload)


async def propose_update_expense(ctx: ToolContext, args: ProposeUpdateExpenseArgs) -> str:
    try:
        expense_id = uuid.UUID(args.expense_id)
    except ValueError:
        return _error("expense_id is not a valid id. Look the expense up first.")
    try:
        expense = await ExpenseService(ctx.session).get_for_user(expense_id, ctx.user)
    except ExpenseNotFoundError:
        return _error("Expense not found. Look it up again; do not guess an id.")

    previous = _expense_values(expense)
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
        if args.spent_at is not None:
            changes["spent_at"] = resolve_spent_at(args.spent_at)

        # Validates every changed field with the REST schema's own rules.
        validated = ExpenseUpdate(**changes).model_dump(exclude_unset=True)
    except ValueError as exc:
        message = _validation_message(exc) if isinstance(exc, ValidationError) else str(exc)
        return _error(f"Invalid change: {message}")

    # Drop fields that already hold the requested value; what's left is the diff.
    if "description" in validated and validated["description"] == expense.description:
        del validated["description"]
    if "amount" in validated and validated["amount"] == expense.amount:
        del validated["amount"]
    if "spent_at" in validated and validated["spent_at"] == expense.spent_at:
        del validated["spent_at"]
    if not validated:
        return _error(
            "Nothing would change: the expense already has those values (or no new values "
            "were given). Ask the user what they want to change."
        )

    stored: dict[str, Any] = {}
    for field, value in validated.items():
        if field == "category_id":
            stored[field] = str(value)
        elif field == "amount":
            stored[field] = _money(value)
            proposed["amount"] = _money(value)
        elif field == "spent_at":
            stored[field] = value.astimezone(UTC).isoformat()
            proposed["spent_at"] = stored[field]
        else:
            stored[field] = value
            proposed["description"] = value

    payload = {
        "expense_id": str(expense.id),
        "changes": stored,
        "previous": previous,
        "proposed": proposed,
    }
    return await _record(ctx, PendingActionType.UPDATE_EXPENSE, payload)


def build_tools(ctx: ToolContext) -> list[BaseTool]:
    return [
        bind_tool(
            name="propose_create_expense",
            description=(
                "PROPOSE adding a new expense. Does NOT save anything: the user must "
                "confirm it on a card first. Needs a description, an amount (INR) and a "
                "category name from the user's categories; ask the user if any is missing."
            ),
            args_schema=ProposeCreateExpenseArgs,
            handler=propose_create_expense,
            ctx=ctx,
            handle_validation_error=True,
        ),
        bind_tool(
            name="propose_update_expense",
            description=(
                "PROPOSE editing an existing expense (description, amount, category or "
                "date). Does NOT save anything: the user must confirm it on a card first. "
                "Needs the exact expense_id (look the expense up first) and at least one "
                "field to change."
            ),
            args_schema=ProposeUpdateExpenseArgs,
            handler=propose_update_expense,
            ctx=ctx,
            handle_validation_error=True,
        ),
    ]
