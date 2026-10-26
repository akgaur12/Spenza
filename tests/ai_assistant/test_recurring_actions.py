"""Propose -> confirm for recurring expenses: the `propose_*_recurring_*`
tools, confirm/cancel through the shared action endpoints, history state,
the `action_proposed` SSE event, and that nothing destructive is offered.
"""

import json
import uuid
from datetime import date
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, select

from src.modules.ai_assistant.models import AIPendingAction
from src.modules.ai_assistant.tools import recurring_actions
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.registry import build_tool_registry
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateRecurringExpenseArgs,
    ProposeUpdateRecurringExpenseArgs,
)
from src.modules.recurring_expenses.models import RecurringExpense
from tests.ai_assistant.conftest import InstallFakeModel
from tests.ai_assistant.fakes import FakeChatModel, FakeTurn
from tests.ai_assistant.helpers import (
    USER_A_SIGNUP,
    category_id_by_name,
    create_chat,
    create_recurring_expense,
    get_user,
    parse_sse,
)
from tests.ai_assistant.test_expense_actions import SessionFactory, setup_user_a
from tests.conftest import RecordingEmailBackend

EMAIL = USER_A_SIGNUP["email"]


async def propose(
    factory: SessionFactory, chat_id: str, tool: str, args: dict[str, Any]
) -> dict[str, Any]:
    async with factory() as session:
        user = await get_user(session, EMAIL)
        ctx = ToolContext(user=user, session=session, chat_id=uuid.UUID(chat_id))
        if tool == "create":
            raw = await recurring_actions.propose_create_recurring_expense(
                ctx, ProposeCreateRecurringExpenseArgs(**args)
            )
        else:
            raw = await recurring_actions.propose_update_recurring_expense(
                ctx, ProposeUpdateRecurringExpenseArgs(**args)
            )
    result: dict[str, Any] = json.loads(raw)
    return result


async def recurring_count(factory: SessionFactory) -> int:
    async with factory() as session:
        return (await session.scalar(select(func.count()).select_from(RecurringExpense))) or 0


async def action_count(factory: SessionFactory) -> int:
    async with factory() as session:
        return (await session.scalar(select(func.count()).select_from(AIPendingAction))) or 0


CREATE_ARGS = {
    "description": "netflix subscription",
    "amount": 649,
    "category": "Food",
    "frequency": "Monthly",
    "start_date": "2026-09-01",
}


