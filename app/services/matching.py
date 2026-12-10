"""Activity-to-workout matching (deterministic rules).

Input: activities learned from runcloud.activities (activity_facts). Output: events on the plan
(`workout.activity_matched` / `workout.activity_unmatched`) plus the match state per activity
(activity_matches) and an append-only decision log (match_decisions).

Rules, for the user's active plan only:
1. Exactly one planned, not yet completed run on the activity's local date, and the distance
   fits (0.5x to 1.6x the planned distance, or no planned distance): matched automatically.
2. One such run but the distance does not fit, or several candidates: "suggested"; the user
   confirms or rejects.
3. No run on that date but one on the day before or after: "suggested" (moved workout).
4. Otherwise "unmatched" (an extra run). Unmatched activities are fine.
One activity matches at most one workout and one workout at most one activity. A user's
rejection is final for that activity (not re-matched automatically). Updated activities are
re-evaluated if their date moved; deleted ones release their workout. The plan is never
regenerated because of an activity.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import ActivityFact, ActivityMatch, MatchDecision, PlanView
from app.domain.events import (
    MatchedActivity,
    NewEvent,
    PlanCompleted,
    WorkoutActivityMatched,
    WorkoutActivityUnmatched,
)
from app.domain.plan import Completion, PlanState, PlanStatus, Workout, WorkoutType
from app.services import eventstore

FIT_RANGE = (0.5, 1.6)


def active_plan(session: Session, user_key: str) -> PlanState | None:
    view = session.scalars(
        select(PlanView).where(PlanView.user_key == user_key, PlanView.status == "active")
    ).first()
    if view is None:
        return None
    return eventstore.load_state(session, view.plan_id, user_key=user_key)


def fits(workout: Workout, fact: ActivityFact) -> bool:
    if workout.distance_m:
        ratio = fact.distance_m / workout.distance_m
        return FIT_RANGE[0] <= ratio <= FIT_RANGE[1]
    if workout.duration_s and fact.duration_s:
        ratio = fact.duration_s / workout.duration_s
        return FIT_RANGE[0] <= ratio <= FIT_RANGE[1]
    return True


def _record(
    session: Session,
    fact_activity_id: uuid.UUID,
    user_key: str,
    *,
    status: str,
    reason: str,
    decided_by: str,
    plan_id: uuid.UUID | None = None,
    workout_id: uuid.UUID | None = None,
    candidates: list[uuid.UUID] | None = None,
) -> ActivityMatch:
    match = session.get(ActivityMatch, fact_activity_id)
    if match is None:
        match = ActivityMatch(activity_id=fact_activity_id, user_key=user_key)
        session.add(match)
    match.status = status
    match.reason = reason
    match.decided_by = decided_by
    match.plan_id = plan_id
    match.workout_id = workout_id
    match.candidate_workout_ids = [str(c) for c in candidates or []]
    match.updated_at = datetime.now(UTC)
    session.add(
        MatchDecision(
            activity_id=fact_activity_id,
            user_key=user_key,
            decision=status,
            workout_id=workout_id,
            reason=reason,
            decided_by=decided_by,
        )
    )
    session.flush()
    return match


def _match(
    session: Session,
    settings: Settings,
    state: PlanState,
    workout: Workout,
    fact: ActivityFact,
    *,
    decided_by: str,
    reason: str,
    correlation_id: str,
    causation_id: str | None,
) -> PlanState:
    events = [
        NewEvent(
            "workout.activity_matched",
            WorkoutActivityMatched(
                workout_id=workout.id,
                activity_id=fact.activity_id,
                decided_by=decided_by,  # type: ignore[arg-type]
                completion=Completion(
                    source="activity", completed_at=datetime.now(UTC), activity_id=fact.activity_id
                ),
                activity=MatchedActivity(
                    local_date=fact.local_date,
                    distance_m=fact.distance_m,
                    duration_s=fact.duration_s,
                ),
            ),
        )
    ]
    if workout.type == WorkoutType.RACE:
        events.append(NewEvent("plan.completed", PlanCompleted(race_workout_id=workout.id)))
    new_state = eventstore.append(
        session,
        settings,
        state,
        events,
        plan_id=state.plan_id,
        user_key=state.user_key,
        expected_version=state.version,
        correlation_id=correlation_id,
        causation_id=causation_id,
    )
    from app.services.plans import complete_race_goal

    complete_race_goal(session, new_state)
    _record(
        session,
        fact.activity_id,
        state.user_key,
        status="matched",
        reason=reason,
        decided_by=decided_by,
        plan_id=state.plan_id,
        workout_id=workout.id,
    )
    return new_state


def _unmatch(
    session: Session,
    settings: Settings,
    state: PlanState,
    workout: Workout,
    activity_id: uuid.UUID,
    *,
    decided_by: str,
    reason: str,
    correlation_id: str,
    causation_id: str | None,
) -> PlanState:
    return eventstore.append(
        session,
        settings,
        state,
        [
            NewEvent(
                "workout.activity_unmatched",
                WorkoutActivityUnmatched(
                    workout_id=workout.id,
                    activity_id=activity_id,
                    decided_by=decided_by,  # type: ignore[arg-type]
                    reason=reason,
                ),
            )
        ],
        plan_id=state.plan_id,
        user_key=state.user_key,
        expected_version=state.version,
        correlation_id=correlation_id,
        causation_id=causation_id,
    )


def _auto_match(
    session: Session,
    settings: Settings,
    state: PlanState,
    fact: ActivityFact,
    *,
    correlation_id: str,
    causation_id: str | None,
) -> tuple[PlanState, str]:
    open_runs = [w for w in state.workouts.values() if w.is_run and not w.is_completed]
    exact = [w for w in open_runs if w.date == fact.local_date]

    def suggest(reason: str, candidates: list[Workout]) -> tuple[PlanState, str]:
        _record(
            session,
            fact.activity_id,
            state.user_key,
            status="suggested",
            reason=reason,
            decided_by="auto",
            plan_id=state.plan_id,
            candidates=[w.id for w in sorted(candidates, key=lambda w: w.date)],
        )
        return state, "suggested"

    if len(exact) == 1:
        if fits(exact[0], fact):
            new_state = _match(
                session,
                settings,
                state,
                exact[0],
                fact,
                decided_by="auto",
                reason="exact_date",
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
            return new_state, "matched"
        return suggest("distance_mismatch", exact)
    if len(exact) > 1:
        return suggest("multiple_candidates", exact)
    adjacent = [w for w in open_runs if abs((w.date - fact.local_date).days) == 1]
    if adjacent:
        return suggest("adjacent_day", adjacent)
    already = any(
        w.is_run and w.is_completed and w.date == fact.local_date for w in state.workouts.values()
    )
    _record(
        session,
        fact.activity_id,
        state.user_key,
        status="unmatched",
        reason="workout_already_matched" if already else "no_workout",
        decided_by="auto",
        plan_id=state.plan_id,
    )
    return state, "unmatched"


def on_activity_upserted(
    session: Session,
    settings: Settings,
    fact: ActivityFact,
    *,
    correlation_id: str,
    causation_id: str | None,
) -> str:
    match = session.get(ActivityMatch, fact.activity_id)
    if match is not None and match.status == "dismissed":
        return "dismissed"
    state = active_plan(session, fact.user_key)
    if match is not None and match.status == "matched":
        if state is None or match.plan_id != state.plan_id:
            return "unchanged"  # matched in an earlier plan: history stays as it is
        workout = state.workouts.get(match.workout_id) if match.workout_id else None
        still_ours = (
            workout is not None
            and workout.completion is not None
            and workout.completion.activity_id == fact.activity_id
        )
        if still_ours and workout is not None and workout.date == fact.local_date:
            return "unchanged"  # new metrics are read from activity_facts
        if still_ours and workout is not None:
            state = _unmatch(
                session,
                settings,
                state,
                workout,
                fact.activity_id,
                decided_by="auto",
                reason="activity_date_changed",
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
    if state is None:
        _record(
            session,
            fact.activity_id,
            fact.user_key,
            status="unmatched",
            reason="no_active_plan",
            decided_by="auto",
        )
        return "unmatched"
    if not state.start_date <= fact.local_date <= state.end_date + timedelta(days=1):
        _record(
            session,
            fact.activity_id,
            fact.user_key,
            status="unmatched",
            reason="outside_plan",
            decided_by="auto",
            plan_id=state.plan_id,
        )
        return "unmatched"
    _state, outcome = _auto_match(
        session, settings, state, fact, correlation_id=correlation_id, causation_id=causation_id
    )
    return outcome


def on_activity_deleted(
    session: Session,
    settings: Settings,
    activity_id: uuid.UUID,
    user_key: str,
    *,
    correlation_id: str,
    causation_id: str | None,
) -> str:
    match = session.get(ActivityMatch, activity_id)
    if match is None or match.user_key != user_key:
        return "ignored"
    if match.status == "matched" and match.plan_id is not None:
        state = eventstore.load_state(session, match.plan_id, user_key=user_key)
        workout = state.workouts.get(match.workout_id) if state and match.workout_id else None
        if (
            state is not None
            and state.status == PlanStatus.ACTIVE
            and workout is not None
            and workout.completion is not None
            and workout.completion.activity_id == activity_id
        ):
            _unmatch(
                session,
                settings,
                state,
                workout,
                activity_id,
                decided_by="auto",
                reason="activity_deleted",
                correlation_id=correlation_id,
                causation_id=causation_id,
            )
    _record(
        session,
        activity_id,
        user_key,
        status="unmatched",
        reason="activity_deleted",
        decided_by="auto",
        plan_id=match.plan_id,
    )
    return "released"


def backfill(
    session: Session, settings: Settings, state: PlanState, *, correlation_id: str
) -> PlanState:
    """After activation: match activities already known for the plan's past days."""
    from app.services.plans import plan_today

    today = plan_today(state)
    facts = session.scalars(
        select(ActivityFact)
        .where(
            ActivityFact.user_key == state.user_key,
            ActivityFact.deleted.is_(False),
            ActivityFact.local_date >= state.start_date,
            ActivityFact.local_date <= today,
        )
        .order_by(ActivityFact.local_date, ActivityFact.activity_id)
    ).all()
    for fact in facts:
        match = session.get(ActivityMatch, fact.activity_id)
        if match is not None and (
            match.status == "dismissed"
            or (match.status == "matched" and match.plan_id == state.plan_id)
        ):
            continue
        state, _ = _auto_match(
            session, settings, state, fact, correlation_id=correlation_id, causation_id=None
        )
    return state


