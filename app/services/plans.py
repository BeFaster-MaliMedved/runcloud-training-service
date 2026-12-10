"""Plan commands (write side) and draft handling.

Every command: the caller is authenticated (user_key from the token), the plan is loaded by
replaying its events (owner only), the requested change is validated against the whole
resulting plan, the client's expected version is enforced, and the events are appended
atomically with their outbox rows and projection updates (app.services.eventstore.append).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import PlanDraft, PlanView
from app.db.models import RaceGoal as RaceGoalRow
from app.domain.diff import changed_fields
from app.domain.events import (
    NewEvent,
    PlanActivated,
    PlanArchived,
    PlanCompleted,
    PlanCreated,
    PlanRestored,
    WorkoutAdded,
    WorkoutCompleted,
    WorkoutRemoved,
    WorkoutRescheduled,
    WorkoutUpdated,
    apply,
)
from app.domain.issues import Issue
from app.domain.plan import (
    Completion,
    GeneratedBy,
    PlanContent,
    PlanState,
    PlanStatus,
    RaceSnapshot,
    Workout,
    WorkoutSpec,
    WorkoutStatus,
    WorkoutType,
)
from app.domain.validation import Rules, validate_plan
from app.services import eventstore
from app.services.eventstore import ConcurrencyConflict

PLAN_NAMESPACE = uuid.UUID("7d3c0c51-58c4-4d8a-9a43-2f3a8b0f5e11")


@dataclass
class CommandOutcome:
    state: PlanState
    warnings: list[Issue]
    workout_id: uuid.UUID | None = None
    applied: bool = True  # False for a dry run


def plan_today(state: PlanState) -> date:
    return datetime.now(ZoneInfo(state.time_zone)).date()


def _lock_user(session: Session, user_key: str) -> None:
    """Serialize plan activation per user (one active plan)."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": user_key})


# ------------------------------------------------------------------------------------ drafts
def get_draft(session: Session, user_key: str, draft_id: uuid.UUID) -> PlanDraft:
    draft = session.get(PlanDraft, draft_id)
    if draft is None or draft.user_key != user_key:
        raise ServiceError(404, "Draft not found.")
    return draft


def stale_reason(session: Session, settings: Settings, draft: PlanDraft) -> str | None:
    if draft.status != "pending":
        return None
    race = session.get(RaceGoalRow, draft.race_goal_id)
    if race is None or race.status != "active":
        return "The race goal of this draft is no longer active."
    if race.updated_at != draft.race_goal_updated_at:
        return "The race goal was changed after this draft was generated."
    if draft.created_at < datetime.now(UTC) - timedelta(hours=settings.draft_max_age_hours):
        return f"The draft is older than {settings.draft_max_age_hours} hours."
    content = PlanContent.model_validate(draft.content)
    if datetime.now(ZoneInfo(content.time_zone)).date() >= content.end_date:
        return "The race date has been reached."
    return None


def discard_draft(session: Session, user_key: str, draft_id: uuid.UUID) -> PlanDraft:
    draft = get_draft(session, user_key, draft_id)
    if draft.status == "accepted":
        raise ServiceError(409, "An accepted draft cannot be discarded.", code="draft_accepted")
    if draft.status != "discarded":
        draft.status = "discarded"
        draft.decided_at = datetime.now(UTC)
        session.commit()
    return draft


