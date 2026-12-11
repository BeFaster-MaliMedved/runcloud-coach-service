"""Deterministic mock coach (COACH_LLM_PROVIDER=mock): free, offline, the default.

It answers from the same structured context a real model gets, with simple English keyword
rules, and returns JSON in exactly the real output schema. It understands the typical requests
(questions about this week / tomorrow / the race / the last run, "I can't run on Wednesday",
"move my long run to Sunday", "make tomorrow easier", "switch Friday's tempo to an easy run",
"reduce my volume for the next two weeks", "I'm travelling next week and can only run twice",
"I missed yesterday's workout") and asks for clarification when it cannot identify the workout
or the date. It is a test double, not a coach.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app.domain.context import WEEKDAYS, CoachContext, WorkoutContext
from app.providers.base import CoachRequest, ProviderResult

HARD = {"tempo", "intervals", "long", "race"}
TYPE_WORDS = {
    "long": "long",
    "tempo": "tempo",
    "interval": "intervals",
    "intervals": "intervals",
    "easy": "easy",
    "recovery": "recovery",
}
PURPOSE = {
    "easy": "builds aerobic base and recovery capacity at a conversational effort",
    "recovery": "keeps you moving while recovering; it should feel very easy",
    "long": "builds endurance and teaches your body to run for longer at a steady effort",
    "tempo": "raises your lactate threshold: comfortably hard, sustainable effort",
    "intervals": "develops speed and VO2max with hard repetitions and recoveries",
    "race": "is your goal race",
    "rest": "lets your body absorb the training",
}
GLOSSARY = {
    "recovery pace": "Recovery pace is a very easy pace, clearly slower than your easy runs. "
    "You should be able to talk in full sentences; it helps you recover between harder days.",
    "easy pace": "Easy pace is a conversational effort, typically 60-90 seconds per km slower "
    "than your 10K race pace.",
    "tempo": "A tempo run is a sustained, comfortably hard effort around your threshold: you "
    "can speak a few words but not hold a conversation.",
    "interval": "Intervals are repeated hard efforts with easy recoveries in between.",
    "taper": "A taper reduces training volume in the last one to three weeks before a race "
    "so you start fresh.",
    "long run": "The long run is the week's longest run at an easy, steady effort.",
}
NUMBERS = {"once": 1, "one": 1, "twice": 2, "two": 2, "three": 3, "four": 4, "five": 5}


def _pace_seconds(text: str | None) -> int | None:
    if not text:
        return None
    match = re.search(r"(\d+):(\d{2})", text)
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


@dataclass
class Answer:
    intent: str
    reply: str
    refs: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    question: str | None = None
    summary: str | None = None
    operations: list[dict[str, Any]] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "reply": self.reply,
            "workout_refs": self.refs,
            "assumptions": self.assumptions,
            "missing_information": self.missing,
            "conflicts": self.conflicts,
            "clarification_question": self.question,
            "proposal": {"summary": self.summary, "operations": self.operations},
        }


def _op(
    op: str,
    workout_id: str | None = None,
    new_date: date | None = None,
    **workout: Any,
) -> dict[str, Any]:
    fields = {
        "date": None,
        "type": None,
        "title": None,
        "description": None,
        "distance_m": None,
        "duration_s": None,
        "pace_min_s_per_km": None,
        "pace_max_s_per_km": None,
        "intensity": None,
        "segments": None,
    }
    fields.update(workout)
    return {
        "op": op,
        "workout_id": workout_id,
        "new_date": new_date.isoformat() if new_date else None,
        "workout": fields,
    }


def _describe(w: WorkoutContext) -> str:
    size = f"{w.distance_km:g} km" if w.distance_km else f"{w.duration_min:g} min"
    pace = f" at {w.pace}" if w.pace else ""
    state = " (completed)" if w.status == "completed" else (" (missed)" if w.missed else "")
    return f"{w.weekday} {w.date}: {w.title} - {size}{pace}{state}"


class MockCoach:
    def __init__(self, context: CoachContext) -> None:
        self.c = context
        self.today = context.today

    # ----------------------------------------------------------------------------- helpers
    def runs(self) -> list[WorkoutContext]:
        return [w for w in self.c.workouts if w.type != "rest"]

    def on(self, day: date) -> list[WorkoutContext]:
        return [w for w in self.runs() if w.date == day]

    def editable_on(self, day: date) -> list[WorkoutContext]:
        return [w for w in self.on(day) if w.editable and w.type != "race"]

    def weekday_date(self, name: int, *, next_week: bool) -> date:
        if next_week:
            return _week_start(self.today) + timedelta(days=7 + name)
        delta = (name - self.today.weekday()) % 7
        return self.today + timedelta(days=delta)

    def dates(self, text: str) -> list[date]:
        found: list[date] = []
        if re.search(r"\btoday\b", text):
            found.append(self.today)
        if re.search(r"\btomorrow\b", text):
            found.append(self.today + timedelta(days=1))
        if re.search(r"\byesterday\b", text):
            found.append(self.today - timedelta(days=1))
        for iso in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text):
            try:
                found.append(date.fromisoformat(iso))
            except ValueError:
                continue
        next_week = bool(
            re.search(
                r"\bnext (week|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", text
            )
        )
        for index, name in enumerate(WEEKDAYS):
            if re.search(rf"\b{name.lower()}s?\b", text):
                found.append(self.weekday_date(index, next_week=next_week))
        return sorted(set(found))

    def period(self, text: str) -> tuple[date, date] | None:
        if re.search(r"\bnext (two|2) weeks\b", text):
            return self.today, self.today + timedelta(days=13)
        if re.search(r"\bnext week\b", text):
            start = _week_start(self.today) + timedelta(days=7)
            return start, start + timedelta(days=6)
        if re.search(r"\bthis week\b", text):
            return self.today, _week_start(self.today) + timedelta(days=6)
        return None

    def type_in(self, text: str) -> str | None:
        for word, kind in TYPE_WORDS.items():
            if re.search(rf"\b{word}\b", text):
                return kind
        return None

    def blocked(self, day: date) -> bool:
        profile = self.c.profile
        if profile:
            for span in profile.unavailable:
                start, end = span.split("..")
                if date.fromisoformat(start) <= day <= date.fromisoformat(end):
                    return True
        if self.c.plan and not self.c.plan.start_date <= day <= self.c.plan.end_date:
            return True  # outside the plan period (e.g. earlier in the plan's first week)
        return bool(self.c.race and day >= self.c.race.date)

    def free_day(self, w: WorkoutContext, avoid: set[date]) -> date | None:
        """A free day in the same week, not in the past, not next to another hard day."""
        start = _week_start(w.date)
        candidates = sorted(
            (start + timedelta(days=i) for i in range(7)),
            key=lambda d: (abs((d - w.date).days), d),
        )
        for day in candidates:
            if day == w.date or day < self.today or day in avoid or self.blocked(day):
                continue
            if any(o.id != w.id for o in self.on(day)):
                continue
            if w.type in HARD and any(
                o.id != w.id and o.type in HARD
                for o in self.on(day - timedelta(days=1)) + self.on(day + timedelta(days=1))
            ):
                continue
            return day
        return None

    def target(self, text: str) -> list[WorkoutContext]:
        """The workouts a request is about: by date, by type, or both."""
        kind = self.type_in(text)
        days = self.dates(text)
        pool = [w for w in self.runs() if w.editable and w.type != "race"]
        if days:
            pool = [w for w in pool if w.date in days]
        else:
            span = self.period(text) or (self.today, self.today + timedelta(days=7))
            pool = [w for w in pool if span[0] <= w.date <= span[1]]
        if kind:
            pool = [w for w in pool if w.type == kind]
        return sorted(pool, key=lambda w: w.date)

    def clarify(self, question: str, missing: str) -> Answer:
        return Answer(
            "clarification_required",
            question,
            question=question,
            missing=[missing],
        )

    def no_plan(self) -> Answer | None:
        if self.c.plan is None:
            state = self.c.sources.plan
            text = (
                "I can't reach your training plan right now, so I can't answer that reliably. "
                "Please try again in a moment."
                if state == "unavailable"
                else "You don't have an active training plan yet. Create a race goal and "
                "generate a plan first; then I can explain and adjust it."
            )
            return Answer("general_question", text, missing=["active training plan"])
        return None

    # --------------------------------------------------------------------------- answering
    def answer(self, message: str) -> Answer:
        text = " ".join(message.lower().split())
        running = re.search(r"\b(run|running|race|workout|training|plan|pace|km|marathon)\b", text)
        if not running and re.search(
            r"\b(weather|stock|bitcoin|recipe|poem|code|python|joke|politic\w*|movie)\b", text
        ):
            return Answer(
                "unsupported",
                "I can only help with your running and your training plan.",
            )
        if re.search(
            r"\b(pain|painful|injur\w*|hurts?|chest|dizz\w*|faint\w*|swollen|sprain\w*)\b", text
        ):
            return Answer(
                "general_question",
                "I'm not able to assess pain or injuries. Please stop running if it hurts, and "
                "have it checked by a doctor or physiotherapist, especially if it persists or "
                "gets worse. Once you have advice, I can help you adjust your plan.",
            )
        modify = re.search(
            r"\b(can'?t|cannot|unable to|move|reschedul\w*|easier|lighter|reduce|cut back|"
            r"skip|switch|swap|missed|travel\w*|only run|replace|cancel|add|change)\b",
            text,
        )
        if modify and not text.startswith(("why", "what", "how many", "when")):
            blocked = self.no_plan()
            return blocked or self.modification(text)
        return self.question(text)

    def modification(self, text: str) -> Answer:
        if "missed" in text:
            return self.missed(text)
        if re.search(
            r"\b(can'?t|cannot|unable to) (run|train)\b|\bskip\b|\bcancel\b", text
        ) and not re.search(r"\bonly run\b", text):
            return self.cannot(text)
        if re.search(r"\bonly run\b|\btravel\w*\b", text):
            return self.only_n(text)
        if re.search(r"\b(reduce|cut back)\b", text):
            return self.reduce(text)
        if re.search(r"\b(switch|swap|replace)\b", text) and re.search(
            r"\bto (an? )?(easy|recovery|rest)\b", text
        ):
            return self.switch(text)
        if re.search(r"\b(easier|lighter)\b", text):
            return self.easier(text)
        if re.search(r"\b(move|reschedul\w*)\b", text):
            return self.move(text)
        return self.clarify(
            "What exactly should I change: which workout (day or type), and how?",
            "the workout and the change",
        )

    def cannot(self, text: str) -> Answer:
        days = self.dates(text)
        if not days:
            return self.clarify(
                "Which day(s) can't you run? Please name the day or date.", "the date(s)"
            )
        answer = Answer("plan_modification", "")
        answer.assumptions = [f"{WEEKDAYS[d.weekday()]} = {d}" for d in days]
        moved, removed = [], []
        taken: set[date] = set(days)
        for day in days:
            for w in self.on(day):
                if not w.editable or w.type == "race":
                    answer.conflicts.append(f"{_describe(w)} cannot be changed.")
                    continue
                answer.refs.append(w.id)
                free = self.free_day(w, taken)
                if free:
                    taken.add(free)
                    answer.operations.append(_op("reschedule", w.id, free))
                    moved.append(
                        f"{w.title} from {w.weekday} {w.date} to {WEEKDAYS[free.weekday()]} {free}"
                    )
                else:
                    answer.operations.append(_op("remove", w.id))
                    removed.append(f"{w.title} on {w.weekday} {w.date}")
        if not answer.operations:
            when = ", ".join(f"{WEEKDAYS[d.weekday()]} {d}" for d in days)
            return Answer(
                "general_question",
                f"You have no changeable workout on {when}, so nothing needs to move.",
                assumptions=answer.assumptions,
                conflicts=answer.conflicts,
            )
        parts = []
        if moved:
            parts.append("move " + "; ".join(moved))
        if removed:
            parts.append("drop " + "; ".join(removed) + " (no safe free day that week)")
        answer.summary = "I propose to " + " and ".join(parts) + "."
        answer.reply = (
            answer.summary + " Review the proposal below and accept it if it works for you."
        )
        return answer

    def move(self, text: str) -> Answer:
        match = re.search(r"\bto (" + "|".join(d.lower() for d in WEEKDAYS) + r")\b", text)
        source_text = text[: match.start()] if match else text
        workouts = self.target(source_text)
        if not match:
            return self.clarify("Which day should I move it to?", "the new day")
        if len(workouts) != 1:
            return self.clarify(
                "Which workout do you mean? Please name its day or type (for example "
                "'Thursday's tempo run').",
                "the workout",
            )
        w = workouts[0]
        new = _week_start(w.date) + timedelta(days=WEEKDAYS.index(match.group(1).capitalize()))
        answer = Answer("plan_modification", "", refs=[w.id])
        answer.assumptions = [f"Same week as the workout: {WEEKDAYS[new.weekday()]} = {new}"]
        if new < self.today:
            return self.clarify(
                f"{WEEKDAYS[new.weekday()]} {new} has already passed. Which date do you mean?",
                "a future date",
            )
        answer.operations.append(_op("reschedule", w.id, new))
        others = [o for o in self.on(new) if o.id != w.id]
        for other in others:
            if not other.editable:
                answer.conflicts.append(f"{_describe(other)} is already on that day.")
                continue
            answer.refs.append(other.id)
            answer.operations.append(_op("reschedule", other.id, w.date))
            answer.conflicts.append(f"{other.title} was on {new}; it swaps to {w.date}.")
        answer.summary = (
            f"Move {w.title} from {w.weekday} {w.date} to {WEEKDAYS[new.weekday()]} {new}"
            + (" and swap the workout that was there." if others else ".")
        )
        answer.reply = answer.summary + " The training service checked the result; see the preview."
        return answer

    def easier(self, text: str) -> Answer:
        workouts = self.target(text)
        if len(workouts) != 1:
            return self.clarify(
                "Which workout should be easier? Please name its day or type.", "the workout"
            )
        w = workouts[0]
        answer = Answer("plan_modification", "", refs=[w.id])
        if w.type in HARD and w.distance_km:
            km = max(3.0, round(w.distance_km * 0.7 * 2) / 2)
            answer.operations.append(
                _op(
                    "replace",
                    w.id,
                    type="easy",
                    title="Easy run",
                    distance_m=km * 1000,
                    intensity="easy",
                    description=f"Easier replacement for {w.title}.",
                )
            )
            answer.summary = (
                f"Replace {w.title} on {w.weekday} {w.date} with an easy {km:g} km run."
            )
        elif w.distance_km:
            km = max(2.0, round(w.distance_km * 0.75 * 2) / 2)
            answer.operations.append(_op("update", w.id, distance_m=km * 1000))
            answer.summary = (
                f"Shorten {w.title} on {w.weekday} {w.date} from {w.distance_km:g} km to {km:g} km."
            )
        else:
            return self.clarify(
                "How should the workout be easier: shorter or slower?", "the change"
            )
        answer.reply = answer.summary + " Review it below."
        return answer

    def switch(self, text: str) -> Answer:
        kind_match = re.search(r"\bto (?:an? )?(easy|recovery|rest)\b", text)
        assert kind_match
        new_type = kind_match.group(1)
        workouts = self.target(text[: kind_match.start()])
        if len(workouts) != 1:
            return self.clarify(
                "Which workout should I switch? Name its day and type.", "the workout"
            )
        w = workouts[0]
        answer = Answer("plan_modification", "", refs=[w.id])
        if new_type == "rest":
            answer.operations.append(
                _op("replace", w.id, type="rest", title="Rest day", intensity="rest")
            )
            answer.summary = f"Replace {w.title} on {w.weekday} {w.date} with a rest day."
        else:
            km = max(3.0, round((w.distance_km or 5) * 0.8 * 2) / 2)
            answer.operations.append(
                _op(
                    "replace",
                    w.id,
                    type=new_type,
                    title=f"{new_type.capitalize()} run",
                    distance_m=km * 1000,
                    intensity="easy",
                )
            )
            answer.summary = (
                f"Switch {w.title} on {w.weekday} {w.date} to a {km:g} km {new_type} run."
            )
        answer.reply = answer.summary + " Review it below."
        return answer

    def reduce(self, text: str) -> Answer:
        span = self.period(text)
        if span is None:
            return self.clarify(
                "For which period should I reduce the volume (for example 'the next two weeks')?",
                "the period",
            )
        pool = [
            w
            for w in self.runs()
            if w.editable and w.type != "race" and span[0] <= w.date <= span[1] and w.distance_km
        ]
        if not pool:
            return Answer("general_question", "There are no changeable runs in that period.")
        answer = Answer("plan_modification", "", refs=[w.id for w in pool])
        answer.assumptions = [f"Period {span[0]} to {span[1]}; about 20% less per run."]
        for w in pool:
            km = max(2.0, round((w.distance_km or 0) * 0.8 * 2) / 2)
            if km < (w.distance_km or 0):
                answer.operations.append(_op("update", w.id, distance_m=km * 1000))
        if not answer.operations:
            return Answer(
                "general_question", "Those runs are already as short as I would make them."
            )
        answer.summary = (
            f"Reduce {len(answer.operations)} runs between {span[0]} and {span[1]} by about 20%."
        )
        answer.reply = answer.summary + " Review the changes below."
        return answer

    def only_n(self, text: str) -> Answer:
        span = self.period(text)
        count = next((n for word, n in NUMBERS.items() if re.search(rf"\b{word}\b", text)), None)
        digits = re.search(r"\bonly run (\d)\b", text)
        count = int(digits.group(1)) if digits else count
        if span is None or count is None:
            return self.clarify(
                "Which week, and how many times can you run? (e.g. 'next week, twice')",
                "the period and the number of runs",
            )
        pool = [
            w
            for w in self.runs()
            if w.editable and w.type != "race" and span[0] <= w.date <= span[1]
        ]
        priority = {"long": 0, "tempo": 1, "intervals": 1, "easy": 2, "recovery": 3}
        keep = sorted(pool, key=lambda w: (priority.get(w.type, 4), w.date))[:count]
        drop = [w for w in pool if w not in keep]
        if not drop:
            return Answer(
                "general_question", f"You already have {len(pool)} or fewer runs in that period."
            )
        answer = Answer("plan_modification", "", refs=[w.id for w in pool])
        answer.assumptions = [
            f"Period {span[0]} to {span[1]}; keep the {count} most important runs."
        ]
        answer.operations = [_op("remove", w.id) for w in drop]
        answer.summary = (
            "Keep "
            + ", ".join(f"{w.title} ({w.weekday})" for w in keep)
            + "; remove "
            + ", ".join(f"{w.title} ({w.weekday} {w.date})" for w in drop)
            + "."
        )
        answer.reply = answer.summary + " Review it below."
        return answer

    def missed(self, text: str) -> Answer:
        days = self.dates(text) or [self.today - timedelta(days=1)]
        missed = [w for d in days for w in self.on(d) if w.missed]
        if not missed:
            return Answer(
                "general_question",
                "I don't see a missed workout on that day in your plan. If you ran without "
                "recording it, you can add it as a manual activity.",
            )
        w = missed[0]
        week_end = _week_start(self.today) + timedelta(days=6)
        nxt = next(
            (
                o
                for o in self.runs()
                if o.editable and o.type in HARD - {"race"} and self.today <= o.date <= week_end
            ),
            None,
        )
        if nxt is None:
            return Answer(
                "training_explanation",
                f"You missed {w.title} on {w.weekday} {w.date}. Don't make it up by doubling a "
                "later session; just continue with the plan.",
                refs=[w.id],
            )
        answer = Answer("plan_modification", "", refs=[w.id, nxt.id])
        note = (
            f"{nxt.title}: keep it controlled after the missed session on {w.date}; "
            "don't add the missed distance."
        )
        answer.operations.append(_op("update", nxt.id, description=note))
        answer.summary = (
            "Keep the rest of the week as planned and add a note to "
            f"{nxt.title} on {nxt.weekday} {nxt.date}."
        )
        answer.reply = (
            f"You missed {w.title} on {w.weekday} {w.date}. Making it up would stack hard days, so "
            + answer.summary[0].lower()
            + answer.summary[1:]
        )
        return answer

    # --------------------------------------------------------------------------- questions
    def question(self, text: str) -> Answer:
        for term, explanation in GLOSSARY.items():
            if term in text and re.search(r"\b(what|mean|meaning|explain)\b", text):
                return Answer("general_question", explanation)
        if re.search(
            r"\b(felt|legs|tired|exhausted|was (hard|easy|tough))\b", text
        ) and not text.endswith("?"):
            return Answer(
                "workout_feedback",
                "Thanks for telling me. You can log how the run felt (exertion 1-10) in the "
                "feedback form of the activity; I take it into account. I won't change your "
                "plan unless you ask me to.",
            )
        blocked = self.no_plan()
        if re.search(
            r"\b(weeks?|days?) (until|till|to|before)\b.*\brace\b|\bhow long until\b", text
        ):
            if blocked:
                return blocked
            race = self.c.race
            assert race
            return Answer(
                "general_question",
                f"Your race{f' ({race.name})' if race.name else ''} is on {race.date}: "
                f"{race.days_to_race} days, about {race.weeks_to_race:g} weeks from today. "
                f"Your goal is {race.target_time} ({race.target_pace}).",
            )
        if re.search(
            r"\blast run\b|\bfaster than planned\b|\bslower than planned\b|\blast activity\b", text
        ):
            return self.last_run()
        explain = re.search(r"\b(why|approach|how should)\b", text)
        if not explain and re.search(
            r"\b(this week|plan for the week|my week|week's plan)\b", text
        ):
            if blocked:
                return blocked
            start, end = _week_start(self.today), _week_start(self.today) + timedelta(days=6)
            week = [w for w in self.runs() if start <= w.date <= end]
            if not week:
                return Answer("training_explanation", "You have no workouts scheduled this week.")
            lines = "\n".join(f"- {_describe(w)}" for w in week)
            return Answer(
                "training_explanation",
                f"This week ({start} to {end}):\n{lines}",
                refs=[w.id for w in week],
            )
        days = self.dates(text)
        kind = self.type_in(text)
        if days or kind or re.search(r"\b(why|approach|how should)\b", text):
            if blocked:
                return blocked
            pool = [w for w in self.runs() if w.date >= self.today]
            if days:
                pool = [w for w in self.runs() if w.date in days]
            if kind:
                pool = [w for w in pool if w.type == kind]
            if not pool:
                return Answer(
                    "training_explanation",
                    "I don't see a matching workout in the next weeks of your plan.",
                )
            w = pool[0]
            reply = f"{_describe(w)}. This session {PURPOSE.get(w.type, 'is part of your plan')}."
            if w.segments:
                reply += " Structure: " + "; ".join(w.segments) + "."
            if re.search(r"\b(approach|how should)\b", text):
                reply += (
                    " Start easy, keep the effort even, fuel and drink on longer runs, "
                    "and slow down if your breathing gets hard."
                )
            return Answer("training_explanation", reply, refs=[w.id])
        if blocked:
            return blocked
        upcoming = [w for w in self.runs() if w.date >= self.today and w.status == "planned"]
        if upcoming:
            return Answer(
                "general_question",
                f"Your next workout: {_describe(upcoming[0])}. Ask me about your week, a "
                "workout, your race, or request a change.",
                refs=[upcoming[0].id],
            )
        return Answer("general_question", "I don't see upcoming workouts in your plan.")

    def last_run(self) -> Answer:
        if self.c.sources.activities == "unavailable":
            return Answer(
                "general_question",
                "I can't reach your activities right now, so I can't compare your last run.",
                missing=["recent activities"],
            )
        if not self.c.activities:
            return Answer(
                "general_question",
                "I don't see any recorded runs in the last two weeks.",
                missing=["recent activities"],
            )
        last = self.c.activities[0]
        planned = next(
            (w for w in self.c.workouts if w.date == last.date and w.type != "rest"), None
        )
        text = (
            f"Your last run was on {last.weekday} {last.date}: {last.distance_km:g} km"
            + (f" at {last.pace}" if last.pace else "")
            + "."
        )
        actual = _pace_seconds(last.pace)
        if planned and planned.pace and actual:
            low = _pace_seconds(planned.pace.split("-")[0])
            high = _pace_seconds(planned.pace.split("-")[-1])
            assert low and high
            if actual < low:
                text += f" That is faster than the planned {planned.pace}."
            elif actual > high:
                text += f" That is slower than the planned {planned.pace}."
            else:
                text += f" That is within the planned {planned.pace}."
            return Answer("training_explanation", text, refs=[planned.id])
        if planned:
            text += f" It was planned as {planned.title} without a target pace."
            return Answer("training_explanation", text, refs=[planned.id])
        text += " There was no planned workout that day to compare with."
        return Answer("general_question", text)


class MockCoachProvider:
    name = "mock"
    model = "runcloud-mock-coach-v1"

    def generate(self, request: CoachRequest) -> ProviderResult:
        answer = MockCoach(request.context).answer(request.message)
        return ProviderResult(
            text=json.dumps(answer.json()),
            provider=self.name,
            model=self.model,
            finish_reason="stop",
            usage={},
        )
