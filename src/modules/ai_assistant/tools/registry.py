"""Central tool registry: aggregates every domain's tools for one run,
bound to that run's trusted `ToolContext`.

`build_tool_registry(ctx)` is the only function `agent.graph` calls — it
never imports a domain tool module directly, so adding a new tool category
never touches the graph.
"""

from langchain_core.tools import BaseTool

from src.modules.ai_assistant.tools import (
    analytics,
    categories,
    category_actions,
    expense_actions,
    expenses,
    recurring,
    recurring_actions,
    reports,
)
from src.modules.ai_assistant.tools.context import ToolContext


def build_tool_registry(ctx: ToolContext, *, allow_expense_writes: bool = False) -> list[BaseTool]:
    """`allow_expense_writes` is the user's `can_modify_expenses` flag: when
    False the `propose_*` tools are simply not part of the registry, so the
    model is never even offered them.
    """
    tools = [
        *expenses.build_tools(ctx),
        *analytics.build_tools(ctx),
        *categories.build_tools(ctx),
        *recurring.build_tools(ctx),
        *reports.build_tools(ctx),
    ]
    if allow_expense_writes:
        tools.extend(expense_actions.build_tools(ctx))
        tools.extend(recurring_actions.build_tools(ctx))
        tools.extend(category_actions.build_tools(ctx))
    return tools