def accept_draft(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    draft_id: uuid.UUID,
    replace_active: bool,
    correlation_id: str,
) -> tuple[PlanState, bool]:
    """Activate a draft atomically. Idempotent: accepting it again returns the same plan.

    Returns (plan state, created)."""
    _lock_user(session, user_key)
    draft = session.scalars(
        select(PlanDraft)
        .where(PlanDraft.id == draft_id, PlanDraft.user_key == user_key)
        .with_for_update()
    ).first()
    if draft is None:
        raise ServiceError(404, "Draft not found.")
    if draft.status == "accepted" and draft.plan_id is not None:
        state = eventstore.load_state(session, draft.plan_id, user_key=user_key)
        assert state is not None
        session.rollback()
        return state, False
    if draft.status == "discarded":
        raise ServiceError(409, "This draft was discarded.", code="draft_discarded")
    reason = "This draft is stale." if draft.status == "stale" else None
    reason = reason or stale_reason(session, settings, draft)
    if reason:
        draft.status = "stale"
        session.commit()
        raise ServiceError(409, f"{reason} Generate a new plan.", code="draft_stale")

    content = PlanContent.model_validate(draft.content)
    race = RaceSnapshot.model_validate(draft.race)
    issues = validate_plan(
        list(content.workouts),
        start_date=content.start_date,
        end_date=content.end_date,
        race_distance_m=race.distance_m,
        target_time_s=race.target_time_s,
        constraints=content.constraints,
        rules=Rules.from_settings(settings),
        mode="generation",
        weeks=content.weeks,
    )
    if any(i.severity == "error" for i in issues):  # never activate an invalid plan
        raise ServiceError(
            409,
            "The draft no longer passes validation; generate a new plan.",
            code="draft_invalid",
            details=[i.model_dump(mode="json") for i in issues if i.severity == "error"],
        )

    active = session.scalars(
        select(PlanView).where(PlanView.user_key == user_key, PlanView.status == "active")
    ).first()
    if active is not None and not replace_active:
        raise ServiceError(
            409,
            "You already have an active plan. Confirm that the new plan should replace it "
            "(its history is kept).",
            code="active_plan_exists",
            details={"active_plan_id": str(active.plan_id)},
        )

    plan_id = uuid.uuid5(PLAN_NAMESPACE, str(draft.id))
    try:
        if active is not None:
            old = eventstore.load_state(session, active.plan_id, user_key=user_key)
            assert old is not None
            eventstore.append(
                session,
                settings,
                old,
                [
                    NewEvent(
                        "plan.archived",
                        PlanArchived(reason="replaced", replaced_by_plan_id=plan_id),
                    )
                ],
                plan_id=old.plan_id,
                user_key=user_key,
                expected_version=old.version,
                correlation_id=correlation_id,
            )
        state = eventstore.append(
            session,
            settings,
            None,
            [
                NewEvent(
                    "plan.created",
                    PlanCreated(
                        race=race,
                        content=content,
                        generated_by=GeneratedBy(
                            provider=draft.provider,
                            model=draft.model,
                            job_id=draft.job_id,
                            draft_id=draft.id,
                        ),
                    ),
                ),
                NewEvent(
                    "plan.activated",
                    PlanActivated(replaced_plan_id=active.plan_id if active else None),
                ),
            ],
            plan_id=plan_id,
            user_key=user_key,
            expected_version=0,
            correlation_id=correlation_id,
        )
    except ConcurrencyConflict:
        session.rollback()
        raise ServiceError(
            409, "The plan changed concurrently; try again.", code="conflict"
        ) from None
    draft.status = "accepted"
    draft.plan_id = plan_id
    draft.decided_at = datetime.now(UTC)

    from app.services import matching  # local import: matching uses this module

    state = matching.backfill(session, settings, state, correlation_id=correlation_id)
    session.commit()
    return state, True


# ---------------------------------------------------------------------------------- commands
def load_for_command(
    session: Session, user_key: str, plan_id: uuid.UUID, expected_version: int
) -> PlanState:
    state = eventstore.load_state(session, plan_id, user_key=user_key)
    if state is None:
        raise ServiceError(404, "Plan not found.")
    if state.status != PlanStatus.ACTIVE:
        raise ServiceError(
            409,
            f"The plan is {state.status.value}; only the active plan can be changed.",
            code="plan_not_active",
        )
    if state.version != expected_version:
        raise ServiceError(
            409,
            f"The plan has changed (now version {state.version}, you sent {expected_version}). "
            "Reload and try again.",
            code="version_conflict",
            details={"current_version": state.version},
        )
    return state


def _editable(state: PlanState, workout_id: uuid.UUID, today: date) -> Workout:
    workout = state.workouts.get(workout_id)
    if workout is None:
        raise ServiceError(404, "Workout not found.")
    if workout.is_completed:
        raise ServiceError(409, "Completed workouts cannot be changed.", code="workout_locked")
    if workout.date < today:
        raise ServiceError(409, "Past workouts cannot be changed.", code="workout_locked")
    if workout.type == WorkoutType.RACE:
        raise ServiceError(
            409,
            "The race is defined by your race goal and cannot be edited here.",
            code="workout_locked",
        )
    return workout


