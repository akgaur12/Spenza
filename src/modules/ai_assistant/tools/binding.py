"""Binds a tool-handler coroutine and its `args_schema` to one run's
`ToolContext`, producing a LangChain `BaseTool` the model can call.

Every domain module in `tools/` uses this so it only has to write the
handler logic (a plain `async def handler(ctx, args) -> str`) — never the
LangChain tool-construction boilerplate, and never a `user`/`session`
parameter the model could fill in itself.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ValidationError

from src.modules.ai_assistant.tools.context import ToolContext


def _describe_validation_error(exc: ValidationError) -> str:
    """A model-readable result for bad/missing arguments — LangChain's own
    `handle_validation_error=True` output omits which fields were wrong.
    """
    problems = "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}" for e in exc.errors()
    )
    return json.dumps(
        {"error": f"Invalid arguments ({problems}). Ask the user for any missing detail."}
    )


def bind_tool(
    *,
    name: str,
    description: str,
    args_schema: type[BaseModel],
    handler: Callable[[ToolContext, Any], Awaitable[str]],
    ctx: ToolContext,
    handle_validation_error: bool = False,
) -> BaseTool:
    async def _run(**kwargs: Any) -> str:
        return await handler(ctx, args_schema(**kwargs))

    return StructuredTool.from_function(
        name=name,
        description=description,
        args_schema=args_schema,
        coroutine=_run,
        handle_validation_error=_describe_validation_error if handle_validation_error else False,
    )
