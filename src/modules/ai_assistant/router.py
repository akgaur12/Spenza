"""`chat_router`: the AI expense assistant's chat/message API.

Every route requires authentication via `CurrentUser`. Chats are private
user data — ownership is always derived from `CurrentUser`, never accepted
from the request body/path, mirroring `expenses/router.py`'s design rule.

`POST .../messages` is the one route that talks to an LLM provider. Access
and rate limiting for it are per-user and opt-in — enforced by
`ChatService`/`AIAssistantPermissionService` against `ai_assistant_
permissions` (see `permissions.service`), not a route-level slowapi
decorator: a disabled user has no IP-keyed rate to limit, and each user's
limit is independently configurable by an admin. It's also the only route
that returns `text/event-stream` instead of the standard `SuccessResponse`
envelope.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse

from src.core.responses import SuccessResponse
from src.modules.ai_assistant.actions.schemas import ActionResultResponse, to_action_state
from src.modules.ai_assistant.actions.service import PendingActionService
from src.modules.ai_assistant.dependencies import get_chat_service, get_pending_action_service
from src.modules.ai_assistant.models import AIPendingAction
from src.modules.ai_assistant.schemas import (
    ChatCreate,
    ChatListResponse,
    ChatResponse,
    ChatUpdate,
    MessageCreate,
    MessageListResponse,
    to_chat_list_item,
    to_chat_response,
    to_message_response,
)
from src.modules.ai_assistant.service import ChatService
from src.modules.ai_assistant.streaming.sse import sse_response
from src.modules.categories.models import Category
from src.modules.categories.schemas import to_response as to_category_response
from src.modules.expenses.models import Expense
from src.modules.expenses.schemas import to_response as to_expense_response
from src.modules.recurring_expenses.models import RecurringExpense
from src.modules.recurring_expenses.schemas import to_response as to_recurring_response
from src.modules.users.dependencies import CurrentUser

chat_router = APIRouter(prefix="/api/v1/chats", tags=["chats"])


@chat_router.post(
    "",
    response_model=SuccessResponse[ChatResponse],
    status_code=status.HTTP_201_CREATED,
    summary="Create a new AI assistant chat",
)
async def create_chat(
    data: ChatCreate,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> SuccessResponse[ChatResponse]:
    chat = await chat_service.create_for_user(current_user, data)
    return SuccessResponse(message="Chat created", data=to_chat_response(chat))


@chat_router.get(
    "",
    response_model=SuccessResponse[ChatListResponse],
    summary="List the current user's chats, most recently updated first",
)
async def list_chats(
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
    search: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SuccessResponse[ChatListResponse]:
    rows, total = await chat_service.list_for_user(
        current_user, search=search, page=page, page_size=page_size
    )
    return SuccessResponse(
        message="OK",
        data=ChatListResponse(
            items=[to_chat_list_item(chat, count) for chat, count in rows], total=total
        ),
    )


@chat_router.get(
    "/{chat_id}",
    response_model=SuccessResponse[ChatResponse],
    summary="Get one of the current user's own chats",
)
async def get_chat(
    chat_id: uuid.UUID,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> SuccessResponse[ChatResponse]:
    chat = await chat_service.get_for_user(chat_id, current_user)
    return SuccessResponse(message="OK", data=to_chat_response(chat))


@chat_router.patch(
    "/{chat_id}",
    response_model=SuccessResponse[ChatResponse],
    summary="Rename one of the current user's own chats",
)
async def rename_chat(
    chat_id: uuid.UUID,
    data: ChatUpdate,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> SuccessResponse[ChatResponse]:
    chat = await chat_service.rename_for_user(chat_id, current_user, data)
    return SuccessResponse(message="Chat renamed", data=to_chat_response(chat))


@chat_router.delete(
    "/{chat_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Permanently delete one of the current user's own chats",
)
async def delete_chat(
    chat_id: uuid.UUID,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> None:
    await chat_service.delete_for_user(chat_id, current_user)


@chat_router.get(
    "/{chat_id}/messages",
    response_model=SuccessResponse[MessageListResponse],
    summary="List a chat's messages in chronological order",
)
async def list_messages(
    chat_id: uuid.UUID,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
) -> SuccessResponse[MessageListResponse]:
    messages, total = await chat_service.list_messages(
        chat_id, current_user, page=page, page_size=page_size
    )
    total_pages = -(-total // page_size) if total else 0
    actions = await chat_service.actions_for_messages(messages, current_user)
    return SuccessResponse(
        message="OK",
        data=MessageListResponse(
            items=[to_message_response(m, actions.get(m.id)) for m in messages],
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
        ),
    )


@chat_router.post(
    "/{chat_id}/messages",
    summary="Send a message and stream the assistant's response over SSE",
    description=(
        "Persists the message, then streams the agent's response as "
        "`text/event-stream`. See the module documentation for the named "
        "SSE events (`run_started`, `message_started`, `tool_started`, "
        "`tool_result`, `message_delta`, `message_completed`, "
        "`run_completed`, `run_failed`, `run_cancelled`), plus `action_proposed` "
        "when the assistant proposes an expense add/edit for the user to confirm."
    ),
)
async def send_message(
    chat_id: uuid.UUID,
    data: MessageCreate,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> StreamingResponse:
    prepared = await chat_service.prepare_run(chat_id, current_user, data)
    events = chat_service.stream_run(prepared, current_user)
    return sse_response(events)


@chat_router.post(
    "/{chat_id}/messages/{message_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Cancel an in-progress assistant response",
)
async def cancel_message(
    chat_id: uuid.UUID,
    message_id: uuid.UUID,
    current_user: CurrentUser,
    chat_service: Annotated[ChatService, Depends(get_chat_service)],
) -> None:
    await chat_service.cancel_run(chat_id, message_id, current_user)


# ── Expense-write proposals: confirm / cancel / restore ─────────────────────
# The assistant only ever *proposes*; `confirm` below is the single code path
# that writes. There is deliberately no delete route.

action_router = APIRouter(prefix="/api/v1/ai-assistant/actions", tags=["ai-assistant"])


def _action_result(
    action: AIPendingAction, record: Expense | RecurringExpense | Category | None
) -> ActionResultResponse:
    return ActionResultResponse(
        action=to_action_state(action),
        expense=(
            to_expense_response(record, record.category) if isinstance(record, Expense) else None
        ),
        recurring_expense=(
            to_recurring_response(record, record.category)
            if isinstance(record, RecurringExpense)
            else None
        ),
        category=to_category_response(record) if isinstance(record, Category) else None,
    )


@action_router.get(
    "/{action_id}",
    response_model=SuccessResponse[ActionResultResponse],
    summary="Get a proposed action's current state (e.g. after a page reload)",
)
async def get_action(
    action_id: uuid.UUID,
    current_user: CurrentUser,
    service: Annotated[PendingActionService, Depends(get_pending_action_service)],
) -> SuccessResponse[ActionResultResponse]:
    action, expense = await service.get_state(action_id, current_user)
    return SuccessResponse(message="OK", data=_action_result(action, expense))


@action_router.post(
    "/{action_id}/confirm",
    response_model=SuccessResponse[ActionResultResponse],
    summary="Confirm a proposed expense add/edit and apply it",
    description=(
        "Idempotent: confirming an already-confirmed action returns the same "
        "result without writing again. Requires the user's `can_modify_expenses` "
        "permission (403 otherwise)."
    ),
)
async def confirm_action(
    action_id: uuid.UUID,
    current_user: CurrentUser,
    service: Annotated[PendingActionService, Depends(get_pending_action_service)],
) -> SuccessResponse[ActionResultResponse]:
    action, expense = await service.confirm(action_id, current_user)
    return SuccessResponse(message="Action confirmed", data=_action_result(action, expense))


@action_router.post(
    "/{action_id}/cancel",
    response_model=SuccessResponse[ActionResultResponse],
    summary="Dismiss a proposed expense add/edit without applying it",
)
async def cancel_action(
    action_id: uuid.UUID,
    current_user: CurrentUser,
    service: Annotated[PendingActionService, Depends(get_pending_action_service)],
) -> SuccessResponse[ActionResultResponse]:
    action = await service.cancel(action_id, current_user)
    return SuccessResponse(message="Action cancelled", data=_action_result(action, None))
