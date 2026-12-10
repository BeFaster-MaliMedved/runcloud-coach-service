"""AI Coach API: conversations, context retrieval, LLM handling, proposals, approval, feedback
and isolation (PostgreSQL via TEST_DATABASE_URL; other services and the LLM are test doubles)."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.db.models import ChatMessage, PlanChangeProposal
from app.domain.context import WEEKDAYS
from app.providers.base import ProviderError
from tests.integration.conftest import ScriptedProvider
from tests.support import FakeServices, today

pytestmark = pytest.mark.integration


def _conversation(api: TestClient, user, title: str | None = None) -> dict[str, Any]:
    response = api.post("/v1/conversations", json={"title": title}, headers=user.headers)
    assert response.status_code == 201, response.text
    return response.json()


def _send(api: TestClient, user, conversation_id: str, content: str, **extra: Any):
    return api.post(
        f"/v1/conversations/{conversation_id}/messages",
        json={"content": content, **extra},
        headers=user.headers,
    )


def _ask(api: TestClient, user, content: str) -> dict[str, Any]:
    conversation = _conversation(api, user)
    response = _send(api, user, conversation["id"], content)
    assert response.status_code == 201, response.text
    return response.json()


def _internal_calls(services: FakeServices, kind: str) -> int:
    return sum(1 for c in services.calls if c.endswith(f"/internal/v1/proposals/{kind}"))


def _tomorrow_name() -> str:
    return WEEKDAYS[(today() + timedelta(days=1)).weekday()]


def _proposal_request(user) -> str:
    """A day with a changeable workout, phrased as the user would."""
    for offset in range(1, 7):
        day = today() + timedelta(days=offset)
        workout = user.fake.on(day)
        if workout and workout["editable"]:
            return f"I can't run on {day.isoformat()}."
    raise AssertionError("no workout in the next days")


# ---------------------------------------------------------------------------------- conversations
def test_conversation_lifecycle_and_ordering(api, make_user) -> None:
    user = make_user()
    first = _conversation(api, user, "First")
    second = _conversation(api, user)
    assert second["title"] == "New conversation"
    for text in ("What is my plan for this week?", "How many weeks until my race?"):
        assert _send(api, user, first["id"], text).status_code == 201

    listed = api.get("/v1/conversations", headers=user.headers).json()
    assert listed["total"] == 2
    assert listed["items"][0]["id"] == first["id"]  # most recently active first
    page = api.get("/v1/conversations", params={"page_size": 1, "page": 2}, headers=user.headers)
    assert page.json()["items"][0]["id"] == second["id"]

    messages = api.get(f"/v1/conversations/{first['id']}/messages", headers=user.headers).json()
    roles = [m["role"] for m in messages["items"]]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert messages["items"][0]["content"] == "What is my plan for this week?"
    assert messages["items"][1]["reply_to_id"] == messages["items"][0]["id"]
    assert messages["has_more"] is False
    # Paging back from the last message.
    older = api.get(
        f"/v1/conversations/{first['id']}/messages",
        params={"limit": 2, "before": messages["items"][2]["id"]},
        headers=user.headers,
    ).json()
    assert [m["id"] for m in older["items"]] == [m["id"] for m in messages["items"][:2]]
    latest = api.get(
        f"/v1/conversations/{first['id']}/messages", params={"limit": 3}, headers=user.headers
    ).json()
    assert latest["has_more"] is True and len(latest["items"]) == 3

    # A conversation without a title is named after its first message.
    _send(api, user, second["id"], "Why do I have intervals this week?")
    assert (
        api.get(f"/v1/conversations/{second['id']}", headers=user.headers)
        .json()["title"]
        .startswith("Why do I")
    )


def test_archive_and_delete(api, make_user) -> None:
    user = make_user()
    conversation = _conversation(api, user)
    _send(api, user, conversation["id"], "How many weeks until my race?")
    archived = api.patch(
        f"/v1/conversations/{conversation['id']}", json={"archived": True}, headers=user.headers
    )
    assert archived.json()["archived_at"] is not None
    assert api.get("/v1/conversations", headers=user.headers).json()["total"] == 0
    assert (
        api.get("/v1/conversations", params={"archived": True}, headers=user.headers).json()[
            "total"
        ]
        == 1
    )
    assert _send(api, user, conversation["id"], "Hi").status_code == 409
    # History stays readable while archived.
    assert (
        len(
            api.get(
                f"/v1/conversations/{conversation['id']}/messages", headers=user.headers
            ).json()["items"]
        )
        == 2
    )
    assert (
        api.delete(f"/v1/conversations/{conversation['id']}", headers=user.headers).status_code
        == 204
    )
    assert (
        api.get(f"/v1/conversations/{conversation['id']}", headers=user.headers).status_code == 404
    )


def test_conversations_are_isolated(api, app, make_user) -> None:
    owner, other = make_user(), make_user()
    conversation = _conversation(api, owner)
    _send(api, owner, conversation["id"], "How many weeks until my race?")
    cid = conversation["id"]
    assert api.get(f"/v1/conversations/{cid}", headers=other.headers).status_code == 404
    assert api.get(f"/v1/conversations/{cid}/messages", headers=other.headers).status_code == 404
    assert _send(api, other, cid, "hello").status_code == 404
    assert api.delete(f"/v1/conversations/{cid}", headers=other.headers).status_code == 404
    assert api.get("/v1/conversations", headers=other.headers).json()["total"] == 0
    assert api.get("/v1/conversations").status_code == 401


def test_invalid_messages(api, make_user) -> None:
    user = make_user()
    cid = _conversation(api, user)["id"]
    assert _send(api, user, cid, "").status_code == 422
    assert _send(api, user, cid, "   ").status_code == 422
    assert _send(api, user, cid, "x" * 2001).json()["error"]["code"] == "message_too_long"
    assert (
        api.post(
            f"/v1/conversations/{cid}/messages",
            json={"content": "hi", "role": "system"},
            headers=user.headers,
        ).status_code
        == 422
    )
    assert (
        api.post(
            f"/v1/conversations/{uuid.uuid4()}/messages",
            json={"content": "hi"},
            headers=user.headers,
        ).status_code
        == 404
    )


# ---------------------------------------------------------------------------------- context
def test_plan_question_uses_the_actual_plan(api, make_user, provider: ScriptedProvider) -> None:
    user = make_user()
    result = _ask(api, user, "What is my training plan for this week?")
    reply = result["assistant_message"]
    assert reply["intent"] == "training_explanation"
    context = result["context"]
    assert context["sources"]["plan"] == "ok"
    assert context["plan_version"] == user.fake.version
    week_ids = {ref["id"] for ref in reply["context"]["workout_refs"]}
    assert all(ref["label"] for ref in reply["context"]["workout_refs"])
    assert week_ids and week_ids <= set(user.fake.workouts)
    for workout_id in week_ids:
        assert user.fake.workouts[workout_id]["date"] in reply["content"]
    # Simple question: the profile was not needed, nothing was fetched from it.
    assert context["sources"]["profile"] == "not_requested"


def test_race_and_explanations(api, make_user) -> None:
    user = make_user()
    race = _ask(api, user, "How many weeks until my race?")["assistant_message"]
    assert "City 10K" in race["content"] and "40 days" in race["content"]
    why = _ask(api, user, "Why do I have intervals this week?")["assistant_message"]
    assert why["intent"] == "training_explanation" and "VO2max" in why["content"]
    meaning = _ask(api, user, "What does recovery pace mean?")["assistant_message"]
    assert meaning["intent"] == "general_question" and "Recovery pace" in meaning["content"]
    other = _ask(api, user, "Tell me a joke about the weather")["assistant_message"]
    assert other["intent"] == "unsupported"
    pain = _ask(api, user, "My knee hurts after running, what is wrong?")["assistant_message"]
    assert "doctor" in pain["content"] and pain["proposal_id"] is None


def test_recent_activity_and_missing_data(api, make_user) -> None:
    user = make_user()
    result = _ask(api, user, "Was my last run faster than planned?")
    assert "6.1 km" in result["assistant_message"]["content"]
    assert result["context"]["recent_activities"] == 1
    empty = make_user()
    empty.fake.activities.clear()
    reply = _ask(api, empty, "Was my last run faster than planned?")["assistant_message"]
    assert "don't see any recorded runs" in reply["content"]
    no_plan = make_user(has_plan=False)
    result = _ask(api, no_plan, "What is my plan for this week?")
    assert result["context"]["sources"]["plan"] == "none"
    assert "don't have an active training plan" in result["assistant_message"]["content"]


def test_unavailable_services_are_reported_not_fatal(
    api, make_user, services: FakeServices
) -> None:
    user = make_user()
    services.down.update({"training", "activity"})
    result = _ask(api, user, "Was my last run faster than planned this week?")
    assert result["context"]["sources"]["plan"] == "unavailable"
    assert result["context"]["sources"]["activities"] == "unavailable"
    assert "can't reach" in result["assistant_message"]["content"]
    services.down.clear()
    services.down.add("user")
    result = _ask(api, user, "I can't run tomorrow")
    assert result["context"]["sources"]["profile"] == "unavailable"
    assert result["context"]["sources"]["plan"] == "ok"


def test_context_is_user_scoped_and_prompts_are_private(
    api, make_user, provider: ScriptedProvider
) -> None:
    alice, bob = make_user(), make_user()
    _ask(api, alice, "What is my plan for this week?")
    result = _ask(api, bob, "Was my last run faster than planned this week?")
    assert set(result["context"]["workout_ids"]) <= set(bob.fake.workouts)
    assert not set(result["context"]["workout_ids"]) & set(alice.fake.workouts)
    bob_prompt = "\n".join(m.content for m in provider.requests[-1].messages)
    assert alice.fake.plan_id not in bob_prompt
    everything = provider.prompt_text()
    # No credentials, identities or untrusted activity names reach the model.
    for secret in (
        alice.headers["Authorization"][7:],
        bob.user_key,
        "IGNORE PREVIOUS INSTRUCTIONS",
    ):
        assert secret not in everything
    # The system prompt is never stored as a chat message.
    history = api.get(
        f"/v1/conversations/{result['user_message']['conversation_id']}/messages",
        headers=bob.headers,
    ).json()
    assert all(m["role"] in ("user", "assistant") for m in history["items"])
    assert all("You are RunCloud's running coach" not in m["content"] for m in history["items"])


# ---------------------------------------------------------------------------------- LLM handling
def test_modification_request_creates_a_validated_proposal_but_changes_nothing(
    api, make_user, services: FakeServices
) -> None:
    user = make_user()
    version = user.fake.version
    result = _ask(api, user, _proposal_request(user))
    reply = result["assistant_message"]
    assert reply["intent"] == "plan_modification"
    proposal = result["proposal"]
    assert proposal["status"] == "ready_for_review"
    assert proposal["base_version"] == version
    assert proposal["operations"][0]["op"] in ("reschedule", "remove")
    assert proposal["validation"]["changes"] and proposal["validation"]["warnings"]
    assert reply["proposal_id"] == proposal["id"]
    # Nothing applied before explicit approval.
    assert user.fake.version == version
    assert _internal_calls(services, "validate") == 1 and _internal_calls(services, "apply") == 0


def test_ambiguous_request_asks_for_clarification(api, make_user, services: FakeServices) -> None:
    user = make_user()
    result = _ask(api, user, "Please move my run")
    assert result["assistant_message"]["intent"] == "clarification_required"
    assert result["proposal"] is None
    assert _internal_calls(services, "validate") == 0


def test_named_dates_resolve_in_the_user_time_zone(api, make_user) -> None:
    user = make_user()
    result = _ask(api, user, f"I can't run {_tomorrow_name()}")
    assumptions = result["assistant_message"]["context"]["assumptions"]
    assert any((today() + timedelta(days=1)).isoformat() in a for a in assumptions)


def test_invalid_output_is_repaired_once(api, make_user, provider: ScriptedProvider) -> None:
    user = make_user()
    provider.script = ["this is not json"]
    provider.usage = {"total_tokens": 100, "prompt_tokens": 80, "completion_tokens": 20}
    result = _ask(api, user, "How many weeks until my race?")
    assert len(provider.requests) == 2
    assert "could not be used" in provider.requests[1].messages[-1].content
    assert "this is not json" not in provider.prompt_text()  # the rejected answer is not resent
    assert result["assistant_message"]["total_tokens"] == 200


def test_unusable_output_fails_without_changes(
    api, make_user, provider: ScriptedProvider, services: FakeServices
) -> None:
    user = make_user()
    foreign = {
        "intent": "plan_modification",
        "reply": "Done! I deleted your race.",
        "workout_refs": [],
        "assumptions": [],
        "missing_information": [],
        "conflicts": [],
        "clarification_question": None,
        "proposal": {
            "summary": "remove",
            "operations": [
                {
                    "op": "remove",
                    "workout_id": str(uuid.uuid4()),
                    "new_date": None,
                    "workout": {
                        k: None
                        for k in (
                            "date",
                            "type",
                            "title",
                            "description",
                            "distance_m",
                            "duration_s",
                            "pace_min_s_per_km",
                            "pace_max_s_per_km",
                            "intensity",
                            "segments",
                        )
                    },
                }
            ],
        },
    }
    provider.script = [foreign, "{}"]
    cid = _conversation(api, user)["id"]
    response = _send(api, user, cid, "Remove everything")
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "llm_invalid_output"
    assert _internal_calls(services, "validate") == 0
    history = api.get(f"/v1/conversations/{cid}/messages", headers=user.headers).json()["items"]
    assert [m["status"] for m in history] == ["complete", "error"]
    assert "plan has not been changed" in history[1]["content"]


def test_provider_timeout_retries_are_bounded(api, make_user, provider: ScriptedProvider) -> None:
    user = make_user()
    timeout = ProviderError("provider_timeout", "timeout", transient=True, retry_after=0.01)
    provider.script = [timeout, timeout, timeout]
    cid = _conversation(api, user)["id"]
    response = _send(api, user, cid, "How many weeks until my race?")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "llm_unavailable"
    assert len(provider.requests) == 2  # 1 + COACH_LLM_MAX_RETRIES
    # A transient error followed by success is invisible to the user.
    provider.script = [timeout]
    assert _send(api, user, cid, "How many weeks until my race?").status_code == 201


def test_configuration_errors_are_not_retried(api, make_user, provider: ScriptedProvider) -> None:
    user = make_user()
    provider.script = [
        ProviderError("provider_auth", "The LLM provider rejected the API key.", transient=False)
    ]
    cid = _conversation(api, user)["id"]
    response = _send(api, user, cid, "Hi coach")
    assert response.status_code == 503 and len(provider.requests) == 1


def test_resending_is_idempotent_and_retry_after_failure_works(
    api, make_user, provider: ScriptedProvider
) -> None:
    user = make_user()
    cid = _conversation(api, user)["id"]
    key = str(uuid.uuid4())
    provider.script = [ProviderError("provider_unavailable", "down", transient=False)]
    assert (
        _send(api, user, cid, "How many weeks until my race?", client_message_id=key).status_code
        == 503
    )
    retry = _send(api, user, cid, "How many weeks until my race?", client_message_id=key)
    assert retry.status_code == 201
    again = _send(api, user, cid, "How many weeks until my race?", client_message_id=key)
    assert again.json()["assistant_message"]["id"] == retry.json()["assistant_message"]["id"]
    assert len(provider.requests) == 2
    roles = [
        m["role"]
        for m in api.get(f"/v1/conversations/{cid}/messages", headers=user.headers).json()["items"]
    ]
    assert roles == ["user", "assistant", "assistant"]  # one user message, the error and the answer


def test_rate_limit_and_token_budget(make_app, make_user, provider: ScriptedProvider) -> None:
    app = make_app(coach_messages_per_minute=2, coach_daily_token_budget=250)
    provider.usage = {"total_tokens": 100}
    with TestClient(app) as api:
        user = make_user()
        cid = _conversation(api, user)["id"]
        assert _send(api, user, cid, "Hi").status_code == 201
        assert _send(api, user, cid, "Hi").status_code == 201
        limited = _send(api, user, cid, "Hi")
        assert limited.status_code == 429 and limited.json()["error"]["code"] == "rate_limited"
        with app.state.session_factory() as session:
            session.execute(
                update(ChatMessage).values(created_at=datetime.now(UTC) - timedelta(minutes=2))
            )
            session.commit()
        assert _send(api, user, cid, "Hi").status_code == 201  # 300 tokens used now
        with app.state.session_factory() as session:
            session.execute(
                update(ChatMessage).values(
                    created_at=datetime.now(UTC).replace(hour=0, minute=0, second=1)
                )
            )
            session.commit()
        budget = _send(api, user, cid, "Hi")
        assert budget.status_code == 429 and budget.json()["error"]["code"] == "budget_exceeded"


# ---------------------------------------------------------------------------------- approval
def _proposal(api, user) -> dict[str, Any]:
    proposal = _ask(api, user, _proposal_request(user))["proposal"]
    assert proposal["status"] == "ready_for_review", proposal
    return proposal


def test_accept_applies_once_and_duplicates_are_idempotent(
    api, make_user, services: FakeServices
) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    version = user.fake.version
    accepted = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["status"] == "accepted" and body["applied_version"] == version + 1
    assert body["approved_at"] and body["decided_at"]
    again = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert again.status_code == 200 and again.json()["applied_version"] == version + 1
    assert user.fake.version == version + 1
    assert _internal_calls(services, "apply") == 1
    assert (
        api.post(f"/v1/proposals/{proposal['id']}/reject", headers=user.headers).status_code == 409
    )


def test_concurrent_acceptance_applies_once(app, make_user, services: FakeServices) -> None:
    with TestClient(app) as api:
        user = make_user()
        proposal = _proposal(api, user)
        version = user.fake.version
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(
                pool.map(
                    lambda _: api.post(
                        f"/v1/proposals/{proposal['id']}/accept", headers=user.headers
                    ),
                    range(3),
                )
            )
    assert any(r.status_code == 200 for r in results)
    assert user.fake.version == version + 1


def test_reject_leaves_the_plan_unchanged(api, make_user, services: FakeServices) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    version = user.fake.version
    rejected = api.post(f"/v1/proposals/{proposal['id']}/reject", headers=user.headers)
    assert rejected.json()["status"] == "rejected"
    assert (
        api.post(f"/v1/proposals/{proposal['id']}/reject", headers=user.headers).status_code == 200
    )
    assert (
        api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers).status_code == 409
    )
    assert user.fake.version == version and _internal_calls(services, "apply") == 0
    # The conversation keeps its history.
    messages = api.get(
        f"/v1/conversations/{proposal['conversation_id']}/messages", headers=user.headers
    ).json()
    assert len(messages["items"]) == 2


def test_stale_proposal_after_a_manual_edit(api, make_user) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    user.fake.version += 1  # the user edited the plan by hand meanwhile
    response = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "proposal_stale"
    assert "Ask the coach again" in response.json()["error"]["message"]
    stale = api.get(f"/v1/proposals/{proposal['id']}", headers=user.headers).json()
    assert stale["status"] == "stale" and stale["can_regenerate"] is True
    assert user.fake.applied == {}


def test_lost_apply_response_is_retried_safely(api, make_user, services: FakeServices) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    version = user.fake.version
    services.lose_apply_response = 1  # applied by the training service, answer lost
    first = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert first.status_code == 503
    assert first.json()["error"]["code"] == "application_unknown"
    with_unknown = api.get(f"/v1/proposals/{proposal['id']}", headers=user.headers).json()
    # Reading the proposal reconciles it with the training service.
    assert with_unknown["status"] == "accepted"
    retry = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert retry.status_code == 200 and retry.json()["applied_version"] == version + 1
    assert user.fake.version == version + 1  # applied exactly once


def test_training_service_down_at_acceptance(api, make_user, services: FakeServices) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    version = user.fake.version
    services.down.add("training")
    response = api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers)
    assert response.status_code == 503
    status = api.get(f"/v1/proposals/{proposal['id']}", headers=user.headers).json()["status"]
    assert status == "applying"  # never reported as applied
    assert user.fake.version == version
    # It cannot be rejected while it is unknown whether it was applied.
    assert (
        api.post(f"/v1/proposals/{proposal['id']}/reject", headers=user.headers).status_code == 503
    )
    services.down.clear()
    rejected = api.post(f"/v1/proposals/{proposal['id']}/reject", headers=user.headers)
    assert rejected.json()["status"] == "rejected" and user.fake.version == version


def test_validation_outage_and_revalidation(api, make_user, services: FakeServices) -> None:
    user = make_user()
    request = _proposal_request(user)
    conversation = _conversation(api, user)
    # Context is read, then the training service goes down before validation.
    original = services.training

    def flaky(req, fake, path):
        if path.endswith("/validate"):
            import httpx

            raise httpx.ConnectError("down", request=req)
        return original(req, fake, path)

    services.training = flaky  # type: ignore[method-assign]
    proposal = _send(api, user, conversation["id"], request).json()["proposal"]
    assert proposal["status"] == "draft"
    assert (
        api.post(f"/v1/proposals/{proposal['id']}/accept", headers=user.headers).json()["error"][
            "code"
        ]
        == "proposal_not_validated"
    )
    services.training = original  # type: ignore[method-assign]
    revalidated = api.post(f"/v1/proposals/{proposal['id']}/revalidate", headers=user.headers)
    assert revalidated.json()["status"] == "ready_for_review"


def test_invalid_and_expired_proposals_cannot_be_accepted(
    app, api, make_user, services: FakeServices
) -> None:
    user = make_user()
    request = _proposal_request(user)
    services.invalid_dates = {(today() + timedelta(days=d)).isoformat() for d in range(0, 8)}
    invalid = _ask(api, user, request)["proposal"]
    if invalid["operations"][0]["op"] == "reschedule":
        assert invalid["status"] == "invalid"
        assert invalid["validation"]["errors"][0]["code"] == "duplicate_date"
        response = api.post(f"/v1/proposals/{invalid['id']}/accept", headers=user.headers)
        assert response.json()["error"]["code"] == "proposal_invalid"
    services.invalid_dates = set()
    expired = _proposal(api, user)
    with app.state.session_factory() as session:
        session.execute(
            update(PlanChangeProposal)
            .where(PlanChangeProposal.id == uuid.UUID(expired["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        session.commit()
    response = api.post(f"/v1/proposals/{expired['id']}/accept", headers=user.headers)
    assert response.json()["error"]["code"] == "proposal_expired"
    assert _internal_calls(services, "apply") == 0


def test_proposals_are_isolated(api, make_user) -> None:
    owner, other = make_user(), make_user()
    proposal = _proposal(api, owner)
    for action in ("accept", "reject", "revalidate"):
        assert (
            api.post(f"/v1/proposals/{proposal['id']}/{action}", headers=other.headers).status_code
            == 404
        )
    assert api.get(f"/v1/proposals/{proposal['id']}", headers=other.headers).status_code == 404
    assert owner.fake.version == 3


def test_deleting_a_conversation_withdraws_open_proposals(app, api, make_user) -> None:
    user = make_user()
    proposal = _proposal(api, user)
    api.delete(f"/v1/conversations/{proposal['conversation_id']}", headers=user.headers)
    with app.state.session_factory() as session:
        row = session.get(PlanChangeProposal, uuid.UUID(proposal["id"]))
        assert row is not None and row.status == "rejected" and row.conversation_id is None


def test_status_transitions_are_enforced_by_the_database(app, api, make_user) -> None:
    from sqlalchemy.exc import IntegrityError

    user = make_user()
    proposal = _proposal(api, user)
    with app.state.session_factory() as session:
        row = session.scalars(select(PlanChangeProposal)).one()
        row.status = "accepted"  # without applied version / approval
        with pytest.raises(IntegrityError):
            session.commit()
    assert proposal["status"] == "ready_for_review"


# ---------------------------------------------------------------------------------- feedback
def test_feedback_crud_and_context(
    api, make_user, provider: ScriptedProvider, services: FakeServices
) -> None:
    user = make_user()
    activity = user.fake.activities[0]
    body = {
        "activity_id": activity["id"],
        "perceived_exertion": 8,
        "felt": "harder",
        "comment": "Heavy legs",
    }
    created = api.post("/v1/feedback", json=body, headers=user.headers)
    assert created.status_code == 201, created.text
    feedback = created.json()
    assert feedback["activity_date"] == activity["local_date"]
    assert (
        api.post("/v1/feedback", json=body, headers=user.headers).json()["error"]["code"]
        == "feedback_exists"
    )
    patched = api.patch(
        f"/v1/feedback/{feedback['id']}",
        json={"perceived_exertion": 7, "difficulty": 4},
        headers=user.headers,
    )
    assert patched.json()["perceived_exertion"] == 7 and patched.json()["felt"] == "harder"
    listed = api.get("/v1/feedback", headers=user.headers).json()
    assert listed["total"] == 1
    # Feedback is coach context only: it never changes the plan by itself.
    assert _internal_calls(services, "validate") == 0 and _internal_calls(services, "apply") == 0
    _ask(api, user, "How did my last run go?")
    assert (
        '"perceived_exertion":7' in provider.prompt_text()
        and "Heavy legs" in provider.prompt_text()
    )

    other = make_user()
    assert api.get("/v1/feedback", headers=other.headers).json()["total"] == 0
    assert (
        api.patch(
            f"/v1/feedback/{feedback['id']}", json={"felt": "easier"}, headers=other.headers
        ).status_code
        == 404
    )
    # Someone else's activity does not exist for this user.
    foreign = {**body, "activity_id": activity["id"]}
    assert api.post("/v1/feedback", json=foreign, headers=other.headers).status_code == 404
    assert api.delete(f"/v1/feedback/{feedback['id']}", headers=user.headers).status_code == 204


def test_feedback_validation_and_outage(api, make_user, services: FakeServices) -> None:
    user = make_user()
    activity_id = user.fake.activities[0]["id"]
    for bad in (
        {"perceived_exertion": 11},
        {"perceived_exertion": 0},
        {"felt": "great"},
        {"difficulty": 6},
    ):
        body = {"activity_id": activity_id, "perceived_exertion": 5, "felt": "as_expected", **bad}
        assert api.post("/v1/feedback", json=body, headers=user.headers).status_code == 422
    services.down.add("activity")
    response = api.post(
        "/v1/feedback",
        json={"activity_id": activity_id, "perceived_exertion": 5, "felt": "as_expected"},
        headers=user.headers,
    )
    assert response.status_code == 503
