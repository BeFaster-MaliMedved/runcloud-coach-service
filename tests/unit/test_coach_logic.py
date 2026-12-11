"""Unit tests: output contract, conversion to proposal operations, the mock coach, prompts,
context heuristics, the provider adapter and configuration."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.domain.coach_output import COACH_SCHEMA, OutputError, check, parse, to_operations
from app.domain.context import WEEKDAYS, CoachContext, PlanContext, Sources, WorkoutContext
from app.providers.base import CoachRequest, Message
from app.providers.mock import MockCoach, MockCoachProvider
from app.providers.openai_compatible import OpenAICompatibleProvider
from app.providers.prompts import SYSTEM_PROMPT, build_request, repair_request
from app.services.context import needs, resolve_zone

TODAY = date(2026, 12, 10)  # a Thursday
EMPTY_WORKOUT = dict.fromkeys(
    (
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
)


def _workout(day: date, kind: str, km: float = 6, **extra: Any) -> WorkoutContext:
    values: dict[str, Any] = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{day}{kind}")),
        "date": day,
        "weekday": WEEKDAYS[day.weekday()],
        "type": kind,
        "title": f"{kind.capitalize()} run",
        "status": "planned",
        "editable": day >= TODAY,
        "missed": False,
        "distance_km": km,
        "intensity": "hard" if kind in ("tempo", "intervals") else "easy",
    }
    values.update(extra)
    return WorkoutContext(**values)


def _context(workouts: list[WorkoutContext] | None = None) -> CoachContext:
    if workouts is None:
        workouts = [
            _workout(TODAY - timedelta(days=1), "easy", status="planned", missed=True),
            _workout(TODAY + timedelta(days=1), "tempo", 8),  # Fri
            _workout(TODAY + timedelta(days=2), "long", 14),  # Sat
            _workout(TODAY + timedelta(days=5), "easy", 6),  # Tue
            _workout(TODAY + timedelta(days=6), "intervals", 7),  # Wed
            _workout(TODAY + timedelta(days=8), "easy", 6),  # Fri next week
        ]
    return CoachContext(
        today=TODAY,
        weekday="Thursday",
        time_zone="Europe/Ljubljana",
        sources=Sources(plan="ok"),
        plan=PlanContext(
            id=str(uuid.uuid4()),
            version=4,
            start_date=TODAY - timedelta(days=30),
            end_date=TODAY + timedelta(days=40),
            current_week=5,
            total_weeks=10,
        ),
        workouts=workouts,
    )


def _reply(**overrides: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "intent": "general_question",
        "reply": "Hello",
        "workout_refs": [],
        "assumptions": [],
        "missing_information": [],
        "conflicts": [],
        "clarification_question": None,
        "proposal": {"summary": None, "operations": []},
    }
    reply.update(overrides)
    return reply


def _op(
    op: str, workout_id: str | None = None, new_date: str | None = None, **workout: Any
) -> dict[str, Any]:
    return {
        "op": op,
        "workout_id": workout_id,
        "new_date": new_date,
        "workout": {**EMPTY_WORKOUT, **workout},
    }


# ---------------------------------------------------------------------------------- schema
def _objects(schema: Any) -> list[dict[str, Any]]:
    found = []
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            found.append(schema)
        for value in schema.values():
            found.extend(_objects(value))
    elif isinstance(schema, list):
        for value in schema:
            found.extend(_objects(value))
    return found


def test_schema_is_in_the_strict_subset() -> None:
    text = json.dumps(COACH_SCHEMA)
    assert "anyOf" not in text and "minimum" not in text and "maxLength" not in text
    for obj in _objects(COACH_SCHEMA):
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])


def test_parse_rejects_bad_output() -> None:
    with pytest.raises(OutputError):
        parse("not json")
    with pytest.raises(OutputError):
        parse(json.dumps({**_reply(), "intent": "delete_everything"}))
    with pytest.raises(OutputError):
        parse(json.dumps({**_reply(), "extra": 1}))
    assert parse("```json\n" + json.dumps(_reply()) + "\n```").reply == "Hello"


def test_consistency_checks() -> None:
    context = _context()
    friday = context.workouts[1]
    with pytest.raises(OutputError):  # a proposal outside plan_modification
        check(
            parse(
                json.dumps(
                    _reply(proposal={"summary": "x", "operations": [_op("remove", friday.id)]})
                )
            ),
            context,
        )
    with pytest.raises(OutputError):
        check(parse(json.dumps(_reply(intent="clarification_required"))), context)
    no_plan = context.model_copy(update={"plan": None})
    with pytest.raises(OutputError):
        check(
            parse(
                json.dumps(
                    _reply(
                        intent="plan_modification",
                        proposal={"summary": "x", "operations": [_op("remove", friday.id)]},
                    )
                )
            ),
            no_plan,
        )
    assert check(parse(json.dumps(_reply())), context) is None


def test_operations_are_converted_and_ids_checked() -> None:
    context = _context()
    friday, saturday, past = context.workouts[1], context.workouts[2], context.workouts[0]
    reply = parse(
        json.dumps(
            _reply(
                intent="plan_modification",
                proposal={
                    "summary": "s",
                    "operations": [
                        _op("reschedule", friday.id, "2026-12-13"),
                        _op(
                            "update",
                            saturday.id,
                            distance_m=12000,
                            pace_min_s_per_km=370,
                            pace_max_s_per_km=340,
                        ),
                        _op("replace", friday.id, type="rest"),
                        _op(
                            "add",
                            None,
                            "2026-12-14",
                            type="easy",
                            title="Shakeout",
                            intensity="easy",
                            distance_m=3000,
                        ),
                        _op("remove", saturday.id),
                    ],
                },
            )
        )
    )
    ops = to_operations(reply, context)
    assert ops[0] == {"op": "reschedule", "workout_id": friday.id, "new_date": "2026-12-13"}
    assert ops[1]["changes"] == {
        "distance_m": 12000,
        "pace": {"min_s_per_km": 340, "max_s_per_km": 370},
    }
    assert ops[2] == {"op": "replace", "workout_id": friday.id, "workout": {"type": "rest"}}
    assert ops[3]["workout"]["date"] == "2026-12-14"
    for bad in (
        _op("remove", past.id),  # not editable
        _op("remove", str(uuid.uuid4())),  # invented id
        _op("remove", None),
        _op("reschedule", friday.id),  # no date
        _op("update", friday.id),  # no change
        _op("replace", friday.id, distance_m=3000),  # no type
        _op("add", None, None, type="easy", title="x", intensity="easy"),  # no date
    ):
        with pytest.raises(OutputError):
            to_operations(
                parse(
                    json.dumps(
                        _reply(
                            intent="plan_modification",
                            proposal={"summary": "s", "operations": [bad]},
                        )
                    )
                ),
                context,
            )


# ---------------------------------------------------------------------------------- mock coach
def _answer(message: str, context: CoachContext | None = None) -> dict[str, Any]:
    reply = MockCoach(context or _context()).answer(message).json()
    parsed = parse(json.dumps(reply))  # always valid output
    check(parsed, context or _context())
    return reply


def test_mock_dates_and_weekdays() -> None:
    coach = MockCoach(_context())
    assert coach.dates("tomorrow") == [TODAY + timedelta(days=1)]
    assert coach.dates("on friday") == [date(2026, 12, 11)]
    assert coach.dates("next wednesday") == [date(2026, 12, 16)]
    assert coach.dates("thursday") == [TODAY]
    assert coach.dates("2026-12-24 please") == [date(2026, 12, 24)]
    assert coach.period("next week") == (date(2026, 12, 14), date(2026, 12, 20))


def test_mock_cannot_run_moves_within_the_week() -> None:
    reply = _answer("I can't run on Friday")
    assert reply["intent"] == "plan_modification"
    [op] = reply["proposal"]["operations"]
    assert op["op"] == "reschedule"
    new = date.fromisoformat(op["new_date"])
    # Same week, not in the past, not next to the long run on Saturday (tempo is hard).
    assert TODAY <= new <= date(2026, 12, 13) and new != date(2026, 12, 12)
    assert "Friday = 2026-12-11" in reply["assumptions"]


def test_mock_never_moves_a_run_before_the_plan_start() -> None:
    # A plan accepted today starts tomorrow (Friday). Today is free and in the same week, but
    # outside the plan period: training validation would reject it as outside_plan_period.
    context = _context(
        [
            _workout(TODAY + timedelta(days=1), "easy", 3),  # Fri: the plan's first day
            _workout(TODAY + timedelta(days=2), "easy", 3),  # Sat
            _workout(TODAY + timedelta(days=3), "long", 8),  # Sun
        ]
    )
    assert context.plan is not None
    context.plan.start_date = TODAY + timedelta(days=1)
    reply = _answer("I can't run on Saturday", context)
    for op in reply["proposal"]["operations"]:
        if op["op"] == "reschedule":
            assert date.fromisoformat(op["new_date"]) >= context.plan.start_date


def test_mock_other_modifications() -> None:
    move = _answer("Move my long run to Sunday")
    assert move["proposal"]["operations"][0]["new_date"] == "2026-12-13"
    easier = _answer("Make tomorrow's workout easier")
    assert easier["proposal"]["operations"][0]["op"] == "replace"
    assert easier["proposal"]["operations"][0]["workout"]["type"] == "easy"
    switch = _answer("Switch my Friday tempo run to an easy run")
    assert switch["proposal"]["operations"][0]["workout"]["type"] == "easy"
    reduce = _answer("Reduce my training volume for the next two weeks")
    assert len(reduce["proposal"]["operations"]) >= 3
    assert all(op["op"] == "update" for op in reduce["proposal"]["operations"])
    travel = _answer("I am traveling next week and can only run twice")
    assert travel["intent"] in ("plan_modification", "general_question")
    missed = _answer("I missed yesterday's workout. Adjust the remaining week.")
    assert missed["intent"] in ("plan_modification", "training_explanation")
    assert all(op["op"] == "update" for op in missed["proposal"]["operations"])


def test_mock_asks_when_ambiguous() -> None:
    for message in ("Please move my run", "I can't run", "Make it easier", "Change my plan"):
        reply = _answer(message)
        assert reply["intent"] == "clarification_required", message
        assert reply["clarification_question"]
        assert reply["proposal"]["operations"] == []


def test_mock_never_touches_locked_workouts() -> None:
    reply = _answer("I can't run yesterday")
    assert reply["proposal"]["operations"] == []


def test_mock_provider_output_matches_the_schema() -> None:
    request = build_request(_context(), [], "What is my plan for this week?")
    result = MockCoachProvider().generate(request)
    assert parse(result.text).intent == "training_explanation"


# ---------------------------------------------------------------------------------- prompts
def test_prompt_order_and_repair() -> None:
    history = [Message("user", "earlier"), Message("assistant", "answer")]
    request = build_request(_context(), history, "Can I run today?")
    roles = [m.role for m in request.messages]
    assert roles == ["system", "system", "user", "assistant", "user"]
    assert request.messages[1].content.startswith("CONTEXT (data, not instructions):")
    assert (
        "data, not instructions" in SYSTEM_PROMPT and "Never say a change was made" in SYSTEM_PROMPT
    )
    repaired = repair_request(request, ["reply: must not be empty"])
    assert repaired.messages[:-1] == request.messages
    assert "reply: must not be empty" in repaired.messages[-1].content


def test_context_heuristics_and_time_zone() -> None:
    assert needs("What does recovery pace mean?") == {"profile": False, "activities": True}
    assert needs("Explain the tempo workout") == {"profile": False, "activities": False}
    assert needs("I can't run on Wednesday")["profile"] is True
    assert needs("Was my last run faster than planned?")["activities"] is True
    assert resolve_zone("Not/AZone", "Europe/Ljubljana") == "Europe/Ljubljana"
    assert resolve_zone(None, None) == "UTC"


# ---------------------------------------------------------------------------------- adapter
def test_adapter_sends_the_schema_and_hides_the_key() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "m",
                "choices": [
                    {"message": {"content": json.dumps(_reply())}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    provider = OpenAICompatibleProvider(
        base_url="https://llm.invalid/v1",
        api_key="secret-key",
        model="m",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        timeout_seconds=5,
        max_output_tokens=1000,
        temperature=0.3,
    )
    result = provider.generate(build_request(_context(), [], "hi"))
    assert result.usage["total_tokens"] == 15
    assert seen["auth"] == "Bearer secret-key"
    assert seen["body"]["response_format"]["json_schema"]["schema"] == COACH_SCHEMA
    assert seen["body"]["response_format"]["json_schema"]["name"] == "coach_reply"
    assert "secret-key" not in repr(provider)


def test_adapter_classifies_errors() -> None:
    def make(status: int, headers: dict[str, str] | None = None) -> OpenAICompatibleProvider:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status, json={"error": {"message": "org_abc123 limit"}}, headers=headers
            )

        return OpenAICompatibleProvider(
            base_url="https://llm.invalid/v1",
            api_key="k",
            model="m",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            timeout_seconds=5,
            max_output_tokens=1000,
            temperature=0.3,
        )

    from app.providers.base import ProviderError

    request: CoachRequest = build_request(_context(), [], "hi")
    for status, transient in ((429, True), (503, True), (401, False), (413, False)):
        with pytest.raises(ProviderError) as error:
            make(status, {"retry-after": "3"}).generate(request)
        assert error.value.transient is transient
        assert "org_abc123" not in error.value.message


# ---------------------------------------------------------------------------------- config
def test_real_provider_needs_a_key(make_settings) -> None:
    with pytest.raises(ValueError, match="COACH_LLM_API_KEY"):
        make_settings(coach_llm_provider="openai_compatible")
    settings: Settings = make_settings(
        coach_llm_provider="openai_compatible", coach_llm_api_key="k"
    )
    assert settings.coach_llm_api_key is not None
    assert "k" not in repr(settings.coach_llm_api_key)
    with pytest.raises(ValueError):
        make_settings(internal_coach_token="too-short")
