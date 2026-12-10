"""Post-run workout feedback."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.api.coach_schemas import FeedbackCreate, FeedbackOut, FeedbackPage, FeedbackUpdate
from app.api.deps import BearerToken, Clients, DbSession, UserKey
from app.api.schemas import AUTH_ERRORS, CONFLICT, NOT_FOUND
from app.services import feedback

router = APIRouter(prefix="/v1/feedback", tags=["feedback"], responses=AUTH_ERRORS)


@router.post(
    "",
    status_code=201,
    summary="Feedback for one of your activities",
    responses={**NOT_FOUND, **CONFLICT},
)
def create(
    body: FeedbackCreate, user: UserKey, token: BearerToken, session: DbSession, clients: Clients
) -> FeedbackOut:
    return FeedbackOut.of(
        feedback.create(session, clients, user_key=user, token=token, **body.model_dump())
    )


@router.get("", summary="Your feedback, newest run first")
def list_feedback(
    user: UserKey,
    session: DbSession,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    activity_id: uuid.UUID | None = None,
) -> FeedbackPage:
    rows, total = feedback.list_feedback(
        session, user, page=page, page_size=page_size, activity_id=activity_id
    )
    return FeedbackPage(
        items=[FeedbackOut.of(r) for r in rows], total=total, page=page, page_size=page_size
    )


@router.patch("/{feedback_id}", summary="Edit feedback", responses=NOT_FOUND)
def update(
    feedback_id: uuid.UUID, body: FeedbackUpdate, user: UserKey, session: DbSession
) -> FeedbackOut:
    changes = body.model_dump(exclude_unset=True)
    return FeedbackOut.of(feedback.update(session, user, feedback_id, changes))


@router.delete("/{feedback_id}", status_code=204, summary="Delete feedback", responses=NOT_FOUND)
def delete(feedback_id: uuid.UUID, user: UserKey, session: DbSession) -> Response:
    feedback.delete(session, user, feedback_id)
    return Response(status_code=204)
