"""Service configuration, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVICE_NAME = "coach-service"
SERVICE_TITLE = "AI Coach Service"
SERVICE_VERSION = "0.1.0"

DATABASE_URL_SCHEME = "postgresql+psycopg://"


class ConfigurationError(RuntimeError):
    """Raised at startup when required configuration is missing or invalid."""


class Settings(BaseSettings):
    """All runtime settings. Field names map to upper-case environment variables."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["local", "test", "dev", "prod"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: str = Field(
        description="SQLAlchemy URL of this service's own database (postgresql+psycopg://...).",
    )
    db_connect_timeout_seconds: int = Field(default=3, ge=1, le=30)

    # Microsoft Entra External ID access-token validation.
    auth_tenant_id: str = Field(description="Directory (tenant) ID of the External ID tenant.")
    auth_oidc_metadata_url: str = Field(description="Tenant OpenID Connect metadata URL.")
    auth_audience: str = Field(
        description="Accepted token audience(s), comma-separated: the API application (client) ID."
    )
    auth_required_scopes: str = Field(
        default="RunCloud.Access", description="Space-separated delegated scopes required."
    )
    auth_jwks_cache_seconds: int = Field(default=3600, ge=60, le=86400)
    auth_http_timeout_seconds: float = Field(default=5, gt=0, le=30)

    # Other services (their APIs over the internal network, never their databases).
    user_service_url: str = "http://user-service:8000"
    activity_service_url: str = "http://activity-service:8000"
    training_service_url: str = "http://training-service:8000"
    service_http_timeout_seconds: float = Field(default=5, gt=0, le=30)
    # Shared secret presented to the Training Plan Service's /internal proposal endpoints.
    internal_coach_token: SecretStr | None = Field(
        default=None, min_length=32, description="Never commit it."
    )

    # Coach LLM (separate from the Training Plan Service's generation settings). "mock" is
    # deterministic and free; "openai_compatible" calls a documented chat-completions API.
    coach_llm_provider: Literal["mock", "openai_compatible"] = "mock"
    coach_llm_base_url: str = "https://api.groq.com/openai/v1"
    coach_llm_model: str = "openai/gpt-oss-120b"
    coach_llm_api_key: SecretStr | None = Field(default=None, description="Never commit it.")
    coach_llm_timeout_seconds: float = Field(default=45, gt=0, le=120)
    coach_llm_max_retries: int = Field(default=1, ge=0, le=3)
    coach_llm_max_output_tokens: int = Field(default=4000, ge=500, le=32000)
    coach_llm_temperature: float = Field(default=0.3, ge=0, le=2)
    coach_llm_reasoning_effort: Literal["", "low", "medium", "high"] = "low"
    coach_llm_strict_schema: bool = True

    # Context size and cost controls.
    coach_max_message_chars: int = Field(default=2000, ge=100, le=8000)
    coach_history_messages: int = Field(default=12, ge=0, le=50)
    coach_history_chars: int = Field(default=6000, ge=0, le=40000)
    # The calendar window (recent + upcoming) must stay within 62 days.
    coach_upcoming_days: int = Field(default=21, ge=7, le=31)
    coach_recent_days: int = Field(default=14, ge=3, le=30)
    coach_max_activities: int = Field(default=10, ge=0, le=50)
    coach_messages_per_minute: int = Field(default=6, ge=1, le=120)
    coach_daily_token_budget: int = Field(
        default=200_000, ge=0, description="Per user and UTC day; 0 disables the limit."
    )
    proposal_ttl_hours: int = Field(default=24, ge=1, le=168)

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        if not value.startswith(DATABASE_URL_SCHEME):
            raise ValueError(
                f"must start with '{DATABASE_URL_SCHEME}', e.g. "
                f"{DATABASE_URL_SCHEME}coach_app:<password>@localhost:5432/coach_db"
            )
        return value

    @field_validator("auth_tenant_id")
    @classmethod
    def _check_tenant_id(cls, value: str) -> str:
        try:
            return str(UUID(value))
        except ValueError:
            raise ValueError("must be the tenant's directory ID (a GUID)") from None

    @field_validator("auth_audience", "auth_required_scopes")
    @classmethod
    def _check_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @model_validator(mode="after")
    def _check_metadata_url(self) -> Settings:
        scheme = urlparse(self.auth_oidc_metadata_url).scheme
        if scheme != "https" and not (scheme == "http" and self.app_env == "test"):
            raise ValueError(
                "AUTH_OIDC_METADATA_URL must use https (http is accepted only when APP_ENV=test)"
            )
        return self

    @model_validator(mode="after")
    def _check_llm(self) -> Settings:
        if self.coach_llm_provider == "openai_compatible":
            key = self.coach_llm_api_key
            if key is None or not key.get_secret_value().strip():
                raise ValueError(
                    "COACH_LLM_API_KEY is required when COACH_LLM_PROVIDER=openai_compatible"
                )
            scheme = urlparse(self.coach_llm_base_url).scheme
            if scheme != "https" and not (scheme == "http" and self.app_env == "test"):
                raise ValueError("COACH_LLM_BASE_URL must use https (http only when APP_ENV=test)")
        return self

    @property
    def auth_audiences(self) -> tuple[str, ...]:
        return tuple(part.strip() for part in self.auth_audience.split(",") if part.strip())

    @property
    def auth_required_scope_set(self) -> frozenset[str]:
        return frozenset(self.auth_required_scopes.split())


def load_settings(**overrides: object) -> Settings:
    """Build settings, turning validation errors into one actionable message."""
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            variable = "_".join(str(part) for part in error["loc"]).upper() or "SETTINGS"
            problems.append(f"  - {variable}: {error['msg']}")
        raise ConfigurationError(
            f"{SERVICE_NAME}: invalid configuration\n"
            + "\n".join(problems)
            + "\nSet these environment variables or add them to a .env file (see .env.example)."
        ) from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()
