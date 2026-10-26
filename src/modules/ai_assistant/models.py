"""ORM models for the `ai_assistant` module.

Four tables: `chats` (one row per conversation), `chat_messages` (every
user/assistant/system/tool turn in a chat, ordered by `sequence`),
`chat_runs` (one row per agent execution — tracks status/timing/usage for
the assistant message it fills in), and `ai_assistant_permissions` (one row
per user, admin-managed, controlling whether — and how much — that user may
use the assistant at all; see `permissions.service`).

`Base.metadata` is reserved by SQLAlchemy, so the spec's `metadata` JSONB
column on `chat_messages`/`chat_runs` is exposed as the Python attribute
`extra_metadata`, mapped to the physical column name `"metadata"` — the same
trick already used by `Notification.payload` in
`src.modules.notifications.models`.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from src.core.database import Base, TimestampMixin, UTCDateTime
from src.modules.ai_assistant.enums import (
    ChatMessageRole,
    ChatRunStatus,
    LLMProvider,
    PendingActionStatus,
    PendingActionType,
)

# Generic `JSON` everywhere except Postgres, where it renders as the real
# `JSONB` type — matches `notifications.models._JSONVariant` exactly, so no
# dialect-specific test setup is needed (SQLite has no native JSONB).
_JSONVariant = JSON().with_variant(JSONB(), "postgresql")

DEFAULT_CHAT_TITLE = "New Chat"


class Chat(TimestampMixin, Base):
    """A single conversation between a user and the AI assistant.

    `provider`/`model` are the *default* model configuration for future
    messages in this chat — they can be changed at any time (see
    `ChatService.update_for_user`) without rewriting past messages, since
    each `ChatRun` snapshots its own provider/model at the time it ran.
    """

    __tablename__ = "chats"
    __table_args__ = (Index("ix_chats_user_id_updated_at", "user_id", "updated_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False, default=DEFAULT_CHAT_TITLE)
    provider: Mapped[LLMProvider] = mapped_column(
        Enum(LLMProvider, native_enum=False, length=20), nullable=False
    )
    model: Mapped[str] = mapped_column(String(255), nullable=False)

    def __repr__(self) -> str:
        return f"Chat(id={self.id}, user_id={self.user_id}, title={self.title!r})"


class ChatMessage(TimestampMixin, Base):
    """One turn in a chat's history, in strict `sequence` order.

    `content` is the empty string for an assistant message created at run
    start and filled in as the stream progresses (see `ChatService`).
    System/tool messages are persisted for the agent's own context but are
    not returned to the frontend by `GET .../messages` (see `ai_assistant.
    schemas`) — only `user`/`assistant` rows are user-facing.
    """

    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("chat_id", "sequence", name="uq_chat_messages_chat_id_sequence"),
        Index("ix_chat_messages_chat_id_sequence", "chat_id", "sequence"),
        # Cross-user admin observability queries (see `ai_assistant.
        # observability`) scan by `created_at`/`role` alone, with no
        # `chat_id` filter — the composite index above doesn't help those.
        Index("ix_chat_messages_role_created_at", "role", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[ChatMessageRole] = mapped_column(
        Enum(ChatMessageRole, native_enum=False, length=20), nullable=False
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    extra_metadata: Mapped[dict[str, Any] | None] = mapped_column(
        "metadata", _JSONVariant, nullable=True
    )

    def __repr__(self) -> str:
        return f"ChatMessage(id={self.id}, chat_id={self.chat_id}, role={self.role})"


class ChatRun(TimestampMixin, Base):
    """One agent execution — created `queued`, transitions to `running`,
    then to exactly one terminal status. `message_id` points at the
    assistant `ChatMessage` this run produces (created empty, filled in as
    the run streams) — this is what the cancel endpoint's `{message_id}`
    path parameter refers to.
    """

    __tablename__ = "chat_runs"
    __table_args__ = (
        Index("ix_chat_runs_chat_id_created_at", "chat_id", "created_at"),
        Index("ix_chat_runs_status", "status"),
        # Cross-user admin observability queries (see `ai_assistant.
        # observability`) scan by `created_at` alone, with no `chat_id`
        # filter — the composite index above doesn't help those.
        Index("ix_chat_runs_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("chat_messages.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    status: Mapped[ChatRunStatus] = mapped_column(
        Enum(ChatRunStatus, native_enum=False, length=20),
        default=ChatRunStatus.QUEUED,
        nullable=False,
    )
    provider: Mapped[LLMProvider] = mapped_column(
        Enum(LLMProvider, native_enum=False, length=20), nullable=False
    )
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    extra_metadata: Mapped[dict[str, Any] | None] = mapped_column(
        "metadata", _JSONVariant, nullable=True
    )

    def __repr__(self) -> str:
        return f"ChatRun(id={self.id}, chat_id={self.chat_id}, status={self.status})"


class AIAssistantPermission(TimestampMixin, Base):
    """Admin-managed access control for one user's use of the AI
    assistant. Access is opt-in: no row (or `enabled=False`) means the
    user may not create new chats/messages — see `permissions.service` for
    where "no row yet" is resolved into that default. Existing chats
    remain readable/renameable/deletable regardless of `enabled`; only
    *new* chats/messages are gated.

    Each limit is `None` = unlimited, independently configurable per user,
    except `max_messages_per_minute`, whose `None` falls back to the
    global `AI_CHAT_REQUESTS_PER_MINUTE` default instead (see
    `permissions.service.AIAssistantPermissionService`).
    """

    __tablename__ = "ai_assistant_permissions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_messages_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_messages_per_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_messages_per_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_new_chats_per_day: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_new_chats_per_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Separate opt-in from `enabled`: whether the assistant may *propose*
    # expense creates/edits (which the user must still confirm). When
    # False, the propose tools aren't bound to the model at all.
    can_modify_expenses: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    def __repr__(self) -> str:
        return f"AIAssistantPermission(user_id={self.user_id}, enabled={self.enabled})"


class AIPendingAction(Base):
    """A write the assistant has *proposed* but not performed. The LLM
    only ever creates these (via the `propose_*` tools); the row becomes a
    real expense write only when the user calls the confirm endpoint — the
    one and only code path that writes (see `actions.service`).

    `payload` holds the proposed values and, for updates, the previous
    values (so a UI can render a diff). `message_id` links the proposal to
    the assistant message that produced it, so chat history can re-render
    the confirmation card with its current status.
    """

    __tablename__ = "ai_pending_actions"
    __table_args__ = (
        Index("ix_ai_pending_actions_user_id_status", "user_id", "status"),
        Index("ix_ai_pending_actions_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("chat_messages.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action_type: Mapped[PendingActionType] = mapped_column(
        Enum(PendingActionType, native_enum=False, length=40), nullable=False
    )
    payload: Mapped[dict[str, Any]] = mapped_column(_JSONVariant, nullable=False)
    status: Mapped[PendingActionStatus] = mapped_column(
        Enum(PendingActionStatus, native_enum=False, length=20),
        default=PendingActionStatus.PENDING,
        nullable=False,
    )
    result_expense_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("expenses.id", ondelete="SET NULL"), nullable=True
    )
    result_recurring_expense_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("recurring_expenses.id", ondelete="SET NULL"), nullable=True
    )
    result_category_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    def __repr__(self) -> str:
        return (
            f"AIPendingAction(id={self.id}, user_id={self.user_id}, "
            f"type={self.action_type}, status={self.status})"
        )
