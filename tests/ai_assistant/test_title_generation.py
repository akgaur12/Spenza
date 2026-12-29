"""Chat title generation: extracting text from providers that return a list
of content blocks, cleaning model output, and never failing silently.
"""

import logging
import uuid
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import src.modules.ai_assistant.service as chat_service_module
from src.modules.ai_assistant.agent.text import extract_text
from src.modules.ai_assistant.enums import ChatMessageRole, LLMProvider
from src.modules.ai_assistant.models import DEFAULT_CHAT_TITLE, Chat
from src.modules.ai_assistant.providers.capabilities import ProviderCapabilities
from src.modules.ai_assistant.providers.factory import LLMFactory
from src.modules.ai_assistant.repository import ChatMessageRepository
from src.modules.ai_assistant.service import _clean_title, _generate_title
from tests.ai_assistant.helpers import USER_A_SIGNUP, get_user, login_user_a
from tests.conftest import RecordingEmailBackend

REASONING_AND_TEXT = [
    {"type": "reasoning_content", "reasoning_content": {"text": "Let me think about a title"}},
    {"type": "reasoning", "text": "hidden chain of thought"},
    {"type": "thinking", "thinking": "more hidden thoughts"},
    {"type": "text", "text": "Monthly Food Spending"},
]


# ── extract_text ──────────────────────────────────────────────────────────


def test_extract_text_from_string() -> None:
    assert extract_text("Hello") == "Hello"


def test_extract_text_keeps_only_text_blocks_and_skips_reasoning() -> None:
    assert extract_text(REASONING_AND_TEXT) == "Monthly Food Spending"


def test_extract_text_handles_plain_strings_untyped_blocks_and_junk() -> None:
    content = ["Hello ", {"text": "wor"}, {"type": "text", "text": "ld"}, {"type": "image"}, 5]
    assert extract_text(content) == "Hello world"
    assert extract_text(None) == ""
    assert extract_text([]) == ""


# ── _clean_title ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Food Spending", "Food Spending"),
        ('  "Food Spending."  ', "Food Spending"),
        ("“Food Spending!”", "Food Spending"),
        ("<think>hmm, a title...</think>Food Spending", "Food Spending"),
        ("<think>\nmulti\nline\n</think>\n\nFood Spending\n", "Food Spending"),
        ("<THINK>x</THINK>Food Spending", "Food Spending"),
        ("\n\n  First Line.  \nSecond line is ignored", "First Line"),
        ("Title: ok?!", "Title: ok"),
        ("ChatGPT self introduction", "Spenza Assistant self introduction"),
        ("About chat gpt and OpenAI", "About Spenza Assistant and Spenza Assistant"),
        ("Claude's food budget", "Spenza Assistant's food budget"),
        ("<think>never closed", ""),
        ("   \n  ", ""),
        ("", ""),
    ],
)
def test_clean_title(raw: str, expected: str) -> None:
    assert _clean_title(raw) == expected


def test_clean_title_is_capped() -> None:
    assert len(_clean_title("x" * 1000)) <= 255


# ── _generate_title ───────────────────────────────────────────────────────


class _StubModel:
    def __init__(self, content: Any) -> None:
        self._content = content

    async def ainvoke(self, _messages: object) -> AIMessage:
        return AIMessage(content=self._content)


async def _run(
    content: Any,
    client: Any,
    email_backend: RecordingEmailBackend,
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> uuid.UUID:
    await login_user_a(client, email_backend)
    async with factory() as session:
        user = await get_user(session, USER_A_SIGNUP["email"])
        chat = Chat(
            user_id=user.id,
            title=DEFAULT_CHAT_TITLE,
            provider=LLMProvider.AWS_BEDROCK,
            model="gpt-oss-test",
        )
        session.add(chat)
        await session.flush()
        ChatMessageRepository(session).create(
            chat_id=chat.id, role=ChatMessageRole.USER, content="How much on food?", sequence=1
        )
        await session.commit()
        chat_id = chat.id

    monkeypatch.setattr(chat_service_module, "AsyncSessionLocal", factory)
    monkeypatch.setattr(
        LLMFactory,
        "create",
        lambda *_a, **_k: (
            _StubModel(content),
            ProviderCapabilities(streaming=True, tool_calling=True, structured_output=True),
        ),
    )
    await _generate_title(chat_id)
    return chat_id


async def _title(factory: async_sessionmaker[AsyncSession], chat_id: uuid.UUID) -> str:
    async with factory() as session:
        chat = await session.get(Chat, chat_id)
        assert chat is not None
        return chat.title


async def test_title_from_string_content(
    client: Any,
    email_backend: RecordingEmailBackend,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = await _run(
        "Food Spending Question", client, email_backend, db_session_factory, monkeypatch
    )

    assert await _title(db_session_factory, chat_id) == "Food Spending Question"


async def test_title_from_list_of_blocks_skips_reasoning(
    client: Any,
    email_backend: RecordingEmailBackend,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = await _run(REASONING_AND_TEXT, client, email_backend, db_session_factory, monkeypatch)

    assert await _title(db_session_factory, chat_id) == "Monthly Food Spending"


async def test_title_strips_think_block(
    client: Any,
    email_backend: RecordingEmailBackend,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_id = await _run(
        '<think>they want a title about food</think>\n"Food Spending."',
        client,
        email_backend,
        db_session_factory,
        monkeypatch,
    )

    assert await _title(db_session_factory, chat_id) == "Food Spending"


async def test_empty_title_logs_warning_and_leaves_title_unchanged(
    client: Any,
    email_backend: RecordingEmailBackend,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        chat_id = await _run(
            [{"type": "reasoning_content", "reasoning_content": {"text": "only thoughts"}}],
            client,
            email_backend,
            db_session_factory,
            monkeypatch,
        )

    assert await _title(db_session_factory, chat_id) == DEFAULT_CHAT_TITLE
    warnings = [r for r in caplog.records if "ai.chat.title_generation_empty" in str(r.msg)]
    assert len(warnings) == 1
    event = warnings[0].msg
    assert isinstance(event, dict)
    assert event["chat_id"] == str(chat_id)
    assert event["provider"] == "aws_bedrock"
    assert event["model"] == "gpt-oss-test"


def test_title_prompt_gives_context_and_forbids_model_names() -> None:
    from src.modules.ai_assistant.agent.prompts import build_title_system_message

    prompt = str(build_title_system_message().content)

    assert "Spenza Assistant" in prompt
    assert "ChatGPT" in prompt  # listed as a name to avoid
    assert "Never use the name of any AI model" in prompt
