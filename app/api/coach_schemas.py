"""Request and response schemas of the AI Coach API."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models import ChatMessage, Conversation, PlanChangeProposal, WorkoutFeedback
from app.domain.context import ContextSummary


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationCreate(_In):
    title: str | None = Field(default=None, max_length=120)


class ConversationUpdate(_In):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    archived: bool | None = None


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None

    @classmethod
    def of(cls, row: Conversation) -> ConversationOut:
        return cls(
            id=row.id,
            title=row.title,
            created_at=row.created_at,
            updated_at=row.updated_at,
            archived_at=row.archived_at,
        )


class ConversationPage(BaseModel):
    items: list[ConversationOut]
    total: int
    page: int
    page_size: int


class MessageIn(_In):
    content: str = Field(min_length=1, max_length=8000)
    client_message_id: uuid.UUID | None = Field(
        default=None, description="Idempotency key: resending the same id never duplicates."
    )
    time_zone: str | None = Field(
        default=None, max_length=64, description="The browser's IANA time zone (for dates)."
    )


class MessageOut(BaseModel):
    id: uuid.UUID
    conversation_id: uuid.UUID
    role: str
    content: str
    status: str
    intent: str | None
    reply_to_id: uuid.UUID | None
    proposal_id: uuid.UUID | None
    provider: str | None
    model: str | None
    error_code: str | None
    total_tokens: int
    duration_ms: int | None
    context: dict[str, Any] | None
    created_at: datetime

    @classmethod
    def of(cls, row: ChatMessage) -> MessageOut:
        return cls(
            id=row.id,
            conversation_id=row.conversation_id,
            role=row.role,
            content=row.content,
            status=row.status,
            intent=row.intent,
            reply_to_id=row.reply_to_id,
            proposal_id=row.proposal_id,
            provider=row.provider,
            model=row.model,
            error_code=row.error_code,
            total_tokens=row.total_tokens,
            duration_ms=row.duration_ms,
            context=row.context,
            created_at=row.created_at,
        )


class MessagePage(BaseModel):
    items: list[MessageOut] = Field(description="Oldest first.")
    has_more: bool = Field(description="Older messages exist: pass `before` = items[0].id.")


class ProposalOut(BaseModel):
    id: uuid.UUID
    status: str
    conversation_id: uuid.UUID | None
    source_message_id: uuid.UUID | None
    plan_id: uuid.UUID
    base_version: int
    schema_version: int
    summary: str
    operations: list[dict[str, Any]]
    assumptions: list[str]
    conflicts: list[str]
    validation: dict[str, Any] | None
    last_error: str | None
    created_at: datetime
    expires_at: datetime
    approved_at: datetime | None
    decided_at: datetime | None
    applied_version: int | None
    can_regenerate: bool = Field(description="Ask the coach again with the current plan.")

    @classmethod
    def of(cls, row: PlanChangeProposal) -> ProposalOut:
        return cls(
            id=row.id,
            status=row.status,
            conversation_id=row.conversation_id,
            source_message_id=row.source_message_id,
            plan_id=row.plan_id,
            base_version=row.base_version,
            schema_version=row.schema_version,
            summary=row.summary,
            operations=row.operations,
            assumptions=row.assumptions,
            conflicts=row.conflicts,
            validation=row.validation,
            last_error=row.last_error,
            created_at=row.created_at,
            expires_at=row.expires_at,
            approved_at=row.approved_at,
            decided_at=row.decided_at,
            applied_version=row.applied_version,
            can_regenerate=row.status in ("stale", "expired", "invalid")
            and row.conversation_id is not None,
        )


class SendOut(BaseModel):
    user_message: MessageOut
    assistant_message: MessageOut
    proposal: ProposalOut | None
    context: ContextSummary | None


Felt = Literal["easier", "as_expected", "harder"]


class FeedbackCreate(_In):
    activity_id: uuid.UUID
    workout_id: uuid.UUID | None = None
    perceived_exertion: int = Field(ge=1, le=10, description="RPE: 1 very easy ... 10 maximal.")
    felt: Felt = Field(description="Compared with what was planned.")
    difficulty: int | None = Field(default=None, ge=1, le=5, description="Optional, 1-5.")
    comment: str | None = Field(default=None, max_length=1000)

    @field_validator("comment")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return value.strip() if value else value


class FeedbackUpdate(_In):
    perceived_exertion: int | None = Field(default=None, ge=1, le=10)
    felt: Felt | None = None
    difficulty: int | None = Field(default=None, ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)


class FeedbackOut(BaseModel):
    id: uuid.UUID
    activity_id: uuid.UUID
    workout_id: uuid.UUID | None
    activity_date: date | None
    perceived_exertion: int
    felt: str
    difficulty: int | None
    comment: str | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, row: WorkoutFeedback) -> FeedbackOut:
        return cls(
            id=row.id,
            activity_id=row.activity_id,
            workout_id=row.workout_id,
            activity_date=row.activity_date,
            perceived_exertion=row.perceived_exertion,
            felt=row.felt,
            difficulty=row.difficulty,
            comment=row.comment,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class FeedbackPage(BaseModel):
    items: list[FeedbackOut]
    total: int
    page: int
    page_size: int
