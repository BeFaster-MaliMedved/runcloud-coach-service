"""Conversations and chat messages (all scoped to the caller)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.api.coach_schemas import (
    ConversationCreate,
    ConversationOut,
    ConversationPage,
    ConversationUpdate,
    MessageIn,
    MessageOut,
    MessagePage,
    ProposalOut,
    SendOut,
)
from app.api.deps import AppSettings, BearerToken, Clients, DbSession, Provider, UserKey
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND, ErrorResponse
from app.services import chat

router = APIRouter(prefix="/v1/conversations", tags=["conversations"], responses=AUTH_ERRORS)


@router.post("", status_code=201, summary="Start a conversation")
def create(body: ConversationCreate, user: UserKey, session: DbSession) -> ConversationOut:
    return ConversationOut.of(chat.create_conversation(session, user, body.title))


@router.get("", summary="Your conversations, most recently active first")
def list_conversations(
    user: UserKey,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    archived: Annotated[bool, Query(description="List archived conversations instead")] = False,
) -> ConversationPage:
    rows, total = chat.list_conversations(
        session, user, page=page, page_size=page_size, archived=archived
    )
    return ConversationPage(
        items=[ConversationOut.of(r) for r in rows], total=total, page=page, page_size=page_size
    )


@router.get("/{conversation_id}", summary="One conversation", responses=NOT_FOUND)
def get(conversation_id: uuid.UUID, user: UserKey, session: DbSession) -> ConversationOut:
    return ConversationOut.of(chat.owned(session, user, conversation_id))


@router.patch(
    "/{conversation_id}",
    summary="Rename, archive (archived=true) or restore (archived=false)",
    responses=NOT_FOUND,
)
def update(
    conversation_id: uuid.UUID, body: ConversationUpdate, user: UserKey, session: DbSession
) -> ConversationOut:
    return ConversationOut.of(
        chat.update_conversation(
            session, user, conversation_id, title=body.title, archived=body.archived
        )
    )


@router.delete(
    "/{conversation_id}",
    status_code=204,
    summary="Delete permanently (messages too; open proposals are withdrawn)",
    responses=NOT_FOUND,
)
def delete(conversation_id: uuid.UUID, user: UserKey, session: DbSession) -> Response:
    chat.delete_conversation(session, user, conversation_id)
    return Response(status_code=204)


@router.get(
    "/{conversation_id}/messages",
    summary="Message history, oldest first (pass `before` to page back)",
    responses=NOT_FOUND,
)
def messages(
    conversation_id: uuid.UUID,
    user: UserKey,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: Annotated[uuid.UUID | None, Query(description="A message id")] = None,
) -> MessagePage:
    rows, has_more = chat.list_messages(session, user, conversation_id, limit=limit, before=before)
    return MessagePage(items=[MessageOut.of(r) for r in rows], has_more=has_more)


@router.post(
    "/{conversation_id}/messages",
    status_code=201,
    summary="Send a message and get the coach's answer (and a proposal, if any)",
    responses={
        **NOT_FOUND,
        **CONFLICT,
        **INVALID,
        429: {"model": ErrorResponse, "description": "rate_limited or budget_exceeded"},
        502: {"model": ErrorResponse, "description": "llm_invalid_output"},
        503: {"model": ErrorResponse, "description": "llm_unavailable"},
    },
)
def send(
    conversation_id: uuid.UUID,
    body: MessageIn,
    user: UserKey,
    token: BearerToken,
    session: DbSession,
    settings: AppSettings,
    clients: Clients,
    provider: Provider,
) -> SendOut:
    result = chat.send_message(
        session,
        settings,
        clients,
        provider,
        user_key=user,
        token=token,
        conversation_id=conversation_id,
        content=body.content,
        client_message_id=body.client_message_id,
        time_zone=body.time_zone,
    )
    return SendOut(
        user_message=MessageOut.of(result.user_message),
        assistant_message=MessageOut.of(result.assistant_message),
        proposal=ProposalOut.of(result.proposal) if result.proposal else None,
        context=result.context,
    )