# ---------------------------------------------------------------------------- user decisions
def _owned_fact(session: Session, user_key: str, activity_id: uuid.UUID) -> ActivityFact:
    fact = session.get(ActivityFact, activity_id)
    if fact is None or fact.user_key != user_key or fact.deleted:
        raise ServiceError(404, "Activity not found.")
    return fact


def confirm(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    activity_id: uuid.UUID,
    workout_id: uuid.UUID,
    correlation_id: str,
) -> PlanState:
    fact = _owned_fact(session, user_key, activity_id)
    state = active_plan(session, user_key)
    if state is None:
        raise ServiceError(409, "There is no active plan.", code="no_active_plan")
    workout = state.workouts.get(workout_id)
    if workout is None:
        raise ServiceError(404, "Workout not found in the active plan.")
    if workout.completion is not None and workout.completion.activity_id == activity_id:
        return state  # already matched to this activity: idempotent
    if not workout.is_run:
        raise ServiceError(422, "An activity cannot be matched to a rest day.")
    if workout.is_completed:
        raise ServiceError(
            409,
            "That workout is already completed with another activity.",
            code="workout_already_matched",
        )
    if abs((workout.date - fact.local_date).days) > 3:
        raise ServiceError(422, "The activity is more than 3 days away from that workout.")
    match = session.get(ActivityMatch, activity_id)
    if match is not None and match.status == "matched" and match.plan_id == state.plan_id:
        previous = state.workouts.get(match.workout_id) if match.workout_id else None
        if previous is not None and previous.completion is not None:
            state = _unmatch(
                session,
                settings,
                state,
                previous,
                activity_id,
                decided_by="user",
                reason="moved_by_user",
                correlation_id=correlation_id,
                causation_id=None,
            )
    state = _match(
        session,
        settings,
        state,
        workout,
        fact,
        decided_by="user",
        reason="confirmed_by_user",
        correlation_id=correlation_id,
        causation_id=None,
    )
    session.commit()
    return state


