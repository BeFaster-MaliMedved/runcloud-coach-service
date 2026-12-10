"""Clients for the User, Activity and Training Plan services (their APIs over the internal
network, never their databases).

The caller's validated access token is relayed, so every service authorizes the request exactly
as for the user: the coach can only read the caller's own data. The Training Plan Service's
internal proposal endpoints additionally require the coach's shared secret (X-Internal-Token).
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Any

import httpx

from app.core.config import Settings

logger = logging.getLogger(__name__)


class DependencyError(Exception):
    """A downstream call failed. `unavailable`: unreachable/timeout/5xx (safe to retry)."""

    def __init__(
        self,
        service: str,
        message: str,
        *,
        status: int | None = None,
        unavailable: bool = False,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.service = service
        self.message = message
        self.status = status
        self.unavailable = unavailable
        self.body = body or {}

    @property
    def code(self) -> str | None:
        error = self.body.get("error")
        return error.get("code") if isinstance(error, dict) else None

    @property
    def details(self) -> Any:
        error = self.body.get("error")
        return error.get("details") if isinstance(error, dict) else None


class ServiceClients:
    def __init__(self, settings: Settings, http: httpx.Client) -> None:
        self.user_url = settings.user_service_url.rstrip("/")
        self.activity_url = settings.activity_service_url.rstrip("/")
        self.training_url = settings.training_service_url.rstrip("/")
        self.internal_token = settings.internal_coach_token
        self.http = http

    # ------------------------------------------------------------------------------- transport
    def _call(
        self,
        service: str,
        method: str,
        url: str,
        token: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        internal: bool = False,
        ok: tuple[int, ...] = (200,),
    ) -> Any:
        headers = {"Authorization": f"Bearer {token}"}
        if internal:
            if self.internal_token is None:
                raise DependencyError(
                    service, "INTERNAL_COACH_TOKEN is not configured.", unavailable=True
                )
            headers["X-Internal-Token"] = self.internal_token.get_secret_value()
        try:
            response = self.http.request(method, url, params=params, json=json, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("%s unreachable: %s", service, type(exc).__name__)
            raise DependencyError(
                service, f"The {service} is not reachable right now.", unavailable=True
            ) from None
        if response.status_code in ok:
            return response.json() if response.content else None
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 500:
            logger.warning("%s answered HTTP %s", service, response.status_code)
        raise DependencyError(
            service,
            f"The {service} answered HTTP {response.status_code}.",
            status=response.status_code,
            unavailable=response.status_code >= 500,
            body=body if isinstance(body, dict) else {},
        )

    # ---------------------------------------------------------------------------- User Service
    def preferences(self, token: str) -> dict[str, Any]:
        return self._call("User Service", "GET", f"{self.user_url}/v1/me/preferences", token)

    def unavailability(self, token: str) -> list[dict[str, Any]]:
        return self._call("User Service", "GET", f"{self.user_url}/v1/me/unavailability", token)

    # ------------------------------------------------------------------------ Activity Service
    def activities(
        self, token: str, date_from: date, date_to: date, limit: int
    ) -> list[dict[str, Any]]:
        data = self._call(
            "Activity Service",
            "GET",
            f"{self.activity_url}/v1/activities",
            token,
            params={
                "page": 1,
                "page_size": max(1, min(limit, 100)),
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "sort_by": "date",
                "order": "desc",
            },
        )
        return list(data.get("items") or [])

    def activity(self, token: str, activity_id: uuid.UUID) -> dict[str, Any]:
        return self._call(
            "Activity Service", "GET", f"{self.activity_url}/v1/activities/{activity_id}", token
        )

    # ------------------------------------------------------------------- Training Plan Service
    def active_plan(self, token: str) -> dict[str, Any] | None:
        try:
            return self._call(
                "Training Plan Service", "GET", f"{self.training_url}/v1/plans/active", token
            )
        except DependencyError as exc:
            if exc.status == 404:
                return None
            raise

    def calendar(
        self, token: str, plan_id: uuid.UUID | str, date_from: date, date_to: date
    ) -> dict[str, Any]:
        return self._call(
            "Training Plan Service",
            "GET",
            f"{self.training_url}/v1/plans/{plan_id}/calendar",
            token,
            params={"from": date_from.isoformat(), "to": date_to.isoformat()},
        )

    def versions(self, token: str, plan_id: uuid.UUID | str) -> list[dict[str, Any]]:
        return self._call(
            "Training Plan Service",
            "GET",
            f"{self.training_url}/v1/plans/{plan_id}/versions",
            token,
        )

    def validate_proposal(self, token: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._call(
            "Training Plan Service",
            "POST",
            f"{self.training_url}/internal/v1/proposals/validate",
            token,
            json=body,
            internal=True,
        )

    def apply_proposal(self, token: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._call(
            "Training Plan Service",
            "POST",
            f"{self.training_url}/internal/v1/proposals/apply",
            token,
            json=body,
            internal=True,
        )

    def proposal_status(self, token: str, proposal_id: uuid.UUID) -> dict[str, Any] | None:
        try:
            return self._call(
                "Training Plan Service",
                "GET",
                f"{self.training_url}/internal/v1/proposals/{proposal_id}",
                token,
                internal=True,
            )
        except DependencyError as exc:
            if exc.status == 404:
                return None
            raise
