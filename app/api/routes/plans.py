"""Accepted plans: queries (CQRS projections) and commands (event-sourced).

Through Kong: /api/training/v1/plans/... Commands take the plan version the client is looking
at (`expected_version`); a stale version is rejected with 409 version_conflict. Commands that
change workouts accept `?dry_run=true` to get the validation warnings without saving.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, status

from app.api.deps import AppSettings, CorrelationId, DbSession, UserKey
from app.api.plan_schemas import (
    CalendarOut,
    CommandResult,
    CompareOut,
    CompleteWorkout,
    PlanOut,
    RestoreRequest,
    VersionedCommand,
    VersionOut,
    VersionStateOut,
    WorkoutCreate,
    WorkoutOut,
    WorkoutPatch,
)
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND
from app.domain.plan import WorkoutSpec
from app.services import plans, queries
from app.services.plans import CommandOutcome

router = APIRouter(prefix="/v1/plans", tags=["plans"], responses=AUTH_ERRORS)
DryRun = Annotated[bool, Query(description="Validate only; nothing is saved.")]
COMMAND_ERRORS = {**NOT_FOUND, **CONFLICT, **INVALID}


def _result(session: DbSession, user: str, outcome: CommandOutcome) -> CommandResult:
    workout = None
    if outcome.workout_id is not None and outcome.applied:
        state_workout = outcome.state.workouts.get(outcome.workout_id)
        if state_workout is not None:
            workout = queries.workout(session, user, outcome.state.plan_id, outcome.workout_id)
    return CommandResult(
        plan_id=outcome.state.plan_id,
        version=outcome.state.version if outcome.applied else outcome.state.version - 1,
        applied=outcome.applied,
        warnings=outcome.warnings,
        workout=workout,
    )


@router.get("", summary="All plans of the user (active and history)")
def list_plans(user: UserKey, session: DbSession) -> list[PlanOut]:
    return [queries.plan_out(v) for v in queries.list_plans(session, user)]


@router.get("/active", summary="The active plan", responses=NOT_FOUND)
def active_plan(user: UserKey, session: DbSession) -> PlanOut:
    return queries.plan_out(queries.active_plan_view(session, user))


@router.get("/{plan_id}", summary="One plan", responses=NOT_FOUND)
def get_plan(plan_id: uuid.UUID, user: UserKey, session: DbSession) -> PlanOut:
    return queries.plan_out(queries.get_plan_view(session, user, plan_id))


@router.get(
    "/{plan_id}/calendar",
    summary="Workouts between two dates (a week or a month view), with week totals",
    responses={**NOT_FOUND, **INVALID},
)
def calendar(
    plan_id: uuid.UUID,
    user: UserKey,
    session: DbSession,
    date_from: Annotated[date, Query(alias="from")],
    date_to: Annotated[date, Query(alias="to")],
) -> CalendarOut:
    return queries.calendar(session, user, plan_id, date_from, date_to)


@router.get("/{plan_id}/workouts/{workout_id}", summary="One workout", responses=NOT_FOUND)
def get_workout(
    plan_id: uuid.UUID, workout_id: uuid.UUID, user: UserKey, session: DbSession
) -> WorkoutOut:
    return queries.workout(session, user, plan_id, workout_id)


@router.patch(
    "/{plan_id}/workouts/{workout_id}",
    summary="Edit a future workout (date, distance, pace, type, segments, ...)",
    responses=COMMAND_ERRORS,
)
def edit_workout(
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    body: WorkoutPatch,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
    dry_run: DryRun = False,
) -> CommandResult:
    changes = body.model_dump(exclude={"expected_version"}, exclude_unset=True)
    outcome = plans.edit_workout(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        workout_id=workout_id,
        expected_version=body.expected_version,
        changes=changes,
        correlation_id=correlation,
        dry_run=dry_run,
    )
    return _result(session, user, outcome)


@router.post(
    "/{plan_id}/workouts",
    status_code=status.HTTP_201_CREATED,
    summary="Add a workout on a future date",
    responses=COMMAND_ERRORS,
)
def add_workout(
    plan_id: uuid.UUID,
    body: WorkoutCreate,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
    dry_run: DryRun = False,
) -> CommandResult:
    try:
        spec = WorkoutSpec.model_validate(body.model_dump(exclude={"expected_version"}))
    except ValueError as exc:
        from app.core.errors import ServiceError

        raise ServiceError(422, f"Invalid workout: {exc}", code="invalid_workout") from None
    outcome = plans.add_workout(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        expected_version=body.expected_version,
        spec=spec,
        correlation_id=correlation,
        dry_run=dry_run,
    )
    return _result(session, user, outcome)


@router.delete(
    "/{plan_id}/workouts/{workout_id}",
    summary="Remove a future workout",
    responses=COMMAND_ERRORS,
)
def remove_workout(
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
    expected_version: Annotated[int, Query(ge=1)],
    dry_run: DryRun = False,
) -> CommandResult:
    outcome = plans.remove_workout(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        workout_id=workout_id,
        expected_version=expected_version,
        correlation_id=correlation,
        dry_run=dry_run,
    )
    return _result(session, user, outcome)


@router.post(
    "/{plan_id}/workouts/{workout_id}/complete",
    summary="Mark a workout (today or earlier) as completed manually",
    responses=COMMAND_ERRORS,
)
def complete_workout(
    plan_id: uuid.UUID,
    workout_id: uuid.UUID,
    body: CompleteWorkout,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> CommandResult:
    outcome = plans.complete_workout(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        workout_id=workout_id,
        expected_version=body.expected_version,
        note=body.note,
        correlation_id=correlation,
    )
    return _result(session, user, outcome)


@router.post(
    "/{plan_id}/archive", summary="End the plan (history is kept)", responses=COMMAND_ERRORS
)
def archive_plan(
    plan_id: uuid.UUID,
    body: VersionedCommand,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> CommandResult:
    outcome = plans.archive_plan(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        expected_version=body.expected_version,
        correlation_id=correlation,
    )
    return _result(session, user, outcome)


@router.get("/{plan_id}/versions", summary="Version history, newest first", responses=NOT_FOUND)
def list_versions(plan_id: uuid.UUID, user: UserKey, session: DbSession) -> list[VersionOut]:
    return queries.versions(session, user, plan_id)


@router.get(
    "/{plan_id}/versions/{version}",
    summary="The plan as it was at a version, with the changes from the version before",
    responses=NOT_FOUND,
)
def get_version(
    plan_id: uuid.UUID, version: int, user: UserKey, session: DbSession
) -> VersionStateOut:
    return queries.version_state(session, user, plan_id, version)


@router.get(
    "/{plan_id}/compare",
    summary="Compare the schedules of two versions",
    responses=NOT_FOUND,
)
def compare_versions(
    plan_id: uuid.UUID,
    user: UserKey,
    session: DbSession,
    from_version: Annotated[int, Query(alias="from", ge=1)],
    to_version: Annotated[int, Query(alias="to", ge=1)],
) -> CompareOut:
    return queries.compare(session, user, plan_id, from_version, to_version)


@router.post(
    "/{plan_id}/restore",
    summary="Restore an earlier version's future schedule as a new version",
    responses=COMMAND_ERRORS,
)
def restore_version(
    plan_id: uuid.UUID,
    body: RestoreRequest,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
    dry_run: DryRun = False,
) -> CommandResult:
    outcome = plans.restore(
        session,
        settings,
        user_key=user,
        plan_id=plan_id,
        version=body.version,
        expected_version=body.expected_version,
        correlation_id=correlation,
        dry_run=dry_run,
    )
    return _result(session, user, outcome)
