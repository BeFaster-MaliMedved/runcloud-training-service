"""Context checks, the LLM output contract, plan validation rules and the mock planner."""

from __future__ import annotations

import itertools
import json
import uuid
from datetime import date, timedelta
from typing import Any

import pytest

from app.domain.context import ActivityRecord, Preferences, Unavailability, build_context
from app.domain.plan import Intensity, PlanConstraints, RaceSnapshot, Workout, WorkoutType
from app.domain.proposal import (
    PROPOSAL_JSON_SCHEMA,
    PlanProposal,
    ProposalError,
    parse_proposal,
    to_plan_content,
)
from app.domain.races import ExperienceLevel
from app.domain.validation import Rules, validate_plan
from app.providers.base import GenerationRequest
from app.providers.mock import MockProvider, build_proposal
from app.providers.prompts import context_payload, initial_messages, run_dates

TODAY = date(2026, 12, 10)


def race(weeks: int = 10, distance: float = 10000, target: int = 3000) -> RaceSnapshot:
    return RaceSnapshot(
        race_goal_id=uuid.uuid4(),
        name="Test",
        distance_m=distance,
        race_date=TODAY + timedelta(days=weeks * 7 + 2),
        target_time_s=target,
    )


def context(**changes: Any):  # type: ignore[no-untyped-def]
    values: dict[str, Any] = {
        "today": TODAY,
        "time_zone": "UTC",
        "race": race(),
        "experience_override": None,
        "preferences": Preferences(
            experience_level=ExperienceLevel.INTERMEDIATE,
            training_days=[2, 4, 6, 7],
            long_run_day=7,
            weekly_run_count=4,
        ),
        "unavailability": [],
        "activities": [],
        "history_days": 30,
        "max_plan_weeks": 26,
    }
    values.update(changes)
    return build_context(**values)


def content_for(ctx):  # type: ignore[no-untyped-def]
    proposal = parse_proposal(json.dumps(build_proposal(ctx)))
    content, problems, _ = to_plan_content(
        proposal,
        start_date=ctx.start_date,
        end_date=ctx.race.race_date,
        time_zone="UTC",
        constraints=ctx.constraints(),
        namespace=uuid.uuid4(),
    )
    assert content is not None, problems
    return content


def check(ctx, workouts: list[Workout], **kwargs: Any) -> set[str]:  # type: ignore[no-untyped-def]
    issues = validate_plan(
        workouts,
        start_date=ctx.start_date,
        end_date=ctx.race.race_date,
        race_distance_m=ctx.race.distance_m,
        target_time_s=ctx.race.target_time_s,
        constraints=ctx.constraints(),
        rules=Rules(),
        **kwargs,
    )
    return {i.code for i in issues if i.severity == "error"}


# ---------------------------------------------------------------------------------- context
def test_history_is_summarized_and_experience_inferred() -> None:
    runs = [
        ActivityRecord(
            local_date=TODAY - timedelta(days=d),
            distance_m=14000,
            moving_duration_s=4200,
            average_heart_rate=150,
        )
        for d in range(1, 29, 2)
    ]
    ctx, _ = context(activities=runs, preferences=Preferences(training_days=[1, 3, 5, 7]))
    assert ctx is not None
    assert ctx.history.activity_count == 14
    assert ctx.history.weekly_distance_m == pytest.approx(196000 / (30 / 7), rel=1e-3)
    assert ctx.history.longest_run_m == 14000
    assert ctx.history.average_pace_s_per_km == 300
    assert ctx.inferred_experience == ExperienceLevel.ADVANCED
    assert ctx.experience_source == "inferred"


def test_override_beats_declared_and_inferred_experience() -> None:
    ctx, _ = context(experience_override=ExperienceLevel.BEGINNER)
    assert ctx is not None
    assert (ctx.experience, ctx.experience_source) == (ExperienceLevel.BEGINNER, "override")


