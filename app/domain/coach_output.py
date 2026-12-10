"""The coach model's output contract: classification, reply and an optional structured proposal.

The model must return exactly this JSON (schema-constrained where the provider supports it).
It is parsed and checked here; operations are converted into the Training Plan Service's
strict, versioned proposal schema (version 1). Nothing the model says is trusted: workout ids
must be editable workouts from the context the coach itself retrieved, and the Training Plan
Service validates the resulting plan again before anything is shown as valid.

The JSON Schema uses the subset strict structured-output modes accept: every property required,
optional values nullable, `additionalProperties: false`, no numeric/length keywords, and no
`anyOf` or nullable objects: `proposal` and `workout` are always present (an empty operations list
means "no proposal", a workout with only nulls means "no workout fields").
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.context import CoachContext

Intent = Literal[
    "general_question",
    "training_explanation",
    "workout_feedback",
    "plan_modification",
    "clarification_required",
    "unsupported",
]
INTENTS: tuple[str, ...] = Intent.__args__  # type: ignore[attr-defined]
OPS = ("reschedule", "update", "replace", "add", "remove")
WORKOUT_TYPES = ("easy", "long", "tempo", "intervals", "recovery", "rest")
INTENSITIES = ("rest", "easy", "moderate", "hard")
SEGMENT_TYPES = ("warmup", "steady", "interval", "recovery", "cooldown")
PROPOSAL_SCHEMA_VERSION = 1


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SegmentOut(_Strict):
    type: Literal["warmup", "steady", "interval", "recovery", "cooldown"]
    distance_m: float | None
    duration_s: int | None
    repetitions: int | None
    pace_min_s_per_km: int | None
    pace_max_s_per_km: int | None


class WorkoutOut(_Strict):
    date: date | None
    type: Literal["easy", "long", "tempo", "intervals", "recovery", "rest"] | None
    title: str | None
    description: str | None
    distance_m: float | None
    duration_s: int | None
    pace_min_s_per_km: int | None
    pace_max_s_per_km: int | None
    intensity: Literal["rest", "easy", "moderate", "hard"] | None
    segments: list[SegmentOut] | None


class OperationOut(_Strict):
    op: Literal["reschedule", "update", "replace", "add", "remove"]
    workout_id: str | None
    new_date: date | None
    workout: WorkoutOut


class ProposalOut(_Strict):
    summary: str | None
    operations: list[OperationOut]


class CoachReply(_Strict):
    intent: Intent
    reply: str
    workout_refs: list[str]
    assumptions: list[str]
    missing_information: list[str]
    conflicts: list[str]
    clarification_question: str | None
    proposal: ProposalOut

    @property
    def has_proposal(self) -> bool:
        return bool(self.proposal.operations)


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    kind = schema["type"]
    return {**schema, "type": [kind, "null"] if isinstance(kind, str) else [*kind, "null"]}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_STR = {"type": "string"}
_NUM = {"type": "number"}
_INT = {"type": "integer"}
_STR_LIST = {"type": "array", "items": _STR}
_SEGMENT = _object(
    {
        "type": {"type": "string", "enum": list(SEGMENT_TYPES)},
        "distance_m": _nullable(_NUM),
        "duration_s": _nullable(_INT),
        "repetitions": _nullable(_INT),
        "pace_min_s_per_km": _nullable(_INT),
        "pace_max_s_per_km": _nullable(_INT),
    }
)
_WORKOUT = _object(
    {
        "date": _nullable({"type": "string", "description": "YYYY-MM-DD"}),
        "type": {"type": ["string", "null"], "enum": [*WORKOUT_TYPES, None]},
        "title": _nullable(_STR),
        "description": _nullable(_STR),
        "distance_m": _nullable(_NUM),
        "duration_s": _nullable(_INT),
        "pace_min_s_per_km": _nullable(_INT),
        "pace_max_s_per_km": _nullable(_INT),
        "intensity": {"type": ["string", "null"], "enum": [*INTENSITIES, None]},
        "segments": {"type": ["array", "null"], "items": _SEGMENT},
    }
)
_OPERATION = _object(
    {
        "op": {"type": "string", "enum": list(OPS)},
        "workout_id": _nullable(_STR),
        "new_date": _nullable({"type": "string", "description": "YYYY-MM-DD"}),
        "workout": _WORKOUT,
    }
)
COACH_SCHEMA: dict[str, Any] = _object(
    {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "reply": _STR,
        "workout_refs": _STR_LIST,
        "assumptions": _STR_LIST,
        "missing_information": _STR_LIST,
        "conflicts": _STR_LIST,
        "clarification_question": _nullable(_STR),
        "proposal": _object(
            {"summary": _nullable(_STR), "operations": {"type": "array", "items": _OPERATION}}
        ),
    }
)


class OutputError(ValueError):
    """The model output cannot be used. `problems` are short, user-safe descriptions."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _json_text(text: str) -> str:
    stripped = text.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, re.DOTALL)
    return fenced.group(1) if fenced else stripped


def parse(text: str) -> CoachReply:
    try:
        data = json.loads(_json_text(text))
    except json.JSONDecodeError:
        raise OutputError(["The answer was not valid JSON."]) from None
    try:
        return CoachReply.model_validate(data)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(p) for p in error['loc']) or 'answer'}: {error['msg']}"
            for error in exc.errors()[:10]
        ]
        raise OutputError(problems) from None


