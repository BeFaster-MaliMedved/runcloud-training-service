"""Query side: reads served from the CQRS projections (plan_view, workout_view,
plan_version_view). Only version history states are computed from the event store, because a
historical state is by definition a replay up to that version."""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.plan_schemas import (
    CalendarOut,
    CompareOut,
    DraftOut,
    GenerationJobOut,
    JobError,
    MatchedActivityOut,
    MatchOut,
    PlanOut,
    VersionOut,
    VersionStateOut,
    WeekSummary,
    WorkoutOut,
)
from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import (
    ActivityFact,
    ActivityMatch,
    GenerationJob,
    PlanDraft,
    PlanVersionView,
    PlanView,
    WorkoutView,
)
from app.domain.diff import diff
from app.domain.issues import Issue
from app.domain.plan import PlanContent, RaceSnapshot, Week, Workout, WorkoutType, calendar_weeks
from app.domain.validation import estimated_km
from app.services import eventstore
from app.services.plans import stale_reason

MAX_CALENDAR_DAYS = 62


def job_out(job: GenerationJob) -> GenerationJobOut:
    return GenerationJobOut(
        id=job.id,
        status=job.status,
        race_goal_id=job.race_goal_id,
        attempts=job.attempts,
        max_attempts=job.max_attempts,
        next_attempt_at=job.next_attempt_at if job.status == "retry_pending" else None,
        provider=job.provider,
        model=job.model,
        warnings=[Issue.model_validate(w) for w in job.warnings],
        error=(
            JobError(
                code=job.error_code, message=job.error_message or "", details=job.error_details
            )
            if job.error_code and job.status in ("failed", "retry_pending")
            else None
        ),
        draft_id=job.draft_id,
        attempt_log=job.attempt_log,
        created_at=job.created_at,
        updated_at=job.updated_at,
        finished_at=job.finished_at,
    )


def _summaries(
    weeks: list[Week] | tuple[Week, ...],
    start: date,
    end: date,
    workouts: list[Workout],
    actual: dict[uuid.UUID, float] | None = None,
) -> list[WeekSummary]:
    focus = {w.number: w.focus for w in weeks}
    totals: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    from app.domain.plan import week_number

    for workout in workouts:
        if not workout.is_run:
            continue
        bucket = totals[week_number(start, workout.date)]
        bucket["planned"] += estimated_km(workout) * 1000
        bucket["runs"] += 1
        if workout.is_completed:
            bucket["completed_count"] += 1
            bucket["completed"] += (actual or {}).get(workout.id) or (workout.distance_m or 0)
    return [
        WeekSummary(
            number=number,
            start_date=first,
            end_date=last,
            focus=focus.get(number),
            planned_distance_m=round(totals[number]["planned"], 1),
            completed_distance_m=round(totals[number]["completed"], 1),
            run_count=int(totals[number]["runs"]),
            completed_count=int(totals[number]["completed_count"]),
        )
        for number, first, last in calendar_weeks(start, end)
    ]


def draft_out(session: Session, settings: Settings, draft: PlanDraft) -> DraftOut:
    content = PlanContent.model_validate(draft.content)
    workouts = list(content.workouts)
    return DraftOut(
        id=draft.id,
        status=draft.status,
        stale_reason=stale_reason(session, settings, draft),
        job_id=draft.job_id,
        race=RaceSnapshot.model_validate(draft.race),
        start_date=content.start_date,
        end_date=content.end_date,
        time_zone=content.time_zone,
        summary=content.summary,
        weeks=_summaries(content.weeks, content.start_date, content.end_date, workouts),
        workouts=workouts,
        warnings=[Issue.model_validate(w) for w in draft.warnings],
        provider=draft.provider,
        model=draft.model,
        plan_id=draft.plan_id,
        total_distance_m=round(sum(w.distance_m or 0 for w in workouts), 1),
        created_at=draft.created_at,
        expires_at=draft.created_at + timedelta(hours=settings.draft_max_age_hours),
    )


def list_drafts(session: Session, user_key: str, status: str | None) -> list[PlanDraft]:
    query = select(PlanDraft).where(PlanDraft.user_key == user_key)
    if status:
        query = query.where(PlanDraft.status == status)
    return list(session.scalars(query.order_by(PlanDraft.created_at.desc()).limit(50)))