def test_unrealistic_goal_gives_a_warning() -> None:
    slow = [
        ActivityRecord(
            local_date=TODAY - timedelta(days=d), distance_m=5000, moving_duration_s=2400
        )
        for d in (2, 5, 9)
    ]
    _, issues = context(activities=slow, race=race(weeks=4, target=2400))
    assert "ambitious_target" in {i.code for i in issues}


def test_past_race_date_is_an_error() -> None:
    ctx, issues = context(race=race(weeks=-1))
    assert ctx is None and "race_date_not_future" in {i.code for i in issues}


# ---------------------------------------------------------------------------- LLM contract
def _schema_objects(schema: dict[str, Any]):  # type: ignore[no-untyped-def]
    if schema.get("type") == "object":
        yield schema
        for value in schema["properties"].values():
            yield from _schema_objects(value)
    if schema.get("type") == "array":
        yield from _schema_objects(schema["items"])


def test_proposal_schema_is_strict_mode_compatible_and_matches_the_model() -> None:
    objects = list(_schema_objects(PROPOSAL_JSON_SCHEMA))
    assert len(objects) == 4
    for item in objects:
        assert item["additionalProperties"] is False
        assert item["required"] == list(item["properties"])
    text = json.dumps(PROPOSAL_JSON_SCHEMA)
    for keyword in ("minimum", "maximum", "pattern", "minLength", "format"):
        assert keyword not in text
    assert set(PROPOSAL_JSON_SCHEMA["properties"]) == set(PlanProposal.model_fields)


def test_invalid_json_and_schema_mismatch_are_reported() -> None:
    with pytest.raises(ProposalError) as broken:
        parse_proposal("{not json")
    assert broken.value.code == "invalid_json"
    with pytest.raises(ProposalError) as mismatch:
        parse_proposal(json.dumps({"summary": "x", "warnings": [], "weeks": [], "workouts": [{}]}))
    assert mismatch.value.code == "schema_mismatch"


def test_model_text_is_sanitized() -> None:
    ctx, _ = context()
    proposal = build_proposal(ctx)
    proposal["workouts"][0]["title"] = "<script>alert(1)</script>\x00" + "x" * 300
    proposal["warnings"] = ["Goal is ambitious\x07", ""]
    content, problems, warnings = to_plan_content(
        parse_proposal(json.dumps(proposal)),
        start_date=ctx.start_date,
        end_date=ctx.race.race_date,
        time_zone="UTC",
        constraints=ctx.constraints(),
        namespace=uuid.uuid4(),
    )
    assert content is not None and not problems
    title = content.workouts[0].title
    assert "\x00" not in title and len(title) <= 120  # stored as plain text, rendered escaped
    assert [w.message for w in warnings] == ["Goal is ambitious"]


def test_prompts_contain_no_identity() -> None:
    ctx, _ = context(race=race())
    messages = initial_messages(ctx, Rules())
    text = " ".join(m.content for m in messages)
    assert "Test" not in context_payload(ctx, Rules()).values()
    assert "user_key" not in text and "@" not in text


# ------------------------------------------------------------------------------- validation
def test_mock_plan_is_valid() -> None:
    ctx, _ = context()
    content = content_for(ctx)
    assert check(ctx, list(content.workouts), weeks=content.weeks) == set()


@pytest.mark.parametrize(
    ("days", "rpw", "level", "history", "weeks", "distance"),
    list(
        itertools.product(
            [[1, 3, 5, 7], [6, 7], [1, 2, 3, 4, 5, 6, 7]],
            [None, 3],
            ["beginner", "advanced"],
            [False, True],
            [1, 6, 20],
            [5000, 42195],
        )
    ),
)
def test_mock_plans_pass_validation_for_many_profiles(
    days: list[int], rpw: int | None, level: str, history: bool, weeks: int, distance: float
) -> None:
    if rpw and rpw > len(days):
        pytest.skip("not a valid profile")
    runs = (
        [
            ActivityRecord(
                local_date=TODAY - timedelta(days=d), distance_m=9000, moving_duration_s=2900
            )
            for d in range(1, 28, 3)
        ]
        if history
        else []
    )
    ctx, _ = context(
        race=race(weeks=weeks, distance=distance, target=1500 if distance == 5000 else 14400),
        preferences=Preferences(
            experience_level=level, training_days=days, long_run_day=days[-1], weekly_run_count=rpw
        ),
        activities=runs,
    )
    assert ctx is not None
    content = content_for(ctx)
    assert check(ctx, list(content.workouts), weeks=content.weeks) == set()


