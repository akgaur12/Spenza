"""The trusted context every tool closes over.

`ToolContext` is constructed once per run by `ai_assistant.service`/
`agent.runner` from the *authenticated request's* `CurrentUser` and
`AsyncSession` — never from anything LLM-supplied. Tool functions receive
it via closure (see `registry.build_tool_registry`), so `user`/`session`
can never appear in a tool's `args_schema` and are never fillable by the
model.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.users.models import User


@dataclass(frozen=True, slots=True)
class ToolContext:
    user: User
    session: AsyncSession
    # Where a `propose_*` tool attaches its proposal — the current chat and
    # the assistant message being produced. Server-set like `user`, never
    # model-fillable. Unset for read-only runs/tests that don't propose.
    chat_id: uuid.UUID | None = None
    message_id: uuid.UUID | None = None
