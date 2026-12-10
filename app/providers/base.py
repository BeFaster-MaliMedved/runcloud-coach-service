"""Coach LLM provider interface. Providers return the model's raw text; parsing and checks are
done by the chat service, identically for every provider."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.domain.context import CoachContext


@dataclass(frozen=True)
class Message:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass(frozen=True)
class CoachRequest:
    context: CoachContext
    history: list[Message]
    message: str
    messages: list[Message]
    schema: dict[str, Any]
    schema_name: str = "coach_reply"


@dataclass(frozen=True)
class ProviderResult:
    text: str
    provider: str
    model: str
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


class ProviderError(Exception):
    """A failed call. `transient` errors are retried (bounded); others fail at once.

    Messages are user-safe: they never contain credentials, prompts or the model's output.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        transient: bool,
        retry_after: float | None = None,
        invalid_output: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.transient = transient
        self.retry_after = retry_after
        self.invalid_output = invalid_output


class CoachProvider(Protocol):
    name: str
    model: str

    def generate(self, request: CoachRequest) -> ProviderResult: ...
