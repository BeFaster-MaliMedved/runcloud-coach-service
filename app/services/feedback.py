"""Structured post-run feedback (perceived exertion 1-10, how it felt, optional comment).

Feedback is context for the coach only: submitting it never changes a plan. The activity must
belong to the user (checked through the Activity Service with the user's own token).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ServiceError
from app.db.models import WorkoutFeedback
from app.services.clients import DependencyError, ServiceClients


def _activity_date(clients: ServiceClients, token: str, activity_id: uuid.UUID) -> date:
    try:
        activity = clients.activity(token, activity_id)
    except DependencyError as exc:
        if exc.status == 404:
            raise ServiceError(404, "Activity not found.", code="activity_not_found") from None
        raise ServiceError(
            503,
            "The activity service is not reachable right now; try again shortly.",
            code="dependency_unavailable",
            headers={"Retry-After": "10"},
        ) from None
    return date.fromisoformat(activity["local_date"])


def create(
    session: Session,
    clients: ServiceClients,
    *,
    user_key: str,
    token: str,
    activity_id: uuid.UUID,
    workout_id: uuid.UUID | None,
    perceived_exertion: int,
    felt: str,
    difficulty: int | None,
    comment: str | None,
) -> WorkoutFeedback:
    existing = session.scalars(
        select(WorkoutFeedback).where(
            WorkoutFeedback.user_key == user_key, WorkoutFeedback.activity_id == activity_id
        )
    ).first()
    if existing is not None:
        raise ServiceError(
            409,
            "There is already feedback for this activity; edit it instead.",
            code="feedback_exists",
            details={"id": str(existing.id)},
        )
    row = WorkoutFeedback(
        id=uuid.uuid4(),
        user_key=user_key,
        activity_id=activity_id,
        workout_id=workout_id,
        activity_date=_activity_date(clients, token, activity_id),
        perceived_exertion=perceived_exertion,
        felt=felt,
        difficulty=difficulty,
        comment=(comment or "").strip() or None,
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise ServiceError(
            409, "There is already feedback for this activity.", code="feedback_exists"
        ) from None
    return row


def owned(session: Session, user_key: str, feedback_id: uuid.UUID) -> WorkoutFeedback:
    row = session.get(WorkoutFeedback, feedback_id)
    if row is None or row.user_key != user_key:
        raise ServiceError(404, "Feedback not found.", code="feedback_not_found")
    return row


def update(
    session: Session, user_key: str, feedback_id: uuid.UUID, changes: dict[str, object]
) -> WorkoutFeedback:
    row = owned(session, user_key, feedback_id)
    for key, value in changes.items():
        if key == "comment":
            value = (str(value) if value else "").strip() or None
        setattr(row, key, value)
    row.updated_at = datetime.now(UTC)
    session.commit()
    return row


def delete(session: Session, user_key: str, feedback_id: uuid.UUID) -> None:
    session.delete(owned(session, user_key, feedback_id))
    session.commit()


def list_feedback(
    session: Session,
    user_key: str,
    *,
    page: int,
    page_size: int,
    activity_id: uuid.UUID | None = None,
) -> tuple[list[WorkoutFeedback], int]:
    condition = [WorkoutFeedback.user_key == user_key]
    if activity_id is not None:
        condition.append(WorkoutFeedback.activity_id == activity_id)
    total = session.scalar(select(func.count()).select_from(WorkoutFeedback).where(*condition))
    rows = session.scalars(
        select(WorkoutFeedback)
        .where(*condition)
        .order_by(
            WorkoutFeedback.activity_date.desc().nulls_last(),
            WorkoutFeedback.created_at.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(rows), total or 0
