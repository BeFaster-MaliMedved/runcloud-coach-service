"""Fixtures for the coach's database tests (PostgreSQL via TEST_DATABASE_URL)."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from alembic import command
from app.main import create_app
from app.providers.base import CoachRequest, ProviderError, ProviderResult
from app.providers.mock import MockCoachProvider
from runcloud_auth.testing import TestIdentityProvider
from tests.conftest import SettingsFactory
from tests.support import INTERNAL_TOKEN, FakeServices, FakeUser

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TABLES = "plan_change_proposals, chat_messages, conversations, workout_feedback"


@pytest.fixture(scope="session")
def coach_db() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")
    return url


class ScriptedProvider:
    """Plays back answers/errors in order, then falls back to the mock coach. Records requests."""

    name = "scripted"
    model = "scripted-v1"

    def __init__(self) -> None:
        self.script: list[str | ProviderError | dict[str, Any]] = []
        self.requests: list[CoachRequest] = []
        self.usage: dict[str, int] = {}
        self.mock = MockCoachProvider()

    def generate(self, request: CoachRequest) -> ProviderResult:
        self.requests.append(request)
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, ProviderError):
                raise item
            text = item if isinstance(item, str) else json.dumps(item)
            return ProviderResult(
                text=text, provider=self.name, model=self.model, usage=dict(self.usage)
            )
        result = self.mock.generate(request)
        return ProviderResult(
            text=result.text, provider=self.name, model=self.model, usage=dict(self.usage)
        )

    def prompt_text(self) -> str:
        return "\n".join(m.content for r in self.requests for m in r.messages)


@pytest.fixture
def services() -> FakeServices:
    return FakeServices()


@pytest.fixture
def provider() -> ScriptedProvider:
    return ScriptedProvider()


@pytest.fixture
def make_app(
    coach_db: str,
    make_settings: SettingsFactory,
    idp: TestIdentityProvider,
    services: FakeServices,
    provider: ScriptedProvider,
) -> Callable[..., FastAPI]:
    def _make(**overrides: Any) -> FastAPI:
        settings = make_settings(
            database_url=coach_db,
            internal_coach_token=INTERNAL_TOKEN,
            coach_llm_max_retries=1,
            **overrides,
        )
        application = create_app(
            settings,
            auth_transport=idp.transport(),
            services_transport=httpx.MockTransport(services),
            provider=provider,
        )
        with application.state.session_factory() as session:
            session.execute(text(f"TRUNCATE {TABLES}"))
            session.commit()
        return application

    return _make


@pytest.fixture
def app(make_app: Callable[..., FastAPI]) -> FastAPI:
    return make_app()


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@dataclass
class User:
    headers: dict[str, str]
    fake: FakeUser
    user_key: str


@pytest.fixture
def make_user(idp: TestIdentityProvider, services: FakeServices) -> Callable[..., User]:
    def _make(**kwargs: Any) -> User:
        object_id = str(uuid.uuid4())
        token = idp.issue_token(object_id=object_id)
        fake = services.add(token, **kwargs)
        return User({"Authorization": f"Bearer {token}"}, fake, f"{idp.tenant_id}:{object_id}")

    return _make