def reject(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    activity_id: uuid.UUID,
    correlation_id: str,
) -> None:
    """The user says this activity does not belong to a workout (also undoes a wrong match)."""
    _owned_fact(session, user_key, activity_id)
    match = session.get(ActivityMatch, activity_id)
    plan_id = match.plan_id if match else None
    if match is not None and match.status == "matched" and match.plan_id is not None:
        state = eventstore.load_state(session, match.plan_id, user_key=user_key)
        workout = state.workouts.get(match.workout_id) if state and match.workout_id else None
        if state is None or state.status != PlanStatus.ACTIVE:
            raise ServiceError(409, "Matches of an inactive plan cannot be changed.")
        if workout is not None and workout.completion is not None:
            _unmatch(
                session,
                settings,
                state,
                workout,
                activity_id,
                decided_by="user",
                reason="rejected_by_user",
                correlation_id=correlation_id,
                causation_id=None,
            )
    _record(
        session,
        activity_id,
        user_key,
        status="dismissed",
        reason="rejected_by_user",
        decided_by="user",
        plan_id=plan_id,
    )
    session.commit()


def list_matches(session: Session, user_key: str, status: str | None) -> list[ActivityMatch]:
    query = select(ActivityMatch).where(ActivityMatch.user_key == user_key)
    if status:
        query = query.where(ActivityMatch.status == status)
    return list(session.scalars(query.order_by(ActivityMatch.updated_at.desc()).limit(200)))


def facts_by_id(session: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, ActivityFact]:
    if not ids:
        return {}
    rows = session.scalars(select(ActivityFact).where(ActivityFact.activity_id.in_(ids)))
    return {row.activity_id: row for row in rows}