def _modified(ctx, change) -> list[Workout]:  # type: ignore[no-untyped-def]
    workouts = list(content_for(ctx).workouts)
    return change(workouts)


def _easy(workouts: list[Workout]) -> list[Workout]:
    return [w for w in workouts if w.type == "easy"]


@pytest.mark.parametrize(
    ("code", "change"),
    [
        (
            "outside_plan_period",
            lambda ws: [
                *ws,
                ws[0].model_copy(
                    update={"id": uuid.uuid4(), "date": ws[-1].date + timedelta(days=1)}
                ),
            ],
        ),
        ("race_day", lambda ws: [w for w in ws if w.type != "race"]),
        ("duplicate_date", lambda ws: [*ws, _easy(ws)[0].model_copy(update={"id": uuid.uuid4()})]),
        (
            "duplicate_workout_id",
            lambda ws: [
                *ws,
                _easy(ws)[0].model_copy(update={"date": _easy(ws)[0].date + timedelta(days=1)}),
            ],
        ),
        (
            "not_training_day",
            lambda ws: [
                w
                if w.id != _easy(ws)[1].id
                else w.model_copy(update={"date": w.date - timedelta(days=w.date.weekday())})
                for w in ws
            ],
        ),
        (
            "weekly_increase",
            lambda ws: [
                w.model_copy(update={"distance_m": w.distance_m * 2.5}) if w.type == "easy" else w
                for w in ws
            ],
        ),
        (
            "long_run_jump",
            lambda ws: [
                w.model_copy(update={"distance_m": 30000}) if w.id == _easy(ws)[3].id else w
                for w in ws
            ],
        ),
    ],
)
def test_validation_rules_detect_problems(code: str, change) -> None:  # type: ignore[no-untyped-def]
    ctx, _ = context()
    assert code in check(ctx, _modified(ctx, change))


def test_back_to_back_hard_and_unavailability() -> None:
    ctx, _ = context()
    workouts = list(content_for(ctx).workouts)
    long_run = next(w for w in workouts if w.type == "long")
    after = long_run.model_copy(
        update={
            "id": uuid.uuid4(),
            "date": long_run.date + timedelta(days=1),
            "type": WorkoutType.TEMPO,
            "intensity": Intensity.HARD,
        }
    )
    workouts = [w for w in workouts if w.date != after.date] + [after]
    assert "back_to_back_hard" in check(ctx, workouts)

    blocked, _ = context(
        unavailability=[
            Unavailability(
                start_date=TODAY + timedelta(days=8), end_date=TODAY + timedelta(days=12)
            )
        ]
    )
    plain = list(content_for(ctx).workouts)
    assert blocked is not None
    issues = validate_plan(
        plain,
        start_date=blocked.start_date,
        end_date=blocked.race.race_date,
        race_distance_m=blocked.race.distance_m,
        target_time_s=blocked.race.target_time_s,
        constraints=blocked.constraints(),
        rules=Rules(),
    )
    assert "unavailable_day" in {i.code for i in issues}


def test_missing_taper_is_detected() -> None:
    ctx, _ = context(race=race(weeks=10))
    workouts = list(content_for(ctx).workouts)
    race_day = ctx.race.race_date
    extra = [
        Workout(
            id=uuid.uuid4(),
            date=race_day - timedelta(days=d),
            type="easy",
            title="Extra",
            distance_m=12000,
            intensity="easy",
        )
        for d in (3, 5)
        if all(w.date != race_day - timedelta(days=d) for w in workouts)
    ]
    heavier = [
        w.model_copy(update={"distance_m": 12000})
        if w.date > race_day - timedelta(days=7) and w.type == "easy"
        else w
        for w in workouts
    ]
    assert "taper" in check(ctx, heavier + extra)


