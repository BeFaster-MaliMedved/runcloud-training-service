"""The LLM output contract: a plan proposal, its JSON Schema, parsing and conversion.

The model returns exactly this JSON (schema-constrained output where the provider supports it).
It is only a proposal: it is parsed, converted into the domain model (Pydantic validation) and
then checked by the deterministic business rules. Nothing the model returns is trusted as is.

The schema uses only the subset that strict structured-output modes accept: every property is
required, optional values are nullable, `additionalProperties` is false, and there are no
numeric or length keywords (ranges are enforced afterwards by Pydantic).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from app.domain.issues import Issue
from app.domain.plan import (
    Intensity,
    PaceRange,
    PlanConstraints,
    PlanContent,
    Segment,
    SegmentType,
    Week,
    Workout,
    WorkoutSpec,
    WorkoutType,
    calendar_weeks,
)

MAX_MODEL_WARNINGS = 10
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class ProposalError(Exception):
    """The output is not a usable proposal (not JSON, or not the schema)."""

    def __init__(self, code: str, messages: list[str]) -> None:
        super().__init__("; ".join(messages))
        self.code = code
        self.messages = messages


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProposalSegment(_Strict):
    order: int
    type: SegmentType
    distance_km: float | None
    duration_min: float | None
    repetitions: int
    pace_fast_s_per_km: int | None
    pace_slow_s_per_km: int | None
    recovery: str | None


class ProposalWorkout(_Strict):
    key: str
    date: date
    type: WorkoutType
    title: str
    description: str
    distance_km: float | None
    duration_min: float | None
    pace_fast_s_per_km: int | None
    pace_slow_s_per_km: int | None
    intensity: Intensity
    segments: list[ProposalSegment]


class ProposalWeek(_Strict):
    week_number: int
    focus: str


class PlanProposal(_Strict):
    summary: str
    warnings: list[str]
    weeks: list[ProposalWeek]
    workouts: list[ProposalWorkout]


def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_PACE = {
    "pace_fast_s_per_km": _nullable("integer"),
    "pace_slow_s_per_km": _nullable("integer"),
}
SEGMENT_SCHEMA = _object(
    {
        "order": {"type": "integer"},
        "type": {"type": "string", "enum": [t.value for t in SegmentType]},
        "distance_km": _nullable("number"),
        "duration_min": _nullable("number"),
        "repetitions": {"type": "integer"},
        **_PACE,
        "recovery": _nullable("string"),
    }
)
WORKOUT_SCHEMA = _object(
    {
        "key": {"type": "string"},
        "date": {"type": "string", "description": "YYYY-MM-DD"},
        "type": {"type": "string", "enum": [t.value for t in WorkoutType]},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "distance_km": _nullable("number"),
        "duration_min": _nullable("number"),
        **_PACE,
        "intensity": {"type": "string", "enum": [i.value for i in Intensity]},
        "segments": {"type": "array", "items": SEGMENT_SCHEMA},
    }
)
PROPOSAL_JSON_SCHEMA: dict[str, Any] = _object(
    {
        "summary": {"type": "string"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "weeks": {
            "type": "array",
            "items": _object({"week_number": {"type": "integer"}, "focus": {"type": "string"}}),
        },
        "workouts": {"type": "array", "items": WORKOUT_SCHEMA},
    }
)


def parse_proposal(text: str) -> PlanProposal:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ProposalError("invalid_json", [f"Output is not valid JSON: {exc}"]) from None
    try:
        return PlanProposal.model_validate(data)
    except ValidationError as exc:
        messages = [
            f"{'.'.join(str(p) for p in error['loc'])}: {error['msg']}"
            for error in exc.errors()[:20]
        ]
        raise ProposalError("schema_mismatch", messages) from None


def clean_text(value: str, limit: int) -> str:
    """Model text is stored and shown as plain text only: strip control characters, cap length."""
    return _CONTROL.sub("", value).strip()[:limit]


def _pace(fast: int | None, slow: int | None, where: str) -> PaceRange | None:
    if fast is None and slow is None:
        return None
    if fast is None or slow is None:
        raise ValueError(f"{where}: give both ends of the pace range or neither")
    return PaceRange(min_s_per_km=fast, max_s_per_km=slow)


def _distance(value_km: float | None) -> float | None:
    return None if value_km is None else round(value_km * 1000, 1)


def _duration(value_min: float | None) -> int | None:
    return None if value_min is None else round(value_min * 60)


def to_plan_content(
    proposal: PlanProposal,
    *,
    start_date: date,
    end_date: date,
    time_zone: str,
    constraints: PlanConstraints,
    namespace: uuid.UUID,
) -> tuple[PlanContent | None, list[Issue], list[Issue]]:
    """Convert to the domain model. Returns (content, conversion errors, model warnings).

    Workout ids are derived from the job (`namespace`) and the model's keys, so the same output
    always produces the same plan.
    """
    problems: list[Issue] = []
    workouts: list[Workout] = []
    keys: set[str] = set()
    for item in proposal.workouts:
        where = f"Workout '{item.key}' ({item.date})"
        if item.key in keys:
            problems.append(
                Issue(
                    code="duplicate_workout_key", severity="error", message=f"{where}: key reused"
                )
            )
            continue
        keys.add(item.key)
        try:
            segments = tuple(
                Segment(
                    order=s.order,
                    type=s.type,
                    distance_m=_distance(s.distance_km),
                    duration_s=_duration(s.duration_min),
                    repetitions=s.repetitions,
                    pace=_pace(s.pace_fast_s_per_km, s.pace_slow_s_per_km, f"{where} segment"),
                    recovery=clean_text(s.recovery, 300) if s.recovery else None,
                )
                for s in item.segments
            )
            spec = WorkoutSpec(
                date=item.date,
                type=item.type,
                title=clean_text(item.title, 120) or item.type.value.title(),
                description=clean_text(item.description, 1000),
                distance_m=_distance(item.distance_km),
                duration_s=_duration(item.duration_min),
                pace=_pace(item.pace_fast_s_per_km, item.pace_slow_s_per_km, where),
                intensity=item.intensity,
                segments=segments,
            )
        except (ValidationError, ValueError) as exc:
            detail = (
                "; ".join(e["msg"] for e in exc.errors()[:3])
                if isinstance(exc, ValidationError)
                else str(exc)
            )
            problems.append(
                Issue(
                    code="invalid_workout",
                    severity="error",
                    message=f"{where}: {detail}",
                    date=item.date,
                )
            )
            continue
        workouts.append(
            Workout(id=uuid.uuid5(namespace, item.key), **spec.model_dump(exclude_none=False))
        )

    calendar = {n: (first, last) for n, first, last in calendar_weeks(start_date, end_date)}
    if any(w.week_number < 1 for w in proposal.weeks):
        problems.append(
            Issue(code="week_numbering", severity="error", message="Week numbers start at 1.")
        )
    weeks = tuple(
        Week(
            number=w.week_number,
            start_date=calendar.get(w.week_number, (start_date, end_date))[0],
            end_date=calendar.get(w.week_number, (start_date, end_date))[1],
            focus=clean_text(w.focus, 300) or None,
        )
        for w in proposal.weeks
        if w.week_number >= 1
    )  # (numbers below 1 are reported above)
    model_warnings = [
        Issue(code="model_warning", severity="warning", message=clean_text(text, 300))
        for text in proposal.warnings[:MAX_MODEL_WARNINGS]
        if clean_text(text, 300)
    ]
    if problems:
        return None, problems, model_warnings
    content = PlanContent(
        start_date=start_date,
        end_date=end_date,
        time_zone=time_zone,
        summary=clean_text(proposal.summary, 300),
        constraints=constraints,
        weeks=weeks,
        workouts=tuple(sorted(workouts, key=lambda w: w.date)),
    )
    return content, [], model_warnings
