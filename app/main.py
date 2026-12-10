"""FastAPI application factory for the RunCloud AI Coach Service.

Run with: uvicorn --factory app.main:create_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.api.routes import auth, conversations, feedback, health, proposals, root
from app.api.schemas import ErrorResponse
from app.core.config import SERVICE_TITLE, SERVICE_VERSION, Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestIdMiddleware
from app.core.security import create_token_validator
from app.db.session import create_db_engine, create_session_factory
from app.providers import build_provider
from app.providers.base import CoachProvider
from app.services.clients import ServiceClients


def create_app(
    settings: Settings | None = None,
    *,
    auth_transport: httpx.BaseTransport | None = None,
    services_transport: httpx.BaseTransport | None = None,
    provider: CoachProvider | None = None,
) -> FastAPI:
    """`auth_transport` / `services_transport` / `provider` let tests serve OIDC metadata and
    JWKS, stub the other services and replace the LLM without network access."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    auth_http = httpx.Client(timeout=settings.auth_http_timeout_seconds, transport=auth_transport)
    services_http = httpx.Client(
        timeout=settings.service_http_timeout_seconds, transport=services_transport
    )
    llm_http = httpx.Client(timeout=settings.coach_llm_timeout_seconds)
    engine = create_db_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            engine.dispose()
            auth_http.close()
            services_http.close()
            llm_http.close()

    app = FastAPI(
        title=f"RunCloud {SERVICE_TITLE}",
        version=SERVICE_VERSION,
        description=(
            "AI coach conversations, chat history, workout feedback and structured "
            "proposals for training-plan modifications."
        ),
        lifespan=lifespan,
        responses={500: {"model": ErrorResponse}},
    )
    app.state.settings = settings
    app.state.token_validator = create_token_validator(settings, auth_http)
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.clients = ServiceClients(settings, services_http)
    app.state.provider = provider or build_provider(settings, llm_http)

    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    app.include_router(root.router)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(conversations.router)
    app.include_router(proposals.router)
    app.include_router(feedback.router)
    return app
