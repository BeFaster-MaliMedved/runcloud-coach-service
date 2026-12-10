"""Conversations and the message pipeline.

Sending a message:
 1. ownership, size and rate/budget limits;
 2. the user message is stored (idempotent per client_message_id);
 3. context is retrieved from the other services (bounded, per-source failure tolerant);
 4. the provider is called with a timeout, bounded retries for transient errors and one repair
    for unusable output;
 5. a plan_modification with operations becomes a proposal, validated by the Training Plan
    Service (never applied here);
 6. the assistant message is stored with the intent, a context summary, provider/model and
    token usage. On a provider failure an error message is stored and a clear error returned:
    nothing in any plan changes.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import ChatMessage, Conversation, PlanChangeProposal
from app.domain.coach_output import OutputError, check, clean_refs, parse
from app.domain.context import ContextSummary
from app.providers.base import (
    CoachProvider,
    CoachRequest,
    Message,
    ProviderError,
    ProviderResult,
)
from app.providers.prompts import build_request, repair_request
from app.services import context as context_service
from app.services import proposals
from app.services.clients import ServiceClients

logger = logging.getLogger(__name__)
DEFAULT_TITLE = "New conversation"
HISTORY_MESSAGE_CHARS = 1500


def _now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------------------ conversations
def create_conversation(session: Session, user_key: str, title: str | None) -> Conversation:
    conversation = Conversation(
        id=uuid.uuid4(), user_key=user_key, title=(title or "").strip()[:120] or DEFAULT_TITLE
    )
    session.add(conversation)
    session.commit()
    return conversation


def owned(session: Session, user_key: str, conversation_id: uuid.UUID) -> Conversation:
    conversation = session.get(Conversation, conversation_id)
    if conversation is None or conversation.user_key != user_key:
        # Another user's conversation looks exactly like a missing one.
        raise ServiceError(404, "Conversation not found.", code="conversation_not_found")
    return conversation


def list_conversations(
    session: Session, user_key: str, *, page: int, page_size: int, archived: bool
) -> tuple[list[Conversation], int]:
    condition = [Conversation.user_key == user_key]
    condition.append(
        Conversation.archived_at.is_not(None) if archived else Conversation.archived_at.is_(None)
    )
    total = session.scalar(select(func.count()).select_from(Conversation).where(*condition)) or 0
    rows = session.scalars(
        select(Conversation)
        .where(*condition)
        .order_by(Conversation.updated_at.desc(), Conversation.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(rows), total


def list_messages(
    session: Session,
    user_key: str,
    conversation_id: uuid.UUID,
    *,
    limit: int,
    before: uuid.UUID | None,
) -> tuple[list[ChatMessage], bool]:
    """The newest `limit` messages (before a message id), returned oldest first."""
    owned(session, user_key, conversation_id)
    query = select(ChatMessage).where(ChatMessage.conversation_id == conversation_id)
    if before is not None:
        anchor = session.get(ChatMessage, before)
        if anchor is None or anchor.conversation_id != conversation_id:
            raise ServiceError(404, "Message not found.", code="message_not_found")
        query = query.where(ChatMessage.seq < anchor.seq)
    rows = list(session.scalars(query.order_by(ChatMessage.seq.desc()).limit(limit + 1)))
    has_more = len(rows) > limit
    return list(reversed(rows[:limit])), has_more


def update_conversation(
    session: Session,
    user_key: str,
    conversation_id: uuid.UUID,
    *,
    title: str | None,
    archived: bool | None,
) -> Conversation:
    conversation = owned(session, user_key, conversation_id)
    if title is not None:
        conversation.title = title.strip()[:120] or conversation.title
    if archived is not None:
        conversation.archived_at = _now() if archived else None
    conversation.updated_at = _now()
    session.commit()
    return conversation


def delete_conversation(session: Session, user_key: str, conversation_id: uuid.UUID) -> None:
    """Permanently deletes the conversation and its messages. Open proposals are withdrawn;
    decided proposals stay (without the conversation link) as the record of approved changes.
    """
    conversation = owned(session, user_key, conversation_id)
    proposals.reject_open_for_conversation(session, conversation_id)
    session.delete(conversation)
    session.commit()


# ---------------------------------------------------------------------------------- sending
@dataclass
class SendResult:
    user_message: ChatMessage
    assistant_message: ChatMessage
    proposal: PlanChangeProposal | None
    context: ContextSummary | None


def _limits(session: Session, settings: Settings, user_key: str) -> None:
    now = _now()
    recent = session.scalar(
        select(func.count())
        .select_from(ChatMessage)
        .where(
            ChatMessage.user_key == user_key,
            ChatMessage.role == "assistant",
            ChatMessage.created_at > now - timedelta(minutes=1),
        )
    )
    if (recent or 0) >= settings.coach_messages_per_minute:
        raise ServiceError(
            429,
            "You are sending messages faster than the coach can answer. Wait a moment.",
            code="rate_limited",
            headers={"Retry-After": "30"},
        )
    if settings.coach_daily_token_budget:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        used = session.scalar(
            select(func.coalesce(func.sum(ChatMessage.total_tokens), 0)).where(
                ChatMessage.user_key == user_key, ChatMessage.created_at >= start
            )
        )
        if (used or 0) >= settings.coach_daily_token_budget:
            raise ServiceError(
                429,
                "The coach's daily usage limit is reached. Try again tomorrow; your plan and "
                "manual editing stay available.",
                code="budget_exceeded",
            )


def _history(
    session: Session, settings: Settings, conversation_id: uuid.UUID, before_seq: int
) -> list[Message]:
    if settings.coach_history_messages == 0:
        return []
    rows = session.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.seq < before_seq,
            ChatMessage.status == "complete",
            ChatMessage.role.in_(("user", "assistant")),
        )
        .order_by(ChatMessage.seq.desc())
        .limit(settings.coach_history_messages)
    ).all()
    history: list[Message] = []
    budget = settings.coach_history_chars
    for row in rows:  # newest first: keep the most recent within the character budget
        text = row.content[:HISTORY_MESSAGE_CHARS]
        if len(text) > budget:
            break
        budget -= len(text)
        history.append(Message(row.role, text))
    return list(reversed(history))


def _call(
    provider: CoachProvider, settings: Settings, request: CoachRequest
) -> tuple[ProviderResult, list[ProviderResult]]:
    """One provider call with bounded retries of transient errors. Returns (result, all)."""
    attempts = settings.coach_llm_max_retries + 1
    for attempt in range(1, attempts + 1):
        try:
            result = provider.generate(request)
            return result, [result]
        except ProviderError as error:
            if not error.transient or attempt == attempts:
                raise
            delay = min(error.retry_after or 1.0, 5.0)
            logger.warning("coach provider %s (attempt %s), retrying", error.code, attempt)
            time.sleep(delay)
    raise AssertionError("unreachable")


def _usage(results: list[ProviderResult]) -> dict[str, int]:
    total: dict[str, int] = {}
    for result in results:
        for key, value in result.usage.items():
            total[key] = total.get(key, 0) + int(value)
    return total


def send_message(
    session: Session,
    settings: Settings,
    clients: ServiceClients,
    provider: CoachProvider,
    *,
    user_key: str,
    token: str,
    conversation_id: uuid.UUID,
    content: str,
    client_message_id: uuid.UUID | None,
    time_zone: str | None,
) -> SendResult:
    conversation = owned(session, user_key, conversation_id)
    if conversation.archived_at is not None:
        raise ServiceError(
            409,
            "This conversation is archived. Restore it to continue.",
            code="conversation_archived",
        )
    content = content.strip()
    if not content:
        raise ServiceError(422, "The message is empty.", code="empty_message")
    if len(content) > settings.coach_max_message_chars:
        raise ServiceError(
            422,
            f"The message is too long (at most {settings.coach_max_message_chars} characters).",
            code="message_too_long",
        )

    user_message: ChatMessage | None = None
    if client_message_id is not None:
        user_message = session.scalars(
            select(ChatMessage).where(
                ChatMessage.conversation_id == conversation_id,
                ChatMessage.client_message_id == client_message_id,
            )
        ).first()
        if user_message is not None:
            answered = session.scalars(
                select(ChatMessage).where(
                    ChatMessage.reply_to_id == user_message.id, ChatMessage.status == "complete"
                )
            ).first()
            if answered is not None:  # a duplicate send: return the earlier answer
                proposal = (
                    session.get(PlanChangeProposal, answered.proposal_id)
                    if answered.proposal_id
                    else None
                )
                return SendResult(user_message, answered, proposal, None)
            content = user_message.content  # retry of a failed answer

    _limits(session, settings, user_key)
    if user_message is None:
        user_message = ChatMessage(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            user_key=user_key,
            role="user",
            content=content,
            status="complete",
            client_message_id=client_message_id,
        )
        session.add(user_message)
        if conversation.title == DEFAULT_TITLE:
            conversation.title = content[:60] + ("…" if len(content) > 60 else "")
        conversation.updated_at = _now()
        session.commit()

    started = time.monotonic()
    context = context_service.build(
        session,
        settings,
        clients,
        user_key=user_key,
        token=token,
        message=content,
        client_time_zone=time_zone,
    )
    summary = ContextSummary.of(context)
    request = build_request(
        context, _history(session, settings, conversation_id, user_message.seq), content
    )

    results: list[ProviderResult] = []
    assistant = ChatMessage(
        id=uuid.uuid4(),
        conversation_id=conversation_id,
        user_key=user_key,
        role="assistant",
        reply_to_id=user_message.id,
        provider=provider.name,
        model=provider.model,
    )
    try:
        result, calls = _call(provider, settings, request)
        results.extend(calls)
        try:
            reply = parse(result.text)
            operations = check(reply, context)
        except OutputError as first:
            logger.info("coach output unusable (%s problems), one repair", len(first.problems))
            result, calls = _call(provider, settings, repair_request(request, first.problems))
            results.extend(calls)
            try:
                reply = parse(result.text)
                operations = check(reply, context)
            except OutputError as second:
                raise ProviderError(
                    "invalid_output",
                    "The coach's answer could not be used ("
                    + "; ".join(second.problems[:3])
                    + ").",
                    transient=False,
                    invalid_output=True,
                ) from None
    except ProviderError as error:
        usage = _usage(results)
        assistant.status = "error"
        assistant.error_code = error.code
        assistant.content = (
            "Sorry, I couldn't answer right now. Your plan has not been changed. "
            + ("Please try again." if error.transient or error.invalid_output else error.message)
        )
        assistant.usage = usage or None
        assistant.total_tokens = usage.get("total_tokens", 0)
        assistant.duration_ms = int((time.monotonic() - started) * 1000)
        assistant.context = {"summary": summary.model_dump(mode="json")}
        session.add(assistant)
        session.commit()
        logger.warning("coach reply failed: %s", error.code)
        raise ServiceError(
            502 if error.invalid_output else 503,
            "The AI coach is unavailable right now. Your plan has not been changed; your "
            "message was saved and you can retry.",
            code="llm_invalid_output" if error.invalid_output else "llm_unavailable",
            details={
                "provider_error": error.code,
                "user_message_id": str(user_message.id),
                "assistant_message_id": str(assistant.id),
            },
        ) from None

    proposal = None
    session.add(assistant)
    assistant.status = "complete"
    assistant.intent = reply.intent
    text = reply.reply.strip()[:6000]
    if reply.clarification_question and reply.clarification_question.strip() not in text:
        text += "\n\n" + reply.clarification_question.strip()
    assistant.content = text
    assistant.provider = result.provider
    assistant.model = result.model
    usage = _usage(results)
    assistant.usage = usage or None
    assistant.total_tokens = usage.get("total_tokens", 0)
    assistant.context = {
        "summary": summary.model_dump(mode="json"),
        # Workouts the answer talks about (only ids from the retrieved context), with labels.
        "workout_refs": [
            {"id": ref, "label": f"{w.weekday[:3]} {w.date} · {w.title}"}
            for ref in clean_refs(reply, context)
            if (w := context.workout(ref)) is not None
        ],
        "assumptions": [a[:300] for a in reply.assumptions[:10]],
        "missing_information": [m[:300] for m in reply.missing_information[:10]],
        "conflicts": [c[:300] for c in reply.conflicts[:10]],
    }
    session.flush()
    if operations:
        proposal = proposals.create(
            session,
            settings,
            clients,
            user_key=user_key,
            token=token,
            conversation_id=conversation_id,
            source_message_id=user_message.id,
            context=context,
            reply=reply,
            operations=operations,
        )
        assistant.proposal_id = proposal.id
    assistant.duration_ms = int((time.monotonic() - started) * 1000)
    conversation.updated_at = _now()
    session.commit()
    logger.info(
        "coach reply: intent=%s proposal=%s tokens=%s ms=%s",
        reply.intent,
        proposal.status if proposal else None,
        assistant.total_tokens,
        assistant.duration_ms,
    )
    return SendResult(user_message, assistant, proposal, summary)
