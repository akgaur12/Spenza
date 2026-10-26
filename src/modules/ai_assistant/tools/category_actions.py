"""Category write *proposal* tools — the same propose -> confirm flow as
`expense_actions`. Confirming goes through `CategoryService` (see
`actions.service`), so name rules and uniqueness apply unchanged.

Only the user's OWN categories can be created or edited; system categories
are read-only (an admin manages those). There is no delete tool.
"""

from typing import Any

from langchain_core.tools import BaseTool
from pydantic import ValidationError

from src.core.exceptions import AppError
from src.modules.ai_assistant.enums import PendingActionType
from src.modules.ai_assistant.tools.binding import bind_tool
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.expense_actions import (
    _error,
    _proper_case,
    _record,
    _validation_message,
)
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateCategoryArgs,
    ProposeUpdateCategoryArgs,
)
from src.modules.categories.models import Category
from src.modules.categories.schemas import CategoryCreate, CategoryUpdate
from src.modules.categories.service import CategoryService


def _problem(exc: Exception) -> str:
    return _validation_message(exc) if isinstance(exc, ValidationError) else str(exc)


def _clean_icon(icon: str | None) -> str | None:
    icon = icon.strip() if icon else None
    return icon or None


async def _visible_named(ctx: ToolContext, name: str) -> Category | None:
    """Exact (case-insensitive) match among every category the user can see."""
    matches = await CategoryService(ctx.session).list_for_user(ctx.user, search=name)
    return next((c for c in matches if c.name.lower() == name.strip().lower()), None)


async def propose_create_category(ctx: ToolContext, args: ProposeCreateCategoryArgs) -> str:
    try:
        data = CategoryCreate(name=_proper_case(args.name), icon=_clean_icon(args.icon))
        existing = await _visible_named(ctx, data.name)
        if existing is not None:
            return _error(
                f"A category named {existing.name!r} already exists. Use it instead of "
                "creating another."
            )
        await CategoryService(ctx.session).ensure_name_available_for_user(ctx.user, data.name)
    except AppError as exc:
        return _error(f"Can't create this category: {exc.message}")
    except ValueError as exc:
        return _error(f"Invalid category: {_problem(exc)}")

    return await _record(
        ctx, PendingActionType.CREATE_CATEGORY, {"name": data.name, "icon": data.icon}
    )


async def propose_update_category(ctx: ToolContext, args: ProposeUpdateCategoryArgs) -> str:
    service = CategoryService(ctx.session)
    category = await _visible_named(ctx, args.category_name)
    if category is None:
        mine = [c.name for c in await service.list_for_user(ctx.user, search=None) if c.user_id]
        return _error(
            f"No category named {args.category_name!r}. Ask the user which of their own "
            "categories to edit.",
            editable_categories=mine,
        )
    if category.user_id is None:
        return _error(
            f"{category.name!r} is a built-in category and can't be edited from the "
            "assistant. The user can create their own category instead."
        )

    changes: dict[str, Any] = {}
    try:
        if args.new_name is not None:
            changes["name"] = _proper_case(args.new_name)
        if args.icon is not None:
            changes["icon"] = _clean_icon(args.icon)
        validated = CategoryUpdate(**changes).model_dump(exclude_unset=True)
        if "name" in validated and validated["name"] != category.name:
            clash = await _visible_named(ctx, validated["name"])
            if clash is not None and clash.id != category.id:
                return _error(f"A category named {clash.name!r} already exists.")
            await service.ensure_name_available_for_user(
                ctx.user, validated["name"], exclude_id=category.id
            )
    except AppError as exc:
        return _error(f"Can't make this change: {exc.message}")
    except ValueError as exc:
        return _error(f"Invalid change: {_problem(exc)}")

    current = {"name": category.name, "icon": category.icon}
    validated = {k: v for k, v in validated.items() if v != current[k]}
    if not validated:
        return _error(
            "Nothing would change: the category already has those values (or no new values "
            "were given). Ask the user what they want to change."
        )

    payload = {
        "category_id": str(category.id),
        "changes": validated,
        "previous": current,
        "proposed": {**current, **validated},
    }
    return await _record(ctx, PendingActionType.UPDATE_CATEGORY, payload)


def build_tools(ctx: ToolContext) -> list[BaseTool]:
    return [
        bind_tool(
            name="propose_create_category",
            description=(
                "PROPOSE creating a new custom category. Only when the user explicitly asks "
                "for a new category. Does NOT save anything: the user must confirm it on a "
                "card first."
            ),
            args_schema=ProposeCreateCategoryArgs,
            handler=propose_create_category,
            ctx=ctx,
            handle_validation_error=True,
        ),
        bind_tool(
            name="propose_update_category",
            description=(
                "PROPOSE renaming or changing the icon of one of the user's OWN custom "
                "categories (not built-in ones). Does NOT save anything: the user must "
                "confirm it on a card first."
            ),
            args_schema=ProposeUpdateCategoryArgs,
            handler=propose_update_category,
            ctx=ctx,
            handle_validation_error=True,
        ),
    ]