def _check_and_append(
    session: Session,
    settings: Settings,
    state: PlanState,
    events: list[NewEvent],
    *,
    correlation_id: str,
    dry_run: bool,
    workout_id: uuid.UUID | None = None,
    before_commit: Callable[[PlanState], None] | None = None,
) -> CommandOutcome:
    """Validate the whole resulting plan, then append (unless dry run)."""
    preview = state
    for offset, event in enumerate(events, start=1):
        preview = apply(
            preview,
            aggregate_id=state.plan_id,
            user_key=state.user_key,
            version=state.version + offset,
            event_type=event.event_type,
            payload=event.payload,
            occurred_at=datetime.now(UTC),
        )
    issues = validate_plan(
        list(preview.workouts.values()),
        start_date=preview.start_date,
        end_date=preview.end_date,
        race_distance_m=preview.race.distance_m,
        target_time_s=preview.race.target_time_s,
        constraints=preview.constraints,
        rules=Rules.from_settings(settings),
        mode="edit",
        today=plan_today(state),
    )
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        raise ServiceError(
            422,
            "The change would make the plan invalid: " + " ".join(e.message for e in errors),
            code="plan_validation",
            details=[i.model_dump(mode="json") for i in issues],
        )
    warnings = [i for i in issues if i.severity == "warning"]
    if dry_run:
        session.rollback()
        return CommandOutcome(preview, warnings, workout_id, applied=False)
    try:
        new_state = eventstore.append(
            session,
            settings,
            state,
            events,
            plan_id=state.plan_id,
            user_key=state.user_key,
            expected_version=state.version,
            correlation_id=correlation_id,
        )
    except ConcurrencyConflict:
        session.rollback()
        raise ServiceError(
            409,
            "The plan was changed concurrently. Reload and try again.",
            code="version_conflict",
        ) from None
    if before_commit is not None:
        before_commit(new_state)
    session.commit()
    return CommandOutcome(new_state, warnings, workout_id)


def edit_workout(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    expected_version: int,
    changes: dict[str, Any],
    correlation_id: str,
    dry_run: bool = False,
) -> CommandOutcome:
    state = load_for_command(session, user_key, plan_id, expected_version)
    today = plan_today(state)
    workout = _editable(state, workout_id, today)
    if not changes:
        raise ServiceError(422, "No changes were given.")
    if changes.get("type") == WorkoutType.RACE.value:
        raise ServiceError(422, "A workout cannot be turned into the race.")
    merged = workout.spec().model_dump() | changes
    try:
        spec = WorkoutSpec.model_validate(merged)
    except ValueError as exc:
        raise ServiceError(422, f"Invalid workout: {exc}", code="invalid_workout") from None
    if spec.date < today:
        raise ServiceError(422, "A workout cannot be moved into the past.")
    updated = Workout(id=workout.id, status=workout.status, **spec.model_dump())
    fields = [f for f in changed_fields(workout, updated) if f != "status"]
    if not fields:
        raise ServiceError(422, "The workout already has these values.", code="no_changes")
    event: NewEvent
    if fields == ["date"]:
        event = NewEvent(
            "workout.rescheduled",
            WorkoutRescheduled(workout_id=workout.id, from_date=workout.date, to_date=spec.date),
        )
    else:
        event = NewEvent(
            "workout.updated",
            WorkoutUpdated(
                workout=updated, changed_fields=tuple(fields), previous_date=workout.date
            ),
        )
    return _check_and_append(
        session,
        settings,
        state,
        [event],
        correlation_id=correlation_id,
        dry_run=dry_run,
        workout_id=workout.id,
    )


def add_workout(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    expected_version: int,
    spec: WorkoutSpec,
    correlation_id: str,
    dry_run: bool = False,
) -> CommandOutcome:
    state = load_for_command(session, user_key, plan_id, expected_version)
    today = plan_today(state)
    if spec.date < today:
        raise ServiceError(422, "Workouts can only be added for today or later.")
    if spec.type == WorkoutType.RACE:
        raise ServiceError(422, "The plan already has its race.")
    workout = Workout(id=uuid.uuid4(), **spec.model_dump())
    return _check_and_append(
        session,
        settings,
        state,
        [NewEvent("workout.added", WorkoutAdded(workout=workout))],
        correlation_id=correlation_id,
        dry_run=dry_run,
        workout_id=workout.id,
    )


def remove_workout(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    expected_version: int,
    correlation_id: str,
    dry_run: bool = False,
) -> CommandOutcome:
    state = load_for_command(session, user_key, plan_id, expected_version)
    workout = _editable(state, workout_id, plan_today(state))
    return _check_and_append(
        session,
        settings,
        state,
        [NewEvent("workout.removed", WorkoutRemoved(workout_id=workout.id))],
        correlation_id=correlation_id,
        dry_run=dry_run,
        workout_id=workout.id,
    )