def _pace(minimum: int | None, maximum: int | None) -> dict[str, int] | None:
    if minimum is None and maximum is None:
        return None
    low = minimum if minimum is not None else maximum
    high = maximum if maximum is not None else minimum
    assert low is not None and high is not None
    return {"min_s_per_km": min(low, high), "max_s_per_km": max(low, high)}


def _fields(workout: WorkoutOut, *, full: bool) -> dict[str, Any]:
    values: dict[str, Any] = {
        "type": workout.type,
        "title": workout.title.strip()[:120] if workout.title else None,
        "description": workout.description.strip()[:1000] if workout.description else None,
        "distance_m": workout.distance_m,
        "duration_s": workout.duration_s,
        "pace": _pace(workout.pace_min_s_per_km, workout.pace_max_s_per_km),
        "intensity": workout.intensity,
    }
    if workout.segments:
        values["segments"] = [
            {
                "order": index,
                "type": s.type,
                "distance_m": s.distance_m,
                "duration_s": s.duration_s,
                "repetitions": s.repetitions or 1,
                "pace": _pace(s.pace_min_s_per_km, s.pace_max_s_per_km),
            }
            for index, s in enumerate(workout.segments, start=1)
        ]
    if full:
        values["date"] = workout.date.isoformat() if workout.date else None
    return {k: v for k, v in values.items() if v is not None}


def to_operations(reply: CoachReply, context: CoachContext) -> list[dict[str, Any]]:
    """Convert the model's operations into the Training Plan proposal schema (v1).

    Raises OutputError when an operation is incomplete or references a workout that is not an
    editable workout of the retrieved context (the model must never invent or reach other ids).
    """
    problems: list[str] = []
    operations: list[dict[str, Any]] = []
    editable = context.editable_ids
    for index, op in enumerate(reply.proposal.operations, start=1):
        where = f"operation {index} ({op.op})"
        if op.op != "add":
            if not op.workout_id:
                problems.append(f"{where}: workout_id is required")
                continue
            if op.workout_id not in editable:
                problems.append(
                    f"{where}: workout_id {op.workout_id} is not an editable workout from the "
                    "context (only planned workouts from today on can be changed)"
                )
                continue
        if op.op == "reschedule":
            if op.new_date is None:
                problems.append(f"{where}: new_date is required")
                continue
            operations.append(
                {
                    "op": "reschedule",
                    "workout_id": op.workout_id,
                    "new_date": op.new_date.isoformat(),
                }
            )
        elif op.op == "remove":
            operations.append({"op": "remove", "workout_id": op.workout_id})
        elif op.op in ("update", "replace"):
            changes = _fields(op.workout, full=False)
            if op.op == "update" and op.new_date is not None:
                changes["date"] = op.new_date.isoformat()
            if op.op == "update" and not changes:
                problems.append(f"{where}: no changed fields")
                continue
            if op.op == "replace" and "type" not in changes:
                problems.append(f"{where}: the replacement needs a workout type")
                continue
            key = "changes" if op.op == "update" else "workout"
            operations.append({"op": op.op, "workout_id": op.workout_id, key: changes})
        elif op.op == "add":
            workout = _fields(op.workout, full=True)
            if op.new_date and "date" not in workout:
                workout["date"] = op.new_date.isoformat()
            missing = [k for k in ("date", "type", "title", "intensity") if k not in workout]
            if missing:
                problems.append(f"{where}: missing {', '.join(missing)}")
                continue
            operations.append({"op": "add", "workout": workout})
    if not operations and not problems:
        problems.append("the proposal has no operations")
    if len(operations) > 40:
        problems.append("too many operations (at most 40)")
    if problems:
        raise OutputError(problems)
    return operations


def check(reply: CoachReply, context: CoachContext) -> list[dict[str, Any]] | None:
    """Consistency checks; returns the converted operations when there is a proposal."""
    problems: list[str] = []
    if not reply.reply.strip():
        problems.append("reply: must not be empty")
    if reply.has_proposal and reply.intent != "plan_modification":
        problems.append("proposal: only a plan_modification may carry a proposal")
    if reply.intent == "clarification_required" and not reply.clarification_question:
        problems.append("clarification_question: required for clarification_required")
    if reply.has_proposal and context.plan is None:
        problems.append("proposal: there is no active plan to change")
    if problems:
        raise OutputError(problems)
    if not reply.has_proposal:
        return None
    return to_operations(reply, context)


MAX_REPLY_CHARS = 6000
ALLOWED_REF = re.compile(r"^[0-9a-f-]{36}$")


def clean_refs(reply: CoachReply, context: CoachContext) -> list[str]:
    known = {w.id for w in context.workouts}
    return [r for r in dict.fromkeys(reply.workout_refs) if ALLOWED_REF.match(r) and r in known][
        :20
    ]


class ProposalBody(BaseModel):
    """The body sent to the Training Plan Service (schema version 1)."""

    schema_version: int = Field(default=PROPOSAL_SCHEMA_VERSION)
    proposal_id: str
    plan_id: str
    base_version: int
    operations: list[dict[str, Any]]
    origin: dict[str, Any]
