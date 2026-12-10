"""OPT-IN test against the REAL configured coach LLM (costs tokens; never in CI).

Run (in runcloud-coach-service, with your own key in the environment, never in a committed file):

    RUNCLOUD_LLM_LIVE_TESTS=1 COACH_LLM_API_KEY=... uv run pytest -m llm_live -s tests/llm_live

Optional: COACH_LLM_BASE_URL (default Groq), COACH_LLM_MODEL (default openai/gpt-oss-120b).
Three messages (a question, a change request, an ambiguous request) go through the real adapter
with the same prompt, schema, output checks and one repair as the service. Output: intents,
operation kinds, token counts and problems only; never the key.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta

import httpx
import pytest

from app.domain.coach_output import OutputError, check, parse
from app.domain.context import WEEKDAYS, CoachContext, PlanContext, Sources, WorkoutContext
from app.providers.openai_compatible import OpenAICompatibleProvider
from app.providers.prompts import build_request, repair_request

pytestmark = pytest.mark.llm_live

if os.environ.get("RUNCLOUD_LLM_LIVE_TESTS") != "1" or not os.environ.get("COACH_LLM_API_KEY"):
    pytest.skip(
        "opt-in: set RUNCLOUD_LLM_LIVE_TESTS=1 and COACH_LLM_API_KEY", allow_module_level=True
    )

TODAY = date.today()


def _workout(offset: int, kind: str, km: float) -> WorkoutContext:
    day = TODAY + timedelta(days=offset)
    return WorkoutContext(
        id=str(uuid.uuid4()),
        date=day,
        weekday=WEEKDAYS[day.weekday()],
        type=kind,
        title=f"{kind.capitalize()} run",
        status="planned",
        editable=offset >= 0,
        missed=False,
        distance_km=km,
        intensity="hard" if kind in ("tempo", "intervals", "long") else "easy",
    )


def _context() -> CoachContext:
    return CoachContext(
        today=TODAY,
        weekday=WEEKDAYS[TODAY.weekday()],
        time_zone="Europe/Ljubljana",
        sources=Sources(plan="ok"),
        plan=PlanContext(
            id=str(uuid.uuid4()),
            version=4,
            start_date=TODAY - timedelta(days=28),
            end_date=TODAY + timedelta(days=42),
            current_week=5,
            total_weeks=10,
        ),
        workouts=[
            _workout(1, "easy", 6),
            _workout(2, "tempo", 8),
            _workout(4, "long", 14),
            _workout(6, "easy", 6),
            _workout(8, "intervals", 7),
        ],
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("What is my plan for this week?", {"general_question", "training_explanation"}),
        ("I can't run the day after tomorrow.", {"plan_modification", "clarification_required"}),
        ("Change it.", {"clarification_required"}),
    ],
)
def test_real_coach_answers_in_the_schema(message: str, expected: set[str]) -> None:
    context = _context()
    request = build_request(context, [], message)
    with httpx.Client() as http:
        provider = OpenAICompatibleProvider(
            base_url=os.environ.get("COACH_LLM_BASE_URL", "https://api.groq.com/openai/v1"),
            api_key=os.environ["COACH_LLM_API_KEY"],
            model=os.environ.get("COACH_LLM_MODEL", "openai/gpt-oss-120b"),
            http=http,
            timeout_seconds=60,
            max_output_tokens=4000,
            temperature=0.3,
            reasoning_effort="low",
            strict=True,
        )
        result = provider.generate(request)
        tokens = result.usage.get("total_tokens")
        try:
            reply = parse(result.text)
            operations = check(reply, context)
            repaired = False
        except OutputError as first:
            print(f"  first output unusable: {first.problems[:3]}")
            result = provider.generate(repair_request(request, first.problems))
            reply = parse(result.text)
            operations = check(reply, context)
            repaired = True
    kinds = [op["op"] for op in operations or []]
    print(
        f"\n  {message!r}: intent={reply.intent} operations={kinds} repaired={repaired} "
        f"tokens={tokens} model={result.model}"
    )
    assert reply.intent in expected
    assert reply.reply.strip()
