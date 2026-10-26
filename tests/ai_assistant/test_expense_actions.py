"""Propose -> confirm expense writes: the `propose_*` tools, the
confirm/cancel/get endpoints, the per-user write flag, the
`action_proposed` SSE event, and the guarantee that nothing can delete.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from httpx import AsyncClient
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGenerationChunk
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.app_config import settings
from src.modules.ai_assistant.agent.prompts import build_system_message
from src.modules.ai_assistant.models import AIAssistantPermission, AIPendingAction
from src.modules.ai_assistant.providers.factory import LLMFactory
from src.modules.ai_assistant.tools import expense_actions
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.registry import build_tool_registry
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateExpenseArgs,
    ProposeUpdateExpenseArgs,
)
from src.modules.expenses.models import Expense
from tests.ai_assistant.conftest import InstallFakeModel
from tests.ai_assistant.fakes import FakeChatModel, FakeTurn
from tests.ai_assistant.helpers import (
    USER_A_SIGNUP,
    USER_B_SIGNUP,
    category_id_by_name,
    create_chat,
    create_expense,
    get_user,
    login_user_a,
    login_user_b,
    parse_sse,
    switch_to_user_a,
)
from tests.conftest import RecordingEmailBackend

SessionFactory = async_sessionmaker[AsyncSession]


async def grant_writes(
    factory: SessionFactory, email: str, *, enabled: bool = True, can_modify: bool = True
) -> None:
    async with factory() as session:
        user = await get_user(session, email)
        session.add(
            AIAssistantPermission(user_id=user.id, enabled=enabled, can_modify_expenses=can_modify)
        )
        await session.commit()


async def propose(
    factory: SessionFactory, email: str, chat_id: str, tool: str, args: dict[str, Any]
) -> dict[str, Any]:
    """Runs a propose tool exactly as the agent would, returning its JSON."""
    async with factory() as session:
        user = await get_user(session, email)
        ctx = ToolContext(user=user, session=session, chat_id=uuid.UUID(chat_id))
        if tool == "create":
            raw = await expense_actions.propose_create_expense(
                ctx, ProposeCreateExpenseArgs(**args)
            )
        else:
            raw = await expense_actions.propose_update_expense(
                ctx, ProposeUpdateExpenseArgs(**args)
            )
    result: dict[str, Any] = json.loads(raw)
    return result


async def action_count(factory: SessionFactory) -> int:
    async with factory() as session:
        return (await session.scalar(select(func.count()).select_from(AIPendingAction))) or 0


async def expense_count(factory: SessionFactory) -> int:
    async with factory() as session:
        return (await session.scalar(select(func.count()).select_from(Expense))) or 0


async def setup_user_a(
    client: AsyncClient, email_backend: RecordingEmailBackend, factory: SessionFactory
) -> dict[str, object]:
    await login_user_a(client, email_backend)
    await grant_writes(factory, USER_A_SIGNUP["email"])
    return await create_chat(client)


# ── propose_create_expense ────────────────────────────────────────────────


async def test_propose_create_success_does_not_write(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {"description": "Lunch", "amount": 250, "category": "Food", "spent_at": "2026-03-05"},
    )

    assert result["status"] == "pending_confirmation"
    assert result["summary"]["description"] == "Lunch"
    assert result["summary"]["amount"] == "250.00"
    assert result["summary"]["category"] == "Food"
    assert "previous" not in result
    assert await action_count(db_session_factory) == 1
    assert await expense_count(db_session_factory) == 0  # nothing saved yet


async def test_propose_create_unknown_category_lists_categories(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {"description": "Thing", "amount": 10, "category": "Zzz Nonexistent"},
    )

    assert "error" in result
    assert "Food" in result["available_categories"]
    assert await action_count(db_session_factory) == 0


@pytest.mark.parametrize("amount", [0, -5, 1234567890123.0, 10.123])
async def test_propose_create_invalid_amount(
    amount: float,
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {"description": "Lunch", "amount": amount, "category": "Food"},
    )

    assert "amount" in result["error"]
    assert await action_count(db_session_factory) == 0


async def test_propose_create_blank_description_and_bad_date(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    base = {"amount": 10, "category": "Food"}

    blank = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {**base, "description": "   "},
    )
    bad_date = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {**base, "description": "Lunch", "spent_at": "last friday"},
    )

    assert "description" in blank["error"]
    assert "spent_at" in bad_date["error"]


async def test_propose_create_missing_fields_returns_error_to_model(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    await setup_user_a(client, email_backend, db_session_factory)
    async with db_session_factory() as session:
        user = await get_user(session, USER_A_SIGNUP["email"])
        ctx = ToolContext(user=user, session=session, chat_id=uuid.uuid4())
        tool = next(
            t
            for t in build_tool_registry(ctx, allow_expense_writes=True)
            if t.name == "propose_create_expense"
        )
        # Through the real tool entrypoint: a missing field must come back
        # as a readable result, not an exception.
        result = await tool.ainvoke({"description": "Lunch"})

    assert "amount" in result
    assert "category" in result


async def test_propose_create_spent_at_defaults_to_now_and_reads_user_timezone(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    args = {"description": "Tea", "amount": 20, "category": "Food"}

    default = await propose(
        db_session_factory, USER_A_SIGNUP["email"], str(chat["id"]), "create", args
    )
    explicit = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {**args, "spent_at": "2026-03-05T09:30:00"},  # naive -> APP_TIMEZONE
    )

    assert abs(
        datetime.fromisoformat(default["summary"]["spent_at"]) - datetime.now(UTC)
    ) < timedelta(seconds=30)
    from src.core.timezone import APP_TIMEZONE

    expected = datetime(2026, 3, 5, 9, 30, tzinfo=APP_TIMEZONE)
    assert datetime.fromisoformat(explicit["summary"]["spent_at"]) == expected


# ── propose_update_expense ────────────────────────────────────────────────


async def _seed_expense(client: AsyncClient) -> str:
    food = await category_id_by_name(client, "Food")
    return await create_expense(
        client,
        category_id=food,
        spent_at=datetime(2026, 3, 5, 12, tzinfo=UTC),
        description="Lunch",
        amount="250.00",
    )


async def test_propose_update_success_stores_previous_and_proposed(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    expense_id = await _seed_expense(client)

    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "update",
        {"expense_id": expense_id, "amount": 300, "category": "Travel"},
    )

    assert result["status"] == "pending_confirmation"
    assert result["previous"]["amount"] == "250.00"
    assert result["previous"]["category"] == "Food"
    assert result["summary"]["amount"] == "300.00"
    assert result["summary"]["category"] == "Travel"
    assert result["summary"]["description"] == "Lunch"  # untouched fields carried over
    assert result["expense_id"] == expense_id
    # Not applied yet.
    response = await client.get(f"/api/v1/expenses/{expense_id}")
    assert response.json()["data"]["amount"] == "250.00"


async def test_propose_update_other_users_expense_is_not_found(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    await login_user_b(client, email_backend)
    others_expense = await _seed_expense(client)
    chat = await setup_user_a(client, email_backend, db_session_factory)  # logs in as A

    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "update",
        {"expense_id": others_expense, "amount": 1},
    )

    assert "not found" in result["error"].lower()
    assert await action_count(db_session_factory) == 0


async def test_propose_update_invalid_id_and_no_changes(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    expense_id = await _seed_expense(client)
    email, chat_id = USER_A_SIGNUP["email"], str(chat["id"])

    bad_id = await propose(
        db_session_factory, email, chat_id, "update", {"expense_id": "nope", "amount": 1}
    )
    no_fields = await propose(
        db_session_factory, email, chat_id, "update", {"expense_id": expense_id}
    )
    same_values = await propose(
        db_session_factory,
        email,
        chat_id,
        "update",
        {"expense_id": expense_id, "amount": 250, "description": "Lunch", "category": "Food"},
    )

    assert "error" in bad_id
    assert "Nothing would change" in no_fields["error"]
    assert "Nothing would change" in same_values["error"]
    assert await action_count(db_session_factory) == 0


# ── confirm / cancel / get ────────────────────────────────────────────────


async def _pending_create(
    client: AsyncClient, email_backend: RecordingEmailBackend, factory: SessionFactory
) -> str:
    chat = await setup_user_a(client, email_backend, factory)
    result = await propose(
        factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "create",
        {"description": "Lunch", "amount": 250, "category": "Food", "spent_at": "2026-03-05"},
    )
    action_id: str = result["proposal_id"]
    return action_id


async def test_confirm_creates_exactly_one_expense_and_is_idempotent(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    url = f"/api/v1/ai-assistant/actions/{action_id}/confirm"

    first = await client.post(url)
    second = await client.post(url)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    first_data, second_data = first.json()["data"], second.json()["data"]
    assert first_data["action"]["status"] == "confirmed"
    assert first_data["expense"]["description"] == "Lunch"
    assert first_data["expense"]["amount"] == "250.00"
    assert first_data["expense"]["category"]["name"] == "Food"
    assert second_data["expense"]["id"] == first_data["expense"]["id"]
    assert await expense_count(db_session_factory) == 1


async def test_confirm_update_applies_changes(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    expense_id = await _seed_expense(client)
    result = await propose(
        db_session_factory,
        USER_A_SIGNUP["email"],
        str(chat["id"]),
        "update",
        {"expense_id": expense_id, "amount": 300, "category": "Travel"},
    )

    response = await client.post(f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm")

    assert response.status_code == 200, response.text
    expense = response.json()["data"]["expense"]
    assert expense["id"] == expense_id
    assert expense["amount"] == "300.00"
    assert expense["category"]["name"] == "Travel"
    assert expense["description"] == "Lunch"
    assert await expense_count(db_session_factory) == 1


async def test_confirm_expired_action_rejected(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    async with db_session_factory() as session:
        await session.execute(
            update(AIPendingAction).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()

    response = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/confirm")

    assert response.status_code == 409
    assert response.json()["error_code"] == "AI_ACTION_EXPIRED"
    assert await expense_count(db_session_factory) == 0
    state = await client.get(f"/api/v1/ai-assistant/actions/{action_id}")
    assert state.json()["data"]["action"]["status"] == "expired"


async def test_confirm_cancelled_action_rejected(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)

    cancel = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/cancel")
    cancel_again = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/cancel")
    confirm = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/confirm")

    assert cancel.status_code == 200
    assert cancel.json()["data"]["action"]["status"] == "cancelled"
    assert cancel_again.status_code == 200  # idempotent
    assert confirm.status_code == 409
    assert confirm.json()["error_code"] == "AI_ACTION_NOT_PENDING"
    assert await expense_count(db_session_factory) == 0


async def test_cannot_cancel_confirmed_action(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    await client.post(f"/api/v1/ai-assistant/actions/{action_id}/confirm")

    response = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/cancel")

    assert response.status_code == 409


async def test_other_users_action_is_not_found(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    await login_user_b(client, email_backend)
    await grant_writes(db_session_factory, USER_B_SIGNUP["email"])

    for method, suffix in (("post", "/confirm"), ("post", "/cancel"), ("get", "")):
        response = await getattr(client, method)(
            f"/api/v1/ai-assistant/actions/{action_id}{suffix}"
        )
        assert response.status_code == 404, (suffix, response.text)

    await switch_to_user_a(client)
    state = await client.get(f"/api/v1/ai-assistant/actions/{action_id}")
    assert state.json()["data"]["action"]["status"] == "pending"
    assert await expense_count(db_session_factory) == 0


async def test_confirm_fails_cleanly_when_category_deleted_meanwhile(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    async with db_session_factory() as session:
        from src.modules.categories.models import Category

        await session.execute(update(Category).values(is_active=False))
        await session.commit()

    response = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/confirm")

    assert response.status_code == 409
    assert response.json()["error_code"] == "AI_ACTION_FAILED"
    state = await client.get(f"/api/v1/ai-assistant/actions/{action_id}")
    assert state.json()["data"]["action"]["status"] == "failed"
    assert await expense_count(db_session_factory) == 0


# ── permission flag ───────────────────────────────────────────────────────


async def test_confirm_forbidden_when_flag_off_but_state_still_readable(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    action_id = await _pending_create(client, email_backend, db_session_factory)
    async with db_session_factory() as session:
        await session.execute(update(AIAssistantPermission).values(can_modify_expenses=False))
        await session.commit()

    confirm = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/confirm")
    state = await client.get(f"/api/v1/ai-assistant/actions/{action_id}")
    cancel = await client.post(f"/api/v1/ai-assistant/actions/{action_id}/cancel")

    assert confirm.status_code == 403
    assert confirm.json()["error_code"] == "AI_EXPENSE_MODIFICATION_DISABLED"
    assert state.status_code == 200
    assert cancel.status_code == 200
    assert await expense_count(db_session_factory) == 0


async def test_confirm_forbidden_for_user_with_no_permission_row(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    await login_user_a(client, email_backend)

    response = await client.post(f"/api/v1/ai-assistant/actions/{uuid.uuid4()}/confirm")

    assert response.status_code == 403


async def test_write_tools_only_bound_when_flag_on(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await login_user_a(client, email_backend)
    async with db_session_factory() as session:
        user = await get_user(session, USER_A_SIGNUP["email"])
        ctx = ToolContext(user=user, session=session)
        off = {t.name for t in build_tool_registry(ctx)}
        on = {t.name for t in build_tool_registry(ctx, allow_expense_writes=True)}

    assert not {n for n in off if n.startswith("propose_")}
    assert {"propose_create_expense", "propose_update_expense"} <= on

    # End to end: what ChatService actually binds, flag off then on.
    bound: list[list[str]] = []

    class Recording(FakeChatModel):
        seen: ClassVar[list[str]] = []

        async def _astream(  # type: ignore[override]
            self, messages: list[BaseMessage], *args: Any, **kwargs: Any
        ) -> AsyncIterator[ChatGenerationChunk]:
            self.seen.append(str(messages[0].content))
            async for chunk in super()._astream(messages, *args, **kwargs):
                yield chunk

    Recording.seen = []
    model = Recording(turns=[FakeTurn(text_chunks=["a"]), FakeTurn(text_chunks=["b"])])

    def fake_create(provider: object, name: object, *, tools: Any = None) -> Any:
        bound.append([t.name for t in tools or []])
        from src.modules.ai_assistant.providers.capabilities import ProviderCapabilities

        return model, ProviderCapabilities(
            streaming=True, tool_calling=True, structured_output=True
        )

    monkeypatch.setattr(LLMFactory, "create", fake_create)
    chat = await create_chat(client)
    await client.post(f"/api/v1/chats/{chat['id']}/messages", json={"message": "hi"})
    await grant_writes(db_session_factory, USER_A_SIGNUP["email"])
    await client.post(f"/api/v1/chats/{chat['id']}/messages", json={"message": "hi again"})

    # prepare_run also calls create(tools=[]) first; the run itself is the last call each time.
    run_bindings = [b for b in bound if b]
    assert not any(n.startswith("propose_") for n in run_bindings[0])
    assert {"propose_create_expense", "propose_update_expense"} <= set(run_bindings[1])
    assert "You are read-only for this user" in model.seen[0]
    assert "PROPOSE" in model.seen[1]
    assert "You are read-only for this user" not in model.seen[1]


def test_prompt_rules_follow_flag() -> None:
    read_only = str(build_system_message().content)
    writes = str(build_system_message(allow_expense_writes=True).content)

    assert "You are read-only for this user" in read_only
    assert "Today is" not in read_only
    assert "never delete" in writes.lower() or "never delete anything" in writes.lower()
    assert "Never say an expense" in writes
    assert "Today is" in writes
    # Scope and no-leak rules survive in both modes.
    for prompt in (read_only, writes):
        assert "Scope" in prompt
        assert "Never mention the names of your tools" in prompt


# ── limits ────────────────────────────────────────────────────────────────


async def test_pending_cap_and_per_minute_rate_limit(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    args = {"description": "Tea", "amount": 20, "category": "Food"}
    email, chat_id = USER_A_SIGNUP["email"], str(chat["id"])

    monkeypatch.setattr(settings, "AI_MAX_PENDING_ACTIONS_PER_USER", 2)
    for _ in range(2):
        assert "proposal_id" in await propose(db_session_factory, email, chat_id, "create", args)
    capped = await propose(db_session_factory, email, chat_id, "create", args)
    assert "too many unconfirmed" in capped["error"]

    monkeypatch.setattr(settings, "AI_MAX_PENDING_ACTIONS_PER_USER", 100)
    monkeypatch.setattr(settings, "AI_ACTION_PROPOSALS_PER_MINUTE", 2)
    limited = await propose(db_session_factory, email, chat_id, "create", args)
    assert "Too many proposals" in limited["error"]


async def test_stale_pending_actions_free_up_the_cap(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    args = {"description": "Tea", "amount": 20, "category": "Food"}
    email, chat_id = USER_A_SIGNUP["email"], str(chat["id"])
    monkeypatch.setattr(settings, "AI_MAX_PENDING_ACTIONS_PER_USER", 1)
    await propose(db_session_factory, email, chat_id, "create", args)
    async with db_session_factory() as session:
        await session.execute(
            update(AIPendingAction).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await session.commit()

    result = await propose(db_session_factory, email, chat_id, "create", args)

    assert "proposal_id" in result
    async with db_session_factory() as session:
        statuses = (await session.scalars(select(AIPendingAction.status))).all()
    assert sorted(s.value for s in statuses) == ["expired", "pending"]


# ── SSE + history ─────────────────────────────────────────────────────────


async def test_action_proposed_sse_event_and_history(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
    install_fake_model: InstallFakeModel,
) -> None:
    await setup_user_a(client, email_backend, db_session_factory)
    chat = await create_chat(client)
    install_fake_model(
        FakeChatModel(
            turns=[
                FakeTurn(
                    tool_calls=[
                        {
                            "name": "propose_create_expense",
                            "args": {"description": "Lunch", "amount": 250, "category": "Food"},
                            "id": "call_1",
                        }
                    ]
                ),
                FakeTurn(text_chunks=["Please review and confirm the card."]),
            ]
        )
    )

    response = await client.post(
        f"/api/v1/chats/{chat['id']}/messages", json={"message": "add lunch 250 food"}
    )

    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names == [
        "run_started",
        "message_started",
        "tool_started",
        "tool_result",
        "action_proposed",
        "message_delta",
        "message_completed",
        "run_completed",
    ]
    proposed = dict(events)["action_proposed"]
    assert set(proposed) >= {"action_id", "action_type", "summary", "expires_at"}
    assert proposed["action_type"] == "create_expense"
    assert proposed["summary"] == {
        "description": "Lunch",
        "amount": "250.00",
        "category": "Food",
        "spent_at": proposed["summary"]["spent_at"],
    }
    assert "previous" not in proposed
    assert dict(events)["tool_result"]["status"] == "ok"

    # Reload: the assistant message carries the card with its live status.
    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    assistant = next(m for m in history if m["role"] == "assistant")
    user_msg = next(m for m in history if m["role"] == "user")
    assert user_msg["actions"] == []
    assert [a["action_id"] for a in assistant["actions"]] == [proposed["action_id"]]
    assert assistant["actions"][0]["status"] == "pending"

    await client.post(f"/api/v1/ai-assistant/actions/{proposed['action_id']}/confirm")
    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    assistant = next(m for m in history if m["role"] == "assistant")
    assert assistant["actions"][0]["status"] == "confirmed"
    assert assistant["actions"][0]["expense_id"] is not None


async def test_refused_proposal_emits_no_action_event(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
    install_fake_model: InstallFakeModel,
) -> None:
    await setup_user_a(client, email_backend, db_session_factory)
    chat = await create_chat(client)
    install_fake_model(
        FakeChatModel(
            turns=[
                FakeTurn(
                    tool_calls=[
                        {
                            "name": "propose_create_expense",
                            "args": {"description": "X", "amount": 5, "category": "Nope"},
                            "id": "call_1",
                        }
                    ]
                ),
                FakeTurn(text_chunks=["Which category?"]),
            ]
        )
    )

    response = await client.post(f"/api/v1/chats/{chat['id']}/messages", json={"message": "add x"})

    events = parse_sse(response.text)
    assert "action_proposed" not in [name for name, _ in events]
    assert dict(events)["tool_result"]["status"] == "error"
    assert await action_count(db_session_factory) == 0


# ── no delete ─────────────────────────────────────────────────────────────


async def test_no_delete_tool_or_endpoint_exists(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    from src.app import app
    from src.modules.ai_assistant.enums import PendingActionType

    await login_user_a(client, email_backend)
    async with db_session_factory() as session:
        user = await get_user(session, USER_A_SIGNUP["email"])
        names = {
            t.name
            for t in build_tool_registry(
                ToolContext(user=user, session=session), allow_expense_writes=True
            )
        }
    assert not [n for n in names if "delete" in n or "remove" in n]
    assert {t.value for t in PendingActionType} == {
        "create_expense",
        "update_expense",
        "create_recurring_expense",
        "update_recurring_expense",
        "create_category",
        "update_category",
    }

    paths = app.openapi()["paths"]
    action_routes = [
        (path, sorted(m.upper() for m in ops))
        for path, ops in paths.items()
        if path.startswith("/api/v1/ai-assistant/actions")
    ]
    assert {p for p, _ in action_routes} == {
        "/api/v1/ai-assistant/actions/{action_id}",
        "/api/v1/ai-assistant/actions/{action_id}/confirm",
        "/api/v1/ai-assistant/actions/{action_id}/cancel",
    }
    assert all("DELETE" not in methods for _, methods in action_routes)
    # Nothing under the assistant's API deletes an expense either.
    assert not [p for p in paths if p.startswith("/api/v1/ai-assistant") and "delete" in p]


# ── admin flag ────────────────────────────────────────────────────────────


async def test_admin_can_set_and_read_can_modify_expenses(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    from tests.ai_assistant.helpers import (
        login_as_admin,
        login_as_target,
        patch_ai_assistant_permission,
        register_target,
        switch_to_admin,
    )

    await login_as_admin(client, email_backend, db_session_factory)
    target_id = await register_target(client, email_backend)

    default = await client.get(f"/api/v1/admin/users/{target_id}/ai-assistant")
    updated = await patch_ai_assistant_permission(
        client, target_id, enabled=True, can_modify_expenses=True
    )

    assert default.json()["data"]["can_modify_expenses"] is False
    assert updated["can_modify_expenses"] is True
    await login_as_target(client)
    me = await client.get("/api/users/me")
    assert me.json()["data"]["ai_assistant"]["can_modify_expenses"] is True
    await switch_to_admin(client)


async def test_description_is_saved_in_proper_case(
    client: AsyncClient,
    email_backend: RecordingEmailBackend,
    db_session_factory: SessionFactory,
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    email, chat_id = USER_A_SIGNUP["email"], str(chat["id"])

    created = await propose(
        db_session_factory,
        email,
        chat_id,
        "create",
        {"description": "gaming subscription", "amount": 499, "category": "Food"},
    )
    keeps_casing = await propose(
        db_session_factory,
        email,
        chat_id,
        "create",
        {"description": "upi to iPhone  store", "amount": 5, "category": "Food"},
    )
    expense_id = await _seed_expense(client)
    updated = await propose(
        db_session_factory,
        email,
        chat_id,
        "update",
        {"expense_id": expense_id, "description": "gaming"},
    )

    assert created["summary"]["description"] == "Gaming Subscription"
    assert keeps_casing["summary"]["description"] == "Upi To iPhone Store"
    assert updated["summary"]["description"] == "Gaming"
