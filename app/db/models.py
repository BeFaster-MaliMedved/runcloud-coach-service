"""coach_db tables: conversations, chat messages, workout feedback and plan-change proposals.

The coach database never holds the authoritative workout calendar: proposals reference the
Training Plan Service's plan id, version and workout ids, and keep the validated preview only
as a record of what the user was shown.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

MESSAGE_ROLES = ("user", "assistant", "status")
MESSAGE_STATUSES = ("complete", "error")
FEELINGS = ("easier", "as_expected", "harder")
PROPOSAL_STATUSES = (
    "draft",
    "validating",
    "ready_for_review",
    "invalid",
    "applying",
    "accepted",
    "rejected",
    "expired",
    "stale",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class SchemaInfo(Base):
    """Created by migration 0001 (Milestone 1)."""

    __tablename__ = "schema_info"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    service_name: Mapped[str] = mapped_column(String(64), nullable=False)
    initialized_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


def _now() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_user_updated", "user_key", "updated_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatMessage(Base):
    """One chat message. `seq` gives a total, consistent order (also for equal timestamps)."""

    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint(_in("role", MESSAGE_ROLES), name="role"),
        CheckConstraint(_in("status", MESSAGE_STATUSES), name="status"),
        CheckConstraint("char_length(content) <= 20000", name="content_length"),
        # Idempotent sending: one user message per client-generated id and conversation.
        UniqueConstraint("conversation_id", "client_message_id", name="uq_chat_messages_client_id"),
        Index("ix_chat_messages_conversation_seq", "conversation_id", "seq"),
        Index("ix_chat_messages_user_created", "user_key", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False, unique=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="complete")
    client_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reply_to_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    intent: Mapped[str | None] = mapped_column(String(40))
    # Plain reference (no FK, to avoid a cycle with plan_change_proposals.source_message_id).
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    provider: Mapped[str | None] = mapped_column(String(40))
    model: Mapped[str | None] = mapped_column(String(120))
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(60))
    # What the coach used (references and a summary, never prompts or tokens).
    context: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class WorkoutFeedback(Base):
    __tablename__ = "workout_feedback"
    __table_args__ = (
        UniqueConstraint("user_key", "activity_id", name="uq_workout_feedback_user_activity"),
        CheckConstraint("perceived_exertion BETWEEN 1 AND 10", name="rpe_range"),
        CheckConstraint("difficulty IS NULL OR difficulty BETWEEN 1 AND 5", name="difficulty"),
        CheckConstraint(_in("felt", FEELINGS), name="felt"),
        CheckConstraint("comment IS NULL OR char_length(comment) <= 1000", name="comment_length"),
        Index("ix_workout_feedback_user_date", "user_key", "activity_date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    workout_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    activity_date: Mapped[date | None] = mapped_column(Date)
    perceived_exertion: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    felt: Mapped[str] = mapped_column(String(16), nullable=False)
    difficulty: Mapped[int | None] = mapped_column(SmallInteger)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()


class PlanChangeProposal(Base):
    __tablename__ = "plan_change_proposals"
    __table_args__ = (
        CheckConstraint(_in("status", PROPOSAL_STATUSES), name="status"),
        CheckConstraint(
            "status <> 'accepted' OR (applied_version IS NOT NULL AND approved_at IS NOT NULL)",
            name="accepted_has_version",
        ),
        CheckConstraint(
            "status NOT IN ('applying', 'accepted') OR approved_at IS NOT NULL",
            name="approval_recorded",
        ),
        CheckConstraint("base_version >= 1", name="base_version"),
        Index("ix_plan_change_proposals_user_created", "user_key", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("conversations.id", ondelete="SET NULL")
    )
    source_message_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("chat_messages.id", ondelete="SET NULL")
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    schema_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    operations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    assumptions: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    conflicts: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    # The Training Plan Service's answer: errors, warnings, before/after changes.
    validation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    applied_version: Mapped[int | None] = mapped_column(Integer)
