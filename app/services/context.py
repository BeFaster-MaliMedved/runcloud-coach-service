"""Builds the coach's context for one message from the other services' APIs.

- Bounded windows: the plan around today (`coach_recent_days` back, `coach_upcoming_days`
  ahead), at most `coach_max_activities` recent activities, the last few feedback entries and
  the last plan changes. Never the whole history.
- Only what the message needs: a cheap keyword check decides whether the runner's profile and
  activities are fetched; the (small) plan window is always used.
- Every source fails independently: an unavailable service is reported to the model and to the
  user ("unavailable") instead of failing the chat.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import WorkoutFeedback
from app.domain.context import (
    WEEKDAYS,
    ActivityContext,
    CoachContext,
    FeedbackContext,
    PlanContext,
    ProfileContext,
    RaceContext,
    Sources,
    WorkoutContext,
    fmt_duration,
    fmt_pace,
)
from app.services.clients import DependencyError, ServiceClients

logger = logging.getLogger(__name__)
T = TypeVar("T")

PROFILE_WORDS = re.compile(
    r"\b(can'?t|cannot|move|reschedul\w*|easier|harder|reduce|increase|skip|switch|swap|"
    r"missed|travel\w*|busy|available|unavailable|frequency|change|"
    r"replace|remove|add|cancel|rest|off)\b",
    re.IGNORECASE,
)
ACTIVITY_WORDS = re.compile(
    r"\b(run|ran|runs|pace|faster|slower|last|recent|activity|activities|heart|hr|tired|"
    r"fatigue|missed|yesterday|felt|feel|week|progress|distance|km|garmin|completed|did)\b",
    re.IGNORECASE,
)


def resolve_zone(*candidates: str | None) -> str:
    for name in candidates:
        if not name:
            continue
        try:
            ZoneInfo(name)
            return name
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return "UTC"


def needs(message: str) -> dict[str, bool]:
    return {
        "profile": bool(PROFILE_WORDS.search(message)),
        "activities": bool(ACTIVITY_WORDS.search(message)),
    }


def _fetch[T](source: str, call: Callable[[], T]) -> tuple[T | None, str]:
    try:
        return call(), "ok"
    except DependencyError as exc:
        logger.warning("context source %s failed: %s", source, exc.message)
        return None, "unavailable"


def _workout(item: dict[str, Any]) -> WorkoutContext:
    day = date.fromisoformat(item["date"])
    pace = item.get("pace") or None
    activity = item.get("activity")
    completed_with = None
    if activity:
        completed_with = (
            f"{(activity.get('distance_m') or 0) / 1000:.1f} km"
            + (
                f" in {fmt_duration(activity.get('duration_s'))}"
                if activity.get("duration_s")
                else ""
            )
            + (
                f" ({fmt_pace(activity.get('average_pace_s_per_km'))})"
                if activity.get("average_pace_s_per_km")
                else ""
            )
        )
    segments = []
    for segment in item.get("segments") or []:
        size = (
            f"{segment['distance_m'] / 1000:g} km"
            if segment.get("distance_m")
            else f"{(segment.get('duration_s') or 0) / 60:g} min"
        )
        reps = f"{segment['repetitions']} x " if (segment.get("repetitions") or 1) > 1 else ""
        seg_pace = segment.get("pace")
        at = (
            f" at {fmt_pace(seg_pace['min_s_per_km'])}-{fmt_pace(seg_pace['max_s_per_km'])}"
            if seg_pace
            else ""
        )
        segments.append(f"{segment['type']}: {reps}{size}{at}")
    return WorkoutContext(
        id=str(item["id"]),
        date=day,
        weekday=WEEKDAYS[day.weekday()],
        type=item["type"],
        title=item.get("title") or item["type"],
        status=item.get("status", "planned"),
        editable=bool(item.get("editable")),
        missed=bool(item.get("missed")),
        distance_km=round(item["distance_m"] / 1000, 2) if item.get("distance_m") else None,
        duration_min=round(item["duration_s"] / 60, 1) if item.get("duration_s") else None,
        pace=f"{fmt_pace(pace['min_s_per_km'])}-{fmt_pace(pace['max_s_per_km'])}" if pace else None,
        intensity=item.get("intensity", ""),
        description=(item.get("description") or "")[:300],
        segments=segments,
        completed_with=completed_with,
    )


def build(
    session: Session,
    settings: Settings,
    clients: ServiceClients,
    *,
    user_key: str,
    token: str,
    message: str,
    client_time_zone: str | None = None,
    force_all: bool = False,
) -> CoachContext:
    wanted = {"profile": True, "activities": True} if force_all else needs(message)
    sources = Sources(feedback="ok")

    plan_data, plan_state = _fetch("plan", lambda: clients.active_plan(token))
    zone = resolve_zone(client_time_zone, plan_data.get("time_zone") if plan_data else None)
    today = datetime.now(ZoneInfo(zone)).date()
    context = CoachContext(
        today=today, weekday=WEEKDAYS[today.weekday()], time_zone=zone, sources=sources
    )

    if plan_state == "unavailable":
        sources.plan = "unavailable"
    elif plan_data is None:
        sources.plan = "none"
    else:
        _add_plan(context, settings, clients, token, plan_data)

    if wanted["profile"]:
        prefs, state = _fetch("profile", lambda: clients.preferences(token))
        periods, state2 = _fetch("unavailability", lambda: clients.unavailability(token))
        sources.profile = "ok" if state == state2 == "ok" else "unavailable"
        if prefs is not None or periods is not None:
            prefs = prefs or {}
            context.profile = ProfileContext(
                experience=prefs.get("experience_level"),
                training_days=[WEEKDAYS[d - 1] for d in prefs.get("training_days") or []],
                long_run_day=WEEKDAYS[prefs["long_run_day"] - 1]
                if prefs.get("long_run_day")
                else None,
                runs_per_week=prefs.get("weekly_run_count"),
                unavailable=[
                    f"{p['start_date']}..{p['end_date']}"
                    for p in (periods or [])
                    if date.fromisoformat(p["end_date"]) >= today
                ][:10],
            )

    if wanted["activities"] and settings.coach_max_activities > 0:
        items, state = _fetch(
            "activities",
            lambda: clients.activities(
                token,
                today - timedelta(days=settings.coach_recent_days),
                today,
                settings.coach_max_activities,
            ),
        )
        sources.activities = state if state != "ok" else ("ok" if items else "none")
        for item in (items or [])[: settings.coach_max_activities]:
            day = date.fromisoformat(item["local_date"])
            context.activities.append(
                ActivityContext(
                    id=str(item["id"]),
                    date=day,
                    weekday=WEEKDAYS[day.weekday()],
                    distance_km=round((item.get("distance_m") or 0) / 1000, 2),
                    duration=fmt_duration(
                        item.get("moving_duration_s") or item.get("elapsed_duration_s")
                    ),
                    pace=fmt_pace(item.get("average_pace_s_per_km")),
                    average_heart_rate=item.get("average_heart_rate"),
                    max_heart_rate=item.get("max_heart_rate"),
                    source=item.get("source") or "unknown",
                )
            )
        context.activities.sort(key=lambda a: a.date, reverse=True)

    rows = session.scalars(
        select(WorkoutFeedback)
        .where(WorkoutFeedback.user_key == user_key)
        .order_by(
            WorkoutFeedback.activity_date.desc().nulls_last(), WorkoutFeedback.created_at.desc()
        )
        .limit(5)
    ).all()
    sources.feedback = "ok" if rows else "none"
    context.feedback = [
        FeedbackContext(
            activity_id=str(r.activity_id),
            workout_id=str(r.workout_id) if r.workout_id else None,
            date=r.activity_date,
            perceived_exertion=r.perceived_exertion,
            felt=r.felt,
            difficulty=r.difficulty,
            comment=(r.comment or "")[:300] or None,
        )
        for r in rows
    ]
    return context


def _add_plan(
    context: CoachContext,
    settings: Settings,
    clients: ServiceClients,
    token: str,
    plan: dict[str, Any],
) -> None:
    today = context.today
    race = plan["race"]
    race_date = date.fromisoformat(race["race_date"])
    distance_km = race["distance_m"] / 1000
    target = race["target_time_s"]
    days = (race_date - today).days
    context.race = RaceContext(
        name=race.get("name"),
        distance_km=round(distance_km, 3),
        date=race_date,
        target_time=fmt_duration(target) or "",
        target_pace=fmt_pace(target / distance_km) or "",
        days_to_race=days,
        weeks_to_race=round(days / 7, 1),
    )
    weeks = plan.get("weeks") or []
    current = next(
        (
            w["number"]
            for w in weeks
            if date.fromisoformat(w["start_date"]) <= today <= date.fromisoformat(w["end_date"])
        ),
        None,
    )
    context.plan = PlanContext(
        id=str(plan["id"]),
        version=plan["version"],
        start_date=date.fromisoformat(plan["start_date"]),
        end_date=date.fromisoformat(plan["end_date"]),
        current_week=current,
        total_weeks=len(weeks),
        summary=(plan.get("summary") or "")[:300],
    )
    calendar, _state = _fetch(
        "calendar",
        lambda: clients.calendar(
            token,
            plan["id"],
            today - timedelta(days=settings.coach_recent_days),
            today + timedelta(days=settings.coach_upcoming_days),
        ),
    )
    if calendar is None:
        context.sources.plan = "unavailable"
        return
    context.sources.plan = "ok"
    # The calendar's version is authoritative for proposals (it is read with the workouts).
    context.plan.version = calendar.get("version", context.plan.version)
    context.workouts = [_workout(item) for item in calendar.get("workouts") or []]
    versions, _ = _fetch("versions", lambda: clients.versions(token, plan["id"]))
    context.plan.recent_changes = [
        f"v{v['version']}: {v['description']}" for v in (versions or [])[:5]
    ]
