"""Plan-change proposal lifecycle in the AI Coach Service.

States (explicit transitions, enforced by `_move` and database CHECK constraints):

    draft ──────────────► validating ──► ready_for_review ──► applying ──► accepted
      ▲  (Training Plan       │  │            │    │   │          │ │ │
      │   Service down)       │  └► invalid   │    │   │          │ │ └► stale / invalid
      └───────────────────────┘     stale ◄───┘    │   └► rejected│ └──► rejected (never applied)
                                                   └► expired     └────► (stays applying while
                                                                          the result is unknown)

The Training Plan Service is the only authority on validity and the only one that changes
plans. Acceptance is idempotent end to end: the proposal id is the idempotency key of the apply
call, so a retry after an unknown result (timeout, crash between the two services) can never
apply the change twice; it only learns the earlier result.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import PlanChangeProposal
from app.domain.coach_output import PROPOSAL_SCHEMA_VERSION, CoachReply
from app.domain.context import CoachContext
from app.services.clients import DependencyError, ServiceClients

logger = logging.getLogger(__name__)

TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"validating", "rejected", "expired"}),
    "validating": frozenset({"ready_for_review", "invalid", "stale", "draft"}),
    "ready_for_review": frozenset({"applying", "rejected", "expired", "stale", "invalid"}),
    "applying": frozenset({"accepted", "stale", "invalid", "rejected"}),
    "accepted": frozenset(),
    "rejected": frozenset(),
    "invalid": frozenset(),
    "expired": frozenset(),
    "stale": frozenset(),
}
OPEN = frozenset({"draft", "validating", "ready_for_review"})


def _now() -> datetime:
    return datetime.now(UTC)


def _move(proposal: PlanChangeProposal, status: str, *, error: str | None = None) -> None:
    if status not in TRANSITIONS[proposal.status]:
        raise ServiceError(
            409,
            f"A {proposal.status.replace('_', ' ')} proposal cannot become {status}.",
            code="invalid_transition",
        )
    proposal.status = status
    proposal.updated_at = _now()
    if error is not None:
        proposal.last_error = error[:300]
    if status in ("accepted", "rejected", "invalid", "stale", "expired"):
        proposal.decided_at = proposal.decided_at or _now()


def _body(proposal: PlanChangeProposal) -> dict[str, Any]:
    return {
        "schema_version": proposal.schema_version,
        "proposal_id": str(proposal.id),
        "plan_id": str(proposal.plan_id),
        "base_version": proposal.base_version,
        "operations": proposal.operations,
        "origin": {
            "source": "ai_coach",
            "conversation_id": str(proposal.conversation_id) if proposal.conversation_id else None,
            "source_message_id": (
                str(proposal.source_message_id) if proposal.source_message_id else None
            ),
        },
    }


def _validate(session: Session, clients: ServiceClients, token: str, p: PlanChangeProposal) -> None:
    """Ask the Training Plan Service; record its verdict. Commits."""
    _move(p, "validating")
    session.commit()
    try:
        result = clients.validate_proposal(token, _body(p))
    except DependencyError as exc:
        if exc.unavailable:
            _move(p, "draft", error="The training service could not validate this proposal yet.")
        elif exc.code in ("stale_proposal", "plan_not_active"):
            _move(p, "stale", error=_message(exc))
        else:
            # 404 (no such plan for this user) or 422 (schema): never valid.
            p.validation = {"errors": [{"code": exc.code or "invalid", "message": _message(exc)}]}
            _move(p, "invalid", error=_message(exc))
        session.commit()
        return
    p.validation = {
        "valid": result["valid"],
        "errors": result["errors"],
        "warnings": result["warnings"],
        "changes": result["changes"],
        "current_version": result["current_version"],
    }
    _move(p, "ready_for_review" if result["valid"] else "invalid")
    if not result["valid"]:
        p.last_error = "; ".join(e["message"] for e in result["errors"])[:300]
    session.commit()


def _message(exc: DependencyError) -> str:
    error = exc.body.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return exc.message


def create(
    session: Session,
    settings: Settings,
    clients: ServiceClients,
    *,
    user_key: str,
    token: str,
    conversation_id: uuid.UUID,
    source_message_id: uuid.UUID,
    context: CoachContext,
    reply: CoachReply,
    operations: list[dict[str, Any]],
) -> PlanChangeProposal:
    assert context.plan is not None
    proposal = PlanChangeProposal(
        id=uuid.uuid4(),
        user_key=user_key,
        conversation_id=conversation_id,
        source_message_id=source_message_id,
        plan_id=uuid.UUID(context.plan.id),
        base_version=context.plan.version,
        status="draft",
        schema_version=PROPOSAL_SCHEMA_VERSION,
        operations=operations,
        summary=(reply.proposal.summary or reply.reply)[:2000],
        assumptions=[a[:300] for a in reply.assumptions[:10]],
        conflicts=[c[:300] for c in reply.conflicts[:10]],
        expires_at=_now() + timedelta(hours=settings.proposal_ttl_hours),
    )
    session.add(proposal)
    session.commit()
    _validate(session, clients, token, proposal)
    return proposal


def owned(session: Session, user_key: str, proposal_id: uuid.UUID) -> PlanChangeProposal:
    proposal = session.get(PlanChangeProposal, proposal_id)
    if proposal is None or proposal.user_key != user_key:
        raise ServiceError(404, "Proposal not found.", code="proposal_not_found")
    return proposal


def _expire_if_due(session: Session, proposal: PlanChangeProposal) -> None:
    if proposal.status in ("draft", "ready_for_review") and _now() >= proposal.expires_at:
        _move(proposal, "expired", error="The proposal expired before it was accepted.")
        session.commit()


def _reconcile(
    session: Session, clients: ServiceClients, token: str, p: PlanChangeProposal
) -> bool:
    """For a proposal whose application result is unknown: ask the Training Plan Service.

    Returns True when it is known to be applied (then it is marked accepted).
    """
    status = clients.proposal_status(token, p.id)
    if status is None:
        return False
    p.applied_version = status["applied_version"]
    _move(p, "accepted")
    session.commit()
    return True


def get(
    session: Session, clients: ServiceClients, *, user_key: str, token: str, proposal_id: uuid.UUID
) -> PlanChangeProposal:
    proposal = owned(session, user_key, proposal_id)
    _expire_if_due(session, proposal)
    if proposal.status == "applying":
        # Still unknown when unreachable; the user can retry the acceptance.
        with contextlib.suppress(DependencyError):
            _reconcile(session, clients, token, proposal)
    return proposal


def revalidate(
    session: Session, clients: ServiceClients, *, user_key: str, token: str, proposal_id: uuid.UUID
) -> PlanChangeProposal:
    proposal = owned(session, user_key, proposal_id)
    _expire_if_due(session, proposal)
    if proposal.status != "draft":
        raise ServiceError(
            409,
            "Only a proposal that could not be validated yet can be validated again.",
            code="proposal_not_draft",
        )
    _validate(session, clients, token, proposal)
    if proposal.status == "draft":
        raise ServiceError(
            503,
            "The training service is still not reachable; try again shortly.",
            code="dependency_unavailable",
            headers={"Retry-After": "10"},
        )
    return proposal


CLOSED_MESSAGES = {
    "rejected": "You rejected this proposal.",
    "invalid": "This proposal is not valid for your plan and cannot be applied.",
    "expired": "This proposal expired. Ask the coach again for a new one.",
    "stale": "Your plan changed after this proposal was made, so it was not applied. Ask the "
    "coach again and it will make a new proposal from your current plan.",
}


def accept(
    session: Session, clients: ServiceClients, *, user_key: str, token: str, proposal_id: uuid.UUID
) -> PlanChangeProposal:
    """Apply an approved proposal through the Training Plan Service (idempotent)."""
    p = owned(session, user_key, proposal_id)
    _expire_if_due(session, p)
    if p.status == "accepted":
        return p  # duplicate acceptance: same result, nothing applied again
    if p.status in CLOSED_MESSAGES:
        raise ServiceError(409, CLOSED_MESSAGES[p.status], code=f"proposal_{p.status}")
    if p.status in ("draft", "validating"):
        raise ServiceError(
            409,
            "This proposal has not been validated by the training service yet.",
            code="proposal_not_validated",
        )
    if p.status == "ready_for_review":
        p.approved_at = _now()
        _move(p, "applying")
        session.commit()
    assert p.status == "applying" and p.approved_at is not None
    body = {**_body(p), "approved_at": p.approved_at.isoformat()}
    try:
        result = clients.apply_proposal(token, body)
    except DependencyError as exc:
        if exc.unavailable or exc.status is None:
            p.last_error = "The result of applying this proposal is not known yet."
            session.commit()
            logger.warning("proposal %s: application result unknown (%s)", p.id, exc.message)
            raise ServiceError(
                503,
                "The training service did not confirm the change. Your plan was either not "
                "changed or changed exactly once; retry accepting to find out. It will never be "
                "applied twice.",
                code="application_unknown",
                headers={"Retry-After": "5"},
            ) from None
        if exc.code in ("stale_proposal", "plan_not_active"):
            _move(p, "stale", error=_message(exc))
            session.commit()
            raise ServiceError(
                409, CLOSED_MESSAGES["stale"], code="proposal_stale", details=exc.details
            ) from None
        p.validation = {
            **(p.validation or {}),
            "valid": False,
            "errors": exc.details if isinstance(exc.details, list) else [],
        }
        _move(p, "invalid", error=_message(exc))
        session.commit()
        raise ServiceError(
            422 if exc.status == 422 else 409,
            "The training service rejected the change for your current plan: " + _message(exc),
            code="proposal_invalid",
            details=exc.details,
        ) from None
    p.applied_version = result["applied_version"]
    p.last_error = None
    _move(p, "accepted")
    session.commit()
    logger.info("proposal %s accepted: plan version %s", p.id, p.applied_version)
    return p


def reject(
    session: Session, clients: ServiceClients, *, user_key: str, token: str, proposal_id: uuid.UUID
) -> PlanChangeProposal:
    p = owned(session, user_key, proposal_id)
    _expire_if_due(session, p)
    if p.status == "rejected":
        return p
    if p.status == "applying":
        # The approval was sent: only reject if it is certain that nothing was applied.
        try:
            applied = _reconcile(session, clients, token, p)
        except DependencyError:
            raise ServiceError(
                503,
                "The training service is not reachable, so it is unknown whether the approved "
                "change was applied. Try again shortly.",
                code="dependency_unavailable",
            ) from None
        if applied:
            raise ServiceError(409, "This proposal was already applied.", code="proposal_accepted")
    elif p.status not in OPEN:
        raise ServiceError(
            409, CLOSED_MESSAGES.get(p.status, "This proposal is closed."), code="proposal_closed"
        )
    _move(p, "rejected")
    session.commit()
    return p


def reject_open_for_conversation(session: Session, conversation_id: uuid.UUID) -> None:
    """Deleting a conversation withdraws its open (not yet approved) proposals."""
    rows = session.scalars(
        select(PlanChangeProposal).where(
            PlanChangeProposal.conversation_id == conversation_id,
            PlanChangeProposal.status.in_(OPEN),
        )
    ).all()
    for proposal in rows:
        proposal.status = "rejected"
        proposal.decided_at = _now()
        proposal.last_error = "The conversation was deleted."