def list_jobs(session: Session, user_key: str) -> list[GenerationJob]:
    return list(
        session.scalars(
            select(GenerationJob)
            .where(GenerationJob.user_key == user_key)
            .order_by(GenerationJob.created_at.desc())
            .limit(20)
        )
    )


def plan_out(view: PlanView) -> PlanOut:
    return PlanOut(
        id=view.plan_id,
        status=view.status,
        version=view.version,
        race=RaceSnapshot.model_validate(view.race),
        start_date=view.start_date,
        end_date=view.end_date,
        time_zone=view.time_zone,
        summary=view.summary,
        weeks=[Week.model_validate(w) for w in view.weeks],
        generated_by=view.generated_by,
        workout_count=view.workout_count,
        completed_count=view.completed_count,
        planned_distance_m=round(view.planned_distance_m, 1),
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def get_plan_view(session: Session, user_key: str, plan_id: uuid.UUID) -> PlanView:
    view = session.get(PlanView, plan_id)
    if view is None or view.user_key != user_key:
        raise ServiceError(404, "Plan not found.")
    return view


def active_plan_view(session: Session, user_key: str) -> PlanView:
    view = session.scalars(
        select(PlanView).where(PlanView.user_key == user_key, PlanView.status == "active")
    ).first()
    if view is None:
        raise ServiceError(404, "You have no active plan.", code="no_active_plan")
    return view


def list_plans(session: Session, user_key: str) -> list[PlanView]:
    return list(
        session.scalars(
            select(PlanView)
            .where(PlanView.user_key == user_key)
            .order_by(PlanView.created_at.desc())
        )
    )


def plan_today(view: PlanView) -> date:
    return datetime.now(ZoneInfo(view.time_zone)).date()


def _activity_out(fact: ActivityFact) -> MatchedActivityOut:
    return MatchedActivityOut(
        activity_id=fact.activity_id,
        local_date=fact.local_date,
        distance_m=fact.distance_m,
        duration_s=fact.duration_s,
        average_pace_s_per_km=fact.average_pace_s_per_km,
        source=fact.source,
    )


def _workouts_out(session: Session, view: PlanView, rows: list[WorkoutView]) -> list[WorkoutOut]:
    today = plan_today(view)
    ids = [r.matched_activity_id for r in rows if r.matched_activity_id]
    facts = (
        {
            f.activity_id: f
            for f in session.scalars(select(ActivityFact).where(ActivityFact.activity_id.in_(ids)))
        }
        if ids
        else {}
    )
    result = []
    for row in rows:
        workout = Workout.model_validate(row.data)
        fact = facts.get(row.matched_activity_id) if row.matched_activity_id else None
        result.append(
            WorkoutOut(
                **workout.model_dump(),
                plan_id=row.plan_id,
                week_number=row.week_number,
                editable=(
                    view.status == "active"
                    and not workout.is_completed
                    and workout.date >= today
                    and workout.type != WorkoutType.RACE
                ),
                missed=workout.is_run and not workout.is_completed and workout.date < today,
                activity=_activity_out(fact) if fact else None,
            )
        )
    return result


def calendar(
    session: Session, user_key: str, plan_id: uuid.UUID, date_from: date, date_to: date
) -> CalendarOut:
    view = get_plan_view(session, user_key, plan_id)
    if date_to < date_from:
        raise ServiceError(422, "date_to must not be before date_from.")
    if (date_to - date_from).days > MAX_CALENDAR_DAYS:
        raise ServiceError(422, f"At most {MAX_CALENDAR_DAYS} days per request.")
    rows = list(
        session.scalars(
            select(WorkoutView)
            .where(
                WorkoutView.plan_id == plan_id,
                WorkoutView.date >= date_from,
                WorkoutView.date <= date_to,
            )
            .order_by(WorkoutView.date, WorkoutView.workout_id)
        )
    )
    all_rows = list(
        session.scalars(
            select(WorkoutView)
            .where(WorkoutView.plan_id == plan_id)
            .order_by(WorkoutView.date, WorkoutView.workout_id)
        )
    )
    workouts = _workouts_out(session, view, all_rows)
    actual = {w.id: w.activity.distance_m for w in workouts if w.activity}
    summaries = _summaries(
        [Week.model_validate(w) for w in view.weeks],
        view.start_date,
        view.end_date,
        [Workout.model_validate(r.data) for r in all_rows],
        actual,
    )
    in_range = {r.workout_id for r in rows}
    return CalendarOut(
        plan_id=view.plan_id,
        version=view.version,
        date_from=date_from,
        date_to=date_to,
        today=plan_today(view),
        weeks=[w for w in summaries if w.end_date >= date_from and w.start_date <= date_to],
        workouts=[w for w in workouts if w.id in in_range],
    )


def workout(
    session: Session, user_key: str, plan_id: uuid.UUID, workout_id: uuid.UUID
) -> WorkoutOut:
    view = get_plan_view(session, user_key, plan_id)
    row = session.get(WorkoutView, workout_id)
    if row is None or row.plan_id != plan_id:
        raise ServiceError(404, "Workout not found.")
    return _workouts_out(session, view, [row])[0]


def versions(session: Session, user_key: str, plan_id: uuid.UUID) -> list[VersionOut]:
    get_plan_view(session, user_key, plan_id)
    rows = session.scalars(
        select(PlanVersionView)
        .where(PlanVersionView.plan_id == plan_id)
        .order_by(PlanVersionView.version.desc())
    )
    return [
        VersionOut(
            version=r.version,
            event_type=r.event_type,
            occurred_at=r.occurred_at,
            description=r.description,
            changed_workout_ids=[uuid.UUID(i) for i in r.changed_workout_ids],
        )
        for r in rows
    ]


def version_state(
    session: Session, user_key: str, plan_id: uuid.UUID, version: int
) -> VersionStateOut:
    view = get_plan_view(session, user_key, plan_id)
    if not 1 <= version <= view.version:
        raise ServiceError(404, f"Version {version} does not exist (1 to {view.version}).")
    state = eventstore.load_state(session, plan_id, user_key=user_key, upto=version)
    previous = (
        eventstore.load_state(session, plan_id, user_key=user_key, upto=version - 1)
        if version > 1
        else None
    )
    assert state is not None
    return VersionStateOut(
        plan_id=plan_id,
        version=version,
        current_version=view.version,
        status=state.status.value,
        workouts=state.sorted_workouts(),
        changes_from_previous=diff(previous.workouts, state.workouts) if previous else None,
    )


def compare(
    session: Session, user_key: str, plan_id: uuid.UUID, from_version: int, to_version: int
) -> CompareOut:
    view = get_plan_view(session, user_key, plan_id)
    for version in (from_version, to_version):
        if not 1 <= version <= view.version:
            raise ServiceError(404, f"Version {version} does not exist (1 to {view.version}).")
    before = eventstore.load_state(session, plan_id, user_key=user_key, upto=from_version)
    after = eventstore.load_state(session, plan_id, user_key=user_key, upto=to_version)
    assert before is not None and after is not None
    return CompareOut(
        plan_id=plan_id,
        from_version=from_version,
        to_version=to_version,
        diff=diff(before.workouts, after.workouts),
    )


def matches_out(session: Session, matches: list[ActivityMatch]) -> list[MatchOut]:
    ids = [m.activity_id for m in matches]
    facts = (
        {
            f.activity_id: f
            for f in session.scalars(select(ActivityFact).where(ActivityFact.activity_id.in_(ids)))
        }
        if ids
        else {}
    )
    return [
        MatchOut(
            activity_id=m.activity_id,
            status=m.status,
            reason=m.reason,
            decided_by=m.decided_by,
            plan_id=m.plan_id,
            workout_id=m.workout_id,
            candidate_workout_ids=[uuid.UUID(c) for c in m.candidate_workout_ids],
            activity=_activity_out(facts[m.activity_id]) if m.activity_id in facts else None,
            updated_at=m.updated_at,
        )
        for m in matches
    ]


def now_utc() -> datetime:
    return datetime.now(UTC)
