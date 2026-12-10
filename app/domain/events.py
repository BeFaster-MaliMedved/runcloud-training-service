"""Plan domain events and deterministic replay.

An accepted plan is an event-sourced aggregate (aggregate type "training_plan"). Its state is
*only* ever obtained by folding its events with `apply`, both in normal command processing and
in replay, so the two cannot disagree.

Event types (schema_version 1). Every event adds one aggregate version:

| type                        | payload                                                        |
|-----------------------------|----------------------------------------------------------------|
| plan.created                | race, content (dates, constraints, weeks, workouts), generated_by |
| plan.activated              | replaced_plan_id                                               |
| plan.archived               | reason, replaced_by_plan_id                                    |
| plan.completed              | race_workout_id                                                |
| plan.restored               | restored_from_version, workouts (complete resulting set), counts |
| workout.added               | workout                                                        |
| workout.updated             | workout (new state), changed_fields, previous_date             |
| workout.rescheduled         | workout_id, from_date, to_date                                 |
| workout.removed             | workout_id                                                     |
| workout.completed           | workout_id, completion (manual)                                |
| workout.activity_matched    | workout_id, activity_id, decided_by, completion, activity      |
| workout.activity_unmatched  | workout_id, activity_id, decided_by, reason                    |
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from app.domain.plan import (
    Completion,
    GeneratedBy,
    PlanContent,
    PlanState,
    PlanStatus,
    RaceSnapshot,
    Workout,
    WorkoutStatus,
)

AGGREGATE_TYPE = "training_plan"
SCHEMA_VERSION = 1


class InvalidEvent(Exception):
    """An event that cannot be applied (unknown type, bad payload, wrong sequence)."""


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlanCreated(_Payload):
    race: RaceSnapshot
    content: PlanContent
    generated_by: GeneratedBy


class PlanActivated(_Payload):
    replaced_plan_id: uuid.UUID | None = None


class PlanArchived(_Payload):
    reason: Literal["replaced", "user", "race_goal_ended"]
    replaced_by_plan_id: uuid.UUID | None = None


class PlanCompleted(_Payload):
    race_workout_id: uuid.UUID


class PlanRestored(_Payload):
    restored_from_version: int
    workouts: tuple[Workout, ...]
    preserved_workout_ids: tuple[uuid.UUID, ...] = ()
    restored_workout_ids: tuple[uuid.UUID, ...] = ()
    removed_workout_ids: tuple[uuid.UUID, ...] = ()


class PlanProposalApplied(_Payload):
    """An AI Coach proposal the user approved, applied as one change (one new version)."""

    proposal_id: uuid.UUID
    origin: Literal["ai_coach"] = "ai_coach"
    conversation_id: uuid.UUID | None = None
    source_message_id: uuid.UUID | None = None
    approved_at: datetime
    previous_version: int
    operations: tuple[dict[str, Any], ...]
    upserted: tuple[Workout, ...] = ()
    removed_workout_ids: tuple[uuid.UUID, ...] = ()


class WorkoutAdded(_Payload):
    workout: Workout


class WorkoutUpdated(_Payload):
    workout: Workout
    changed_fields: tuple[str, ...]
    previous_date: date


class WorkoutRescheduled(_Payload):
    workout_id: uuid.UUID
    from_date: date
    to_date: date


class WorkoutRemoved(_Payload):
    workout_id: uuid.UUID


class WorkoutCompleted(_Payload):
    workout_id: uuid.UUID
    completion: Completion


class MatchedActivity(_Payload):
    local_date: date
    distance_m: float
    duration_s: float | None = None


class WorkoutActivityMatched(_Payload):
    workout_id: uuid.UUID
    activity_id: uuid.UUID
    decided_by: Literal["auto", "user"]
    completion: Completion
    activity: MatchedActivity


class WorkoutActivityUnmatched(_Payload):
    workout_id: uuid.UUID
    activity_id: uuid.UUID
    decided_by: Literal["auto", "user"]
    reason: str


PAYLOADS: dict[str, type[_Payload]] = {
    "plan.created": PlanCreated,
    "plan.activated": PlanActivated,
    "plan.archived": PlanArchived,
    "plan.completed": PlanCompleted,
    "plan.restored": PlanRestored,
    "plan.proposal_applied": PlanProposalApplied,
    "workout.added": WorkoutAdded,
    "workout.updated": WorkoutUpdated,
    "workout.rescheduled": WorkoutRescheduled,
    "workout.removed": WorkoutRemoved,
    "workout.completed": WorkoutCompleted,
    "workout.activity_matched": WorkoutActivityMatched,
    "workout.activity_unmatched": WorkoutActivityUnmatched,
}


@dataclass(frozen=True)
class NewEvent:
    """An event a command wants to append (not yet stored)."""

    event_type: str
    payload: _Payload

    def payload_json(self) -> dict[str, Any]:
        return self.payload.model_dump(mode="json")


@dataclass(frozen=True)
class RecordedEvent:
    """An event as read back from the store (or about to be written)."""

    event_id: uuid.UUID
    aggregate_id: uuid.UUID
    version: int
    event_type: str
    schema_version: int
    user_key: str
    occurred_at: datetime
    payload: dict[str, Any]


def parse_payload(event_type: str, schema_version: int, payload: dict[str, Any]) -> _Payload:
    model = PAYLOADS.get(event_type)
    if model is None:
        raise InvalidEvent(f"Unknown event type '{event_type}'.")
    if schema_version != SCHEMA_VERSION:
        raise InvalidEvent(f"Unsupported schema version {schema_version} for {event_type}.")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise InvalidEvent(f"Invalid {event_type} payload: {exc.errors()[:3]}") from None


def _require(state: PlanState | None, event_type: str) -> PlanState:
    if state is None:
        raise InvalidEvent(f"{event_type} cannot be the first event of a plan.")
    return state


def _workout(state: PlanState, workout_id: uuid.UUID, event_type: str) -> Workout:
    workout = state.workouts.get(workout_id)
    if workout is None:
        raise InvalidEvent(f"{event_type}: workout {workout_id} is not in the plan.")
    return workout


def apply(
    state: PlanState | None,
    *,
    aggregate_id: uuid.UUID,
    user_key: str,
    version: int,
    event_type: str,
    payload: _Payload,
    occurred_at: datetime,
) -> PlanState:
    """Pure state transition. Raises InvalidEvent if the event does not fit the state."""
    expected = 1 if state is None else state.version + 1
    if version != expected:
        raise InvalidEvent(f"Version {version} does not follow {expected - 1}.")

    if isinstance(payload, PlanCreated):
        if state is not None:
            raise InvalidEvent("plan.created can only be the first event.")
        content = payload.content
        return PlanState(
            plan_id=aggregate_id,
            user_key=user_key,
            version=version,
            status=PlanStatus.DRAFT,
            race=payload.race,
            start_date=content.start_date,
            end_date=content.end_date,
            time_zone=content.time_zone,
            summary=content.summary,
            constraints=content.constraints,
            weeks=content.weeks,
            workouts={w.id: w for w in content.workouts},
            generated_by=payload.generated_by,
            created_at=occurred_at,
            updated_at=occurred_at,
        )

    current = _require(state, event_type)
    if current.user_key != user_key:
        raise InvalidEvent("Event user does not match the plan owner.")
    workouts = dict(current.workouts)
    status = current.status
    changes: dict[str, Any] = {}

    if isinstance(payload, PlanActivated):
        if status != PlanStatus.DRAFT:
            raise InvalidEvent(f"Cannot activate a plan that is {status.value}.")
        status = PlanStatus.ACTIVE
    elif isinstance(payload, PlanArchived):
        if status == PlanStatus.ARCHIVED:
            raise InvalidEvent("The plan is already archived.")
        status = PlanStatus.ARCHIVED
    elif isinstance(payload, PlanCompleted):
        status = PlanStatus.COMPLETED
    elif isinstance(payload, PlanRestored):
        workouts = {w.id: w for w in payload.workouts}
    elif isinstance(payload, PlanProposalApplied):
        if status != PlanStatus.ACTIVE:
            raise InvalidEvent("Proposals can only be applied to the active plan.")
        for workout_id in payload.removed_workout_ids:
            _workout(current, workout_id, event_type)
            del workouts[workout_id]
        for workout in payload.upserted:
            workouts[workout.id] = workout
    elif isinstance(payload, WorkoutAdded):
        if payload.workout.id in workouts:
            raise InvalidEvent(f"workout.added: workout {payload.workout.id} already exists.")
        workouts[payload.workout.id] = payload.workout
    elif isinstance(payload, WorkoutUpdated):
        _workout(current, payload.workout.id, event_type)
        workouts[payload.workout.id] = payload.workout
    elif isinstance(payload, WorkoutRescheduled):
        workout = _workout(current, payload.workout_id, event_type)
        workouts[workout.id] = workout.model_copy(update={"date": payload.to_date})
    elif isinstance(payload, WorkoutRemoved):
        _workout(current, payload.workout_id, event_type)
        del workouts[payload.workout_id]
    elif isinstance(payload, WorkoutCompleted | WorkoutActivityMatched):
        workout = _workout(current, payload.workout_id, event_type)
        workouts[workout.id] = workout.model_copy(
            update={"status": WorkoutStatus.COMPLETED, "completion": payload.completion}
        )
    elif isinstance(payload, WorkoutActivityUnmatched):
        workout = _workout(current, payload.workout_id, event_type)
        if workout.completion is None or workout.completion.activity_id != payload.activity_id:
            raise InvalidEvent("workout.activity_unmatched: that activity is not matched.")
        workouts[workout.id] = workout.model_copy(
            update={"status": WorkoutStatus.PLANNED, "completion": None}
        )
    else:  # pragma: no cover - PAYLOADS and this function are kept in sync by tests
        raise InvalidEvent(f"No handler for {event_type}.")

    changes.update(version=version, status=status, workouts=workouts, updated_at=occurred_at)
    return current.model_copy(update=changes)


def replay(events: list[RecordedEvent]) -> PlanState:
    """Rebuild a plan's state from its stored events (deterministic, no side effects)."""
    if not events:
        raise InvalidEvent("A plan needs at least one event.")
    state: PlanState | None = None
    for event in events:
        state = apply(
            state,
            aggregate_id=event.aggregate_id,
            user_key=event.user_key,
            version=event.version,
            event_type=event.event_type,
            payload=parse_payload(event.event_type, event.schema_version, event.payload),
            occurred_at=event.occurred_at,
        )
    assert state is not None
    return state
