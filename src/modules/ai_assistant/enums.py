"""Enums for the `ai_assistant` module.

Mirrors the existing `Enum(PyEnum, native_enum=False, length=N)` convention
used by `users.models.UserRole`/`recurring_expenses.enums.Frequency` — a
portable, string-backed column so the same model works against both
Postgres (production) and SQLite (the test suite).

`LLMProvider` is deliberately reused as the type of
`Settings.AI_DEFAULT_PROVIDER` (see `src.core.app_config`) as well as the
`chats.provider`/`chat_runs.provider` columns — one enum, not a duplicate
settings-level `Literal`, since drift between the two would be a bug.
"""

from enum import StrEnum


class LLMProvider(StrEnum):
    """A supported LLM backend. See `ai_assistant.providers` for the adapter
    behind each value — the agent/graph never imports these directly.
    """

    OLLAMA = "ollama"
    AWS_BEDROCK = "aws_bedrock"
    GROQ = "groq"
    NVIDIA = "nvidia"
    OPENAI = "openai"
    HUGGINGFACE = "huggingface"
    OPEN_ROUTER = "open_router"


class ChatMessageRole(StrEnum):
    """Who authored a `ChatMessage`."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class ChatRunStatus(StrEnum):
    """Lifecycle state of one agent execution (`ChatRun`).

    QUEUED     -> persisted, not yet streaming.
    RUNNING    -> the agent is actively working; cancellable.
    COMPLETED  -> finished normally; terminal.
    FAILED     -> the agent or a tool raised unrecoverably; terminal.
    CANCELLED  -> the user cancelled it; terminal.
    """

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PendingActionType(StrEnum):
    """What a pending AI proposal will do once the user confirms it.
    Deliberately has no delete member — the assistant can never delete.
    """

    CREATE_EXPENSE = "create_expense"
    UPDATE_EXPENSE = "update_expense"
    CREATE_RECURRING_EXPENSE = "create_recurring_expense"
    UPDATE_RECURRING_EXPENSE = "update_recurring_expense"
    CREATE_CATEGORY = "create_category"
    UPDATE_CATEGORY = "update_category"


class PendingActionStatus(StrEnum):
    """Lifecycle of an `AIPendingAction`.

    PENDING    -> proposed, awaiting the user's decision.
    CONFIRMED  -> the user confirmed and the write was executed; terminal.
    CANCELLED  -> the user dismissed it; terminal.
    EXPIRED    -> not confirmed before `expires_at`; terminal.
    FAILED     -> confirmed but the write was rejected (e.g. the category
                  or expense no longer exists); terminal.
    """

    PENDING = "pending"
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"
