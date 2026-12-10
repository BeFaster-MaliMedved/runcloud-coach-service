"""Plan-change proposals: preview, explicit approval, rejection."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from app.api.coach_schemas import ProposalOut
from app.api.deps import BearerToken, Clients, DbSession, UserKey
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND, ErrorResponse
from app.services import proposals

router = APIRouter(prefix="/v1/proposals", tags=["proposals"], responses=AUTH_ERRORS)
UNAVAILABLE = {503: {"model": ErrorResponse, "description": "Training Plan Service unavailable"}}


@router.get("/{proposal_id}", summary="A proposal with its validated preview", responses=NOT_FOUND)
def get(
    proposal_id: uuid.UUID, user: UserKey, token: BearerToken, session: DbSession, clients: Clients
) -> ProposalOut:
    return ProposalOut.of(
        proposals.get(session, clients, user_key=user, token=token, proposal_id=proposal_id)
    )


@router.post(
    "/{proposal_id}/accept",
    summary="Approve and apply (idempotent: accepting twice applies once)",
    responses={**NOT_FOUND, **CONFLICT, **INVALID, **UNAVAILABLE},
)
def accept(
    proposal_id: uuid.UUID, user: UserKey, token: BearerToken, session: DbSession, clients: Clients
) -> ProposalOut:
    return ProposalOut.of(
        proposals.accept(session, clients, user_key=user, token=token, proposal_id=proposal_id)
    )


@router.post(
    "/{proposal_id}/reject",
    summary="Reject: the plan stays unchanged",
    responses={**NOT_FOUND, **CONFLICT, **UNAVAILABLE},
)
def reject(
    proposal_id: uuid.UUID, user: UserKey, token: BearerToken, session: DbSession, clients: Clients
) -> ProposalOut:
    return ProposalOut.of(
        proposals.reject(session, clients, user_key=user, token=token, proposal_id=proposal_id)
    )


@router.post(
    "/{proposal_id}/revalidate",
    summary="Validate again a proposal the training service could not validate yet",
    responses={**NOT_FOUND, **CONFLICT, **UNAVAILABLE},
)
def revalidate(
    proposal_id: uuid.UUID, user: UserKey, token: BearerToken, session: DbSession, clients: Clients
) -> ProposalOut:
    return ProposalOut.of(
        proposals.revalidate(session, clients, user_key=user, token=token, proposal_id=proposal_id)
    )