def test_edit_mode_softens_load_rules_but_not_structure() -> None:
    ctx, _ = context()
    workouts = _modified(
        ctx,
        lambda ws: [
            w.model_copy(update={"distance_m": w.distance_m * 3}) if w.type == "easy" else w
            for w in ws
        ],
    )
    assert "weekly_increase" not in check(ctx, workouts, mode="edit", today=TODAY)
    duplicate = _modified(
        ctx, lambda ws: [*ws, _easy(ws)[0].model_copy(update={"id": uuid.uuid4()})]
    )
    assert "duplicate_date" in check(ctx, duplicate, mode="edit", today=TODAY)


def test_progression_limits_are_configurable() -> None:
    ctx, _ = context()
    workouts = _modified(
        ctx,
        lambda ws: [
            w.model_copy(update={"distance_m": w.distance_m * 1.6}) if w.type == "easy" else w
            for w in ws
        ],
    )
    strict = validate_plan(
        workouts,
        start_date=ctx.start_date,
        end_date=ctx.race.race_date,
        race_distance_m=ctx.race.distance_m,
        target_time_s=ctx.race.target_time_s,
        constraints=ctx.constraints(),
        rules=Rules(max_weekly_increase_pct=5, max_weekly_increase_km=1),
    )
    lenient = validate_plan(
        workouts,
        start_date=ctx.start_date,
        end_date=ctx.race.race_date,
        race_distance_m=ctx.race.distance_m,
        target_time_s=ctx.race.target_time_s,
        constraints=ctx.constraints(),
        rules=Rules(max_weekly_increase_pct=80, max_weekly_increase_km=30),
    )
    assert any(i.code == "weekly_increase" for i in strict)
    assert not any(i.code == "weekly_increase" for i in lenient)


def test_paces_are_individualized() -> None:
    fast, _ = context(race=race(target=2400))
    slow, _ = context(race=race(target=3600))
    history = [
        ActivityRecord(
            local_date=TODAY - timedelta(days=d), distance_m=8000, moving_duration_s=8 * 420
        )
        for d in (2, 4, 6)
    ]
    slow_history, _ = context(race=race(target=2400), activities=history)

    def easy_pace(ctx) -> int:  # type: ignore[no-untyped-def]
        proposal = MockProvider().generate(GenerationRequest(context=ctx, messages=[], schema={}))
        return next(
            w["pace_fast_s_per_km"]
            for w in json.loads(proposal.text)["workouts"]
            if w["type"] == "easy"
        )

    assert easy_pace(fast) < easy_pace(slow)
    assert easy_pace(slow_history) > easy_pace(fast)  # recent slower runs keep easy runs easy


def test_constraints_round_trip() -> None:
    ctx, _ = context()
    assert (
        PlanConstraints.model_validate(ctx.constraints().model_dump(mode="json"))
        == ctx.constraints()
    )


def test_prompt_lists_the_allowed_run_dates_with_weekdays() -> None:
    blocked = Unavailability(start_date=date(2026, 12, 17), end_date=date(2026, 12, 17))
    ctx, _ = context(unavailability=[blocked])
    assert ctx is not None
    # Week of Mon 14 Dec 2026; training days Tue, Thu, Sat, Sun; Thursday 17th unavailable.
    assert run_dates(ctx, date(2026, 12, 14), date(2026, 12, 20)) == [
        "2026-12-15 (Tuesday)",
        "2026-12-19 (Saturday)",
        "2026-12-20 (Sunday)",
    ]
    weeks = context_payload(ctx, Rules())["weeks"]
    assert all(entry["run_dates"] for entry in weeks[:-1])
