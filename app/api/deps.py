"""Request-scoped dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.security import CurrentPrincipal
from app.providers.base import CoachProvider
from app.services.clients import ServiceClients


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_clients(request: Request) -> ServiceClients:
    return request.app.state.clients


def get_provider(request: Request) -> CoachProvider:
    return request.app.state.provider


def user_key(principal: CurrentPrincipal) -> str:
    """The caller's identity, only ever from the verified token (never from a request body)."""
    return principal.user_key


def bearer_token(request: Request, _principal: CurrentPrincipal) -> str:
    """The caller's validated access token, relayed to the other services."""
    return request.headers["authorization"].split(" ", 1)[1].strip()


DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings_dep)]
Clients = Annotated[ServiceClients, Depends(get_clients)]
Provider = Annotated[CoachProvider, Depends(get_provider)]
UserKey = Annotated[str, Depends(user_key)]
BearerToken = Annotated[str, Depends(bearer_token)]
