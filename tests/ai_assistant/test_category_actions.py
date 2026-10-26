"""Propose -> confirm for categories: create and rename the user's own
categories only. System categories stay read-only, nothing is deleted, and
nothing is written until the user confirms.
"""

import json
import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import func, select

from src.modules.ai_assistant.models import AIPendingAction
from src.modules.ai_assistant.tools import category_actions
from src.modules.ai_assistant.tools.context import ToolContext
from src.modules.ai_assistant.tools.schemas import (
    ProposeCreateCategoryArgs,
    ProposeUpdateCategoryArgs,
)
from src.modules.categories.models import Category
from tests.ai_assistant.conftest import InstallFakeModel
from tests.ai_assistant.fakes import FakeChatModel, FakeTurn
from tests.ai_assistant.helpers import USER_A_SIGNUP, create_chat, get_user, parse_sse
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
            raw = await category_actions.propose_create_category(
                ctx, ProposeCreateCategoryArgs(**args)
            )
        else:
            raw = await category_actions.propose_update_category(
                ctx, ProposeUpdateCategoryArgs(**args)
            )
    result: dict[str, Any] = json.loads(raw)
    return result


async def custom_categories(factory: SessionFactory) -> list[Category]:
    async with factory() as session:
        rows = await session.scalars(select(Category).where(Category.user_id.is_not(None)))
        return list(rows.all())


async def action_count(factory: SessionFactory) -> int:
    async with factory() as session:
        return (await session.scalar(select(func.count()).select_from(AIPendingAction))) or 0


async def test_propose_create_category_proper_cases_and_does_not_write(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)

    result = await propose(
        db_session_factory, str(chat["id"]), "create", {"name": "gym stuff", "icon": "🏋️"}
    )

    assert result["status"] == "pending_confirmation"
    assert result["action_type"] == "create_category"
    assert result["summary"] == {"name": "Gym Stuff", "icon": "🏋️"}
    assert result["category_id"] is None
    assert await action_count(db_session_factory) == 1
    assert await custom_categories(db_session_factory) == []


async def test_propose_create_category_rejects_duplicates_and_blank(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    chat_id = str(chat["id"])
    await client.post("/api/v1/categories", json={"name": "Gym"})

    own_dup = await propose(db_session_factory, chat_id, "create", {"name": "gym"})
    system_dup = await propose(db_session_factory, chat_id, "create", {"name": "food"})
    blank = await propose(db_session_factory, chat_id, "create", {"name": "   "})

    assert "already exists" in own_dup["error"]
    assert "already exists" in system_dup["error"]
    assert "error" in blank
    assert await action_count(db_session_factory) == 0


async def test_confirm_create_category_creates_exactly_one(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    result = await propose(db_session_factory, str(chat["id"]), "create", {"name": "Gym"})
    url = f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm"

    first = await client.post(url)
    second = await client.post(url)

    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["action"]["status"] == "confirmed"
    assert data["expense"] is None
    assert data["recurring_expense"] is None
    assert data["category"]["name"] == "Gym"
    assert data["category"]["is_system"] is False
    assert data["action"]["category_id"] == data["category"]["id"]
    assert second.json()["data"]["category"]["id"] == data["category"]["id"]
    assert len(await custom_categories(db_session_factory)) == 1


async def test_propose_and_confirm_rename_category(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    created = (await client.post("/api/v1/categories", json={"name": "Gym", "icon": "💪"})).json()[
        "data"
    ]

    result = await propose(
        db_session_factory,
        str(chat["id"]),
        "update",
        {"category_name": "gym", "new_name": "fitness"},
    )

    assert result["previous"] == {"name": "Gym", "icon": "💪"}
    assert result["summary"] == {"name": "Fitness", "icon": "💪"}
    assert result["category_id"] == created["id"]
    assert (await custom_categories(db_session_factory))[0].name == "Gym"  # not applied yet

    confirm = await client.post(f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm")

    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["data"]["category"]["name"] == "Fitness"
    assert confirm.json()["data"]["category"]["id"] == created["id"]


async def test_propose_update_category_errors(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    chat_id = str(chat["id"])
    await client.post("/api/v1/categories", json={"name": "Gym"})
    await client.post("/api/v1/categories", json={"name": "Books"})

    system = await propose(
        db_session_factory, chat_id, "update", {"category_name": "Food", "new_name": "Meals"}
    )
    unknown = await propose(
        db_session_factory, chat_id, "update", {"category_name": "Nope", "new_name": "X"}
    )
    clash = await propose(
        db_session_factory, chat_id, "update", {"category_name": "Gym", "new_name": "books"}
    )
    no_change = await propose(
        db_session_factory, chat_id, "update", {"category_name": "Gym", "new_name": "gym"}
    )
    nothing_given = await propose(db_session_factory, chat_id, "update", {"category_name": "Gym"})

    assert "built-in" in system["error"]
    assert sorted(unknown["editable_categories"]) == ["Books", "Gym"]
    assert "already exists" in clash["error"]
    assert "Nothing would change" in no_change["error"]
    assert "Nothing would change" in nothing_given["error"]
    assert await action_count(db_session_factory) == 0


async def test_confirm_category_fails_cleanly_on_name_taken_meanwhile(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    chat = await setup_user_a(client, email_backend, db_session_factory)
    result = await propose(db_session_factory, str(chat["id"]), "create", {"name": "Gym"})
    await client.post("/api/v1/categories", json={"name": "Gym"})  # taken after the proposal

    response = await client.post(f"/api/v1/ai-assistant/actions/{result['proposal_id']}/confirm")

    assert response.status_code == 409
    assert response.json()["error_code"] == "AI_ACTION_FAILED"
    assert len(await custom_categories(db_session_factory)) == 1


async def test_category_sse_event_and_history(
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
                            "name": "propose_create_category",
                            "args": {"name": "Gym"},
                            "id": "call_1",
                        }
                    ]
                ),
                FakeTurn(text_chunks=["Please review and confirm the card below."]),
            ]
        )
    )

    response = await client.post(
        f"/api/v1/chats/{chat['id']}/messages", json={"message": "create a gym category"}
    )

    events = parse_sse(response.text)
    proposed = dict(events)["action_proposed"]
    assert proposed["action_type"] == "create_category"
    assert proposed["summary"] == {"name": "Gym", "icon": None}
    assert proposed["category_id"] is None

    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    action = next(m for m in history if m["role"] == "assistant")["actions"][0]
    assert action["summary"]["name"] == "Gym"
    assert action["status"] == "pending"

    await client.post(f"/api/v1/ai-assistant/actions/{proposed['action_id']}/confirm")
    history = (await client.get(f"/api/v1/chats/{chat['id']}/messages")).json()["data"]["items"]
    action = next(m for m in history if m["role"] == "assistant")["actions"][0]
    assert action["status"] == "confirmed"
    assert action["category_id"] is not None


async def test_category_tools_need_the_write_flag(
    client: AsyncClient, email_backend: RecordingEmailBackend, db_session_factory: SessionFactory
) -> None:
    from src.modules.ai_assistant.tools.registry import build_tool_registry
    from tests.ai_assistant.helpers import login_user_a

    await login_user_a(client, email_backend)
    async with db_session_factory() as session:
        user = await get_user(session, EMAIL)
        ctx = ToolContext(user=user, session=session)
        off = {t.name for t in build_tool_registry(ctx)}
        on = {t.name for t in build_tool_registry(ctx, allow_expense_writes=True)}

    assert not {n for n in off if "category" in n and n.startswith("propose_")}
    assert {"propose_create_category", "propose_update_category"} <= on
    assert not [n for n in on if "delete" in n]