def complete_workout(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    expected_version: int,
    note: str | None,
    correlation_id: str,
) -> CommandOutcome:
    state = load_for_command(session, user_key, plan_id, expected_version)
    workout = state.workouts.get(workout_id)
    if workout is None:
        raise ServiceError(404, "Workout not found.")
    if not workout.is_run:
        raise ServiceError(422, "Rest days cannot be completed.")
    if workout.is_completed:
        raise ServiceError(409, "The workout is already completed.", code="workout_locked")
    if workout.date > plan_today(state):
        raise ServiceError(422, "A future workout cannot be marked as completed.")
    events = [
        NewEvent(
            "workout.completed",
            WorkoutCompleted(
                workout_id=workout.id,
                completion=Completion(source="manual", completed_at=datetime.now(UTC), note=note),
            ),
        )
    ]
    if workout.type == WorkoutType.RACE:
        events.append(NewEvent("plan.completed", PlanCompleted(race_workout_id=workout.id)))
    return _check_and_append(
        session,
        settings,
        state,
        events,
        correlation_id=correlation_id,
        dry_run=False,
        workout_id=workout.id,
        before_commit=lambda new: complete_race_goal(session, new),
    )


def complete_race_goal(session: Session, state: PlanState) -> None:
    """When the plan is completed (race done), its race goal is completed too (same commit)."""
    if state.status != PlanStatus.COMPLETED:
        return
    race = session.get(RaceGoalRow, state.race.race_goal_id)
    if race is not None and race.status == "active":
        race.status = "completed"
        race.updated_at = datetime.now(UTC)


def archive_plan(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    expected_version: int,
    correlation_id: str,
) -> CommandOutcome:
    state = load_for_command(session, user_key, plan_id, expected_version)
    new_state = eventstore.append(
        session,
        settings,
        state,
        [NewEvent("plan.archived", PlanArchived(reason="user"))],
        plan_id=plan_id,
        user_key=user_key,
        expected_version=expected_version,
        correlation_id=correlation_id,
    )
    session.commit()
    return CommandOutcome(new_state, [])


def restore(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    plan_id: uuid.UUID,
    version: int,
    expected_version: int,
    correlation_id: str,
    dry_run: bool = False,
) -> CommandOutcome:
    """Bring back the future schedule of an earlier version as a NEW version.

    Completed workouts and everything before today are kept as they are now; from the old
    version only planned workouts from today on are taken. The event store is not rewritten.
    """
    state = load_for_command(session, user_key, plan_id, expected_version)
    if not 1 <= version < state.version:
        raise ServiceError(422, f"Choose a version between 1 and {state.version - 1}.")
    target = eventstore.load_state(session, plan_id, user_key=user_key, upto=version)
    assert target is not None
    today = plan_today(state)

    preserved = {w.id: w for w in state.workouts.values() if w.is_completed or w.date < today}
    taken_dates = {w.date for w in preserved.values()}
    restored: dict[uuid.UUID, Workout] = {}
    for workout in target.sorted_workouts():
        if workout.date < today or workout.id in preserved or workout.date in taken_dates:
            continue
        if workout.type == WorkoutType.RACE and any(
            w.type == WorkoutType.RACE for w in preserved.values()
        ):
            continue
        restored[workout.id] = workout.model_copy(
            update={"status": WorkoutStatus.PLANNED, "completion": None}
        )
        taken_dates.add(workout.date)
    result = preserved | restored
    removed = [wid for wid in state.workouts if wid not in result]
    if {k: v.model_dump(mode="json") for k, v in result.items()} == {
        k: v.model_dump(mode="json") for k, v in state.workouts.items()
    }:
        raise ServiceError(
            409, "The current schedule already matches that version.", code="no_changes"
        )
    event = NewEvent(
        "plan.restored",
        PlanRestored(
            restored_from_version=version,
            workouts=tuple(sorted(result.values(), key=lambda w: (w.date, str(w.id)))),
            preserved_workout_ids=tuple(sorted(preserved, key=str)),
            restored_workout_ids=tuple(sorted(restored, key=str)),
            removed_workout_ids=tuple(sorted(removed, key=str)),
        ),
    )
    return _check_and_append(
        session, settings, state, [event], correlation_id=correlation_id, dry_run=dry_run
    )