async def test_propose_create_recurring_success_does_not_write(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(db_session_factory, str(chat["id"]), "create", CREATE_ARGS)

    assert result["status"] == "pending_confirmation"
    assert result["action_type"] == "create_recurring_expense"
    assert result["summary"] == {
        "description": "Netflix Subscription",
        "amount": "649.00",
        "category": "Food",
        "frequency": "monthly",
        "generation_mode": "auto",
        "start_date": "2026-09-01",
        "end_date": None,
    }
    assert result["recurring_expense_id"] is None
    assert await action_count(db_session_factory) == 1
    assert await recurring_count(db_session_factory) == 0


async def test_propose_create_recurring_defaults_start_to_today(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    args = {k: v for k, v in CREATE_ARGS.items() if k != "start_date"}

    result = await propose(db_session_factory, str(chat["id"]), "create", args)

    from datetime import datetime

    from src.core.timezone import APP_TIMEZONE

    assert result["summary"]["start_date"] == datetime.now(APP_TIMEZONE).date().isoformat()


async def test_propose_create_recurring_validation_errors(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    chat_id = str(chat["id"])

    bad_frequency = await propose(
        db_session_factory, chat_id, "create", {**CREATE_ARGS, "frequency": "fortnightly"}
    )
    bad_amount = await propose(db_session_factory, chat_id, "create", {**CREATE_ARGS, "amount": 0})
    bad_range = await propose(
        db_session_factory, chat_id, "create", {**CREATE_ARGS, "end_date": "2026-01-01"}
    )
    bad_date = await propose(
        db_session_factory, chat_id, "create", {**CREATE_ARGS, "start_date": "1st sept"}
    )
    bad_category = await propose(
        db_session_factory, chat_id, "create", {**CREATE_ARGS, "category": "Zzz Nope"}
    )

    assert "frequency" in bad_frequency["error"]
    assert "amount" in bad_amount["error"]
    assert "error" in bad_range
    assert "start_date" in bad_date["error"]
    assert "Food" in bad_category["available_categories"]
    assert await action_count(db_session_factory) == 0


async def test_confirm_create_recurring_creates_exactly_one(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    result = await propose(db_session_factory, str(chat["id"]), "create", CREATE_ARGS)
    url = f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm"

    first = await client.post(url)
    second = await client.post(url)

    assert first.status_code == 200, first.text
    data, again = first.json()["data"], second.json()["data"]
    assert data["action"]["status"] == "confirmed"
    assert data["expense"] is None
    recurring = data["recurring_expense"]
    assert recurring["description"] == "Netflix Subscription"
    assert recurring["frequency"] == "monthly"
    assert recurring["status"] == "active"
    assert recurring["start_date"] == "2026-09-01"
    assert data["action"]["recurring_expense_id"] == recurring["id"]
    assert again["recurring_expense"]["id"] == recurring["id"]
    assert await recurring_count(db_session_factory) == 1


async def test_propose_and_confirm_update_recurring(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    food = await category_id_by_name(client, "Food")
    existing = await create_recurring_expense(
        client, category_id=food, start_date="2026-09-01", description="Gym", amount="1000.00"
    )

    result = await propose(
        db_session_factory,
        str(chat["id"]),
        "update",
        {
            "recurring_expense_id": str(existing["id"]),
            "amount": 1200,
            "frequency": "quarterly",
            "end_date": "2027-09-01",
        },
    )

    assert result["previous"]["amount"] == "1000.00"
    assert result["previous"]["frequency"] == "monthly"
    assert result["summary"]["amount"] == "1200.00"
    assert result["summary"]["frequency"] == "quarterly"
    assert result["summary"]["end_date"] == "2027-09-01"
    assert result["summary"]["description"] == "Gym"
    # Not applied yet.
    before = await client.get(f"/api/v1/recurring-expenses/{existing['id']}")
    assert before.json()["data"]["amount"] == "1000.00"

    confirm = await client.post(f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm")

    assert confirm.status_code == 200, confirm.text
    recurring = confirm.json()["data"]["recurring_expense"]
    assert recurring["id"] == existing["id"]
    assert recurring["amount"] == "1200.00"
    assert recurring["frequency"] == "quarterly"
    assert recurring["end_date"] == "2027-09-01"
    assert await recurring_count(db_session_factory) == 1


async def test_propose_update_recurring_errors(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    chat_id = str(chat["id"])
    food = await category_id_by_name(client, "Food")
    existing = await create_recurring_expense(client, category_id=food, start_date="2026-09-01")
    rid = str(existing["id"])

    missing = await propose(
        db_session_factory,
        chat_id,
        "update",
        {"recurring_expense_id": str(uuid.uuid4()), "amount": 5},
    )
    no_change = await propose(
        db_session_factory, chat_id, "update", {"recurring_expense_id": rid, "frequency": "monthly"}
    )
    before_start = await propose(
        db_session_factory,
        chat_id,
        "update",
        {"recurring_expense_id": rid, "end_date": date(2026, 1, 1).isoformat()},
    )
    await client.patch(f"/api/v1/recurring-expenses/{rid}", json={"status": "cancelled"})
    cancelled = await propose(
        db_session_factory, chat_id, "update", {"recurring_expense_id": rid, "amount": 5}
    )

    assert "not found" in missing["error"].lower()
    assert "Nothing would change" in no_change["error"]
    assert "error" in before_start
    assert "cancelled" in cancelled["error"]
    assert await action_count(db_session_factory) == 0


async def test_other_users_recurring_expense_is_not_found(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    from tests.ai_assistant.helpers import login_user_b

    await login_user_b(client, email_backend)
    food = await category_id_by_name(client, "Food")
    others = await create_recurring_expense(client, category_id=food, start_date="2026-09-01")
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(
        db_session_factory,
        str(chat["id"]),
        "update",
        {"recurring_expense_id": str(others["id"]), "amount": 1},
    )

    assert "not found" in result["error"].lower()


async def test_tools_bound_only_with_flag_and_nothing_destructive(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    from tests.ai_assistant.helpers import login_user_a

    await login_user_a(client, email_backend)
    async with db_session_factory() as session:
        user = await get_user(session, EMAIL)
        ctx = ToolContext(user=user, session=session)
        off = {t.name for t in build_tool_registry(ctx)}
        on = {t.name for t in build_tool_registry(ctx, allow_expense_writes=True)}

    assert not {n for n in off if n.startswith("propose_")}
    proposals = {n for n in on if n.startswith("propose_")}
    assert proposals == {
        "propose_create_expense",
        "propose_update_expense",
        "propose_create_recurring_expense",
        "propose_update_recurring_expense",
        "propose_create_category",
        "propose_update_category",
    }
    destructive = ("delete", "remove", "pause", "resume", "cancel", "run_now")
    assert not [n for n in on if any(w in n for w in destructive)]


async def test_recurring_sse_event_and_history(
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
                            "name": "propose_create_recurring_expense",
                            "args": CREATE_ARGS,
                            "id": "call_1",
                        }
                    ]
                ),
                FakeTurn(text_chunks=["Please review and confirm the card below."]),
            ]
        )
    )

    response = await client.post(
        f"/api/v1/chats/{chat['id']}/messages", json={"message": "netflix 649 monthly food"}
    )

    events = parse_sse(response.text)
    assert "action_proposed" in [name for name, _ in events]
    proposed = dict(events)["action_proposed"]
    assert proposed["action_type"] == "create_recurring_expense"
    assert proposed["summary"]["frequency"] == "monthly"
    assert proposed["expense_id"] is None
    assert proposed["recurring_expense_id"] is None

    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    assistant = next(m for m in history if m["role"] == "assistant")
    assert assistant["actions"][0]["action_id"] == proposed["action_id"]
    assert assistant["actions"][0]["summary"]["frequency"] == "monthly"

    await client.post(f"/api/v1/ai-assistant/actions/{proposed['action_id']}/confirm")
    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    action = next(m for m in history if m["role"] == "assistant")["actions"][0]
    assert action["status"] == "confirmed"
    assert action["recurring_expense_id"] is not None
