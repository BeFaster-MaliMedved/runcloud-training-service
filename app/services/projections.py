"""CQRS read model: plan_view, workout_view and plan_version_view.

Projections are updated **synchronously**, in the same transaction as the events they reflect,
so a successful command's response and any later query see the same version (no projection
lag). They are never a source of truth: `rebuild` deletes them and replays the event store.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import PlanEvent, PlanVersionView, PlanView, WorkoutView
from app.domain.events import apply, parse_payload, replay
from app.domain.plan import PlanState, Workout, week_number

TYPE_LABELS = {
    "easy": "easy run",
    "long": "long run",
    "tempo": "tempo run",
    "intervals": "interval session",
    "recovery": "recovery run",
    "rest": "rest day",
    "race": "race",
}


def describe(event_type: str, payload: dict[str, Any]) -> str:
    """A short human-readable change description for the version history."""

    def label(workout: dict[str, Any]) -> str:
        return f"{TYPE_LABELS.get(workout.get('type', ''), 'workout')} on {workout.get('date')}"

    match event_type:
        case "plan.created":
            generated = payload.get("generated_by", {})
            count = len(payload.get("content", {}).get("workouts", []))
            return (
                f"Plan created from a generated draft ({count} workouts, "
                f"{generated.get('provider')} / {generated.get('model')})"
            )
        case "plan.activated":
            return (
                "Plan activated, replacing the previous plan"
                if payload.get("replaced_plan_id")
                else "Plan activated"
            )
        case "plan.archived":
            reason = {"replaced": "replaced by a new plan", "user": "by the user"}.get(
                payload.get("reason", ""), payload.get("reason", "")
            )
            return f"Plan archived ({reason})"
        case "plan.completed":
            return "Race completed: plan finished"
        case "plan.restored":
            return (
                f"Restored the schedule of version {payload.get('restored_from_version')} "
                f"({len(payload.get('restored_workout_ids', []))} future workouts restored, "
                f"{len(payload.get('preserved_workout_ids', []))} completed or past kept)"
            )
        case "plan.proposal_applied":
            count = len(payload.get("operations", []))
            return (
                f"AI Coach proposal applied ({count} change{'s' if count != 1 else ''}), "
                "approved by you"
            )
        case "workout.added":
            return f"Added {label(payload['workout'])}"
        case "workout.updated":
            fields = ", ".join(payload.get("changed_fields", [])) or "details"
            return f"Changed {label(payload['workout'])}: {fields}"
        case "workout.rescheduled":
            return f"Moved a workout from {payload.get('from_date')} to {payload.get('to_date')}"
        case "workout.removed":
            return "Removed a workout"
        case "workout.completed":
            return "Marked a workout as completed"
        case "workout.activity_matched":
            who = "you" if payload.get("decided_by") == "user" else "automatic matching"
            activity = payload.get("activity", {})
            return (
                f"Matched the run of {activity.get('local_date')} "
                f"({(activity.get('distance_m') or 0) / 1000:.1f} km) to a workout ({who})"
            )
        case "workout.activity_unmatched":
            return f"Removed an activity match ({payload.get('reason')})"
    return event_type


def changed_ids(payload: dict[str, Any]) -> list[str]:
    ids = []
    for key in ("workout_id",):
        if payload.get(key):
            ids.append(str(payload[key]))
    if isinstance(payload.get("workout"), dict):
        ids.append(str(payload["workout"]["id"]))
    ids.extend(str(w["id"]) for w in payload.get("upserted", []))
    for key in ("restored_workout_ids", "removed_workout_ids"):
        ids.extend(str(i) for i in payload.get(key, []))
    return ids


def _workout_row(state: PlanState, workout: Workout, version: int) -> dict[str, Any]:
    return {
        "workout_id": workout.id,
        "plan_id": state.plan_id,
        "user_key": state.user_key,
        "date": workout.date,
        "week_number": week_number(state.start_date, workout.date),
        "type": workout.type.value,
        "status": workout.status.value,
        "data": workout.model_dump(mode="json"),
        "distance_m": workout.distance_m,
        "matched_activity_id": workout.completion.activity_id if workout.completion else None,
        "last_changed_version": version,
    }


def project(session: Session, state: PlanState, events: list[PlanEvent]) -> None:
    """Bring the projections of one plan in line with `state` (after `events`)."""
    plan = session.get(PlanView, state.plan_id)
    values = {
        "user_key": state.user_key,
        "race_goal_id": state.race.race_goal_id,
        "status": state.status.value,
        "version": state.version,
        "start_date": state.start_date,
        "end_date": state.end_date,
        "time_zone": state.time_zone,
        "race": state.race.model_dump(mode="json"),
        "summary": state.summary,
        "weeks": [w.model_dump(mode="json") for w in state.weeks],
        "constraints": state.constraints.model_dump(mode="json"),
        "generated_by": state.generated_by.model_dump(mode="json"),
        "workout_count": sum(1 for w in state.workouts.values() if w.is_run),
        "completed_count": sum(1 for w in state.workouts.values() if w.is_completed),
        "planned_distance_m": sum(w.distance_m or 0 for w in state.workouts.values()),
        "created_at": state.created_at,
        "updated_at": state.updated_at,
    }
    if plan is None:
        session.add(PlanView(plan_id=state.plan_id, **values))
    else:
        for key, value in values.items():
            setattr(plan, key, value)
    # The partial unique index allows one active plan per user; flush status changes in order.
    session.flush()

    existing = {
        row.workout_id: row
        for row in session.scalars(select(WorkoutView).where(WorkoutView.plan_id == state.plan_id))
    }
    for workout in state.workouts.values():
        row = existing.pop(workout.id, None)
        new = _workout_row(state, workout, state.version)
        if row is None:
            session.add(WorkoutView(**new))
        elif row.data != new["data"]:
            for key, value in new.items():
                setattr(row, key, value)
    for row in existing.values():
        session.delete(row)

    for event in events:
        session.add(
            PlanVersionView(
                plan_id=event.aggregate_id,
                version=event.aggregate_version,
                user_key=event.user_key,
                event_id=event.event_id,
                event_type=event.event_type,
                occurred_at=event.occurred_at,
                description=describe(event.event_type, event.payload)[:500],
                changed_workout_ids=changed_ids(event.payload),
            )
        )
    session.flush()


def rebuild(session: Session, plan_id: uuid.UUID | None = None) -> int:
    """Delete and rebuild projections from the event store. Returns the number of plans.

    Each plan is replayed event by event, projecting after every event exactly as command
    processing does, so a rebuilt read model is identical to the incrementally built one.
    Plans whose final state is not active are written first, so the one-active-plan index is
    never violated by an intermediate state.
    """
    from app.services.eventstore import recorded

    for model in (PlanVersionView, WorkoutView, PlanView):
        query = delete(model)
        if plan_id is not None:
            query = query.where(model.plan_id == plan_id)
        session.execute(query)
    session.flush()

    ids_query = select(PlanEvent.aggregate_id).distinct()
    if plan_id is not None:
        ids_query = ids_query.where(PlanEvent.aggregate_id == plan_id)
    streams = []
    for aggregate_id in session.scalars(ids_query):
        rows = list(
            session.scalars(
                select(PlanEvent)
                .where(PlanEvent.aggregate_id == aggregate_id)
                .order_by(PlanEvent.aggregate_version)
            )
        )
        final = replay([recorded(r) for r in rows])
        streams.append((final.status.value == "active", rows))
    streams.sort(key=lambda item: item[0])
    for _active, rows in streams:
        state: PlanState | None = None
        for row in rows:
            event = recorded(row)
            state = apply(
                state,
                aggregate_id=event.aggregate_id,
                user_key=event.user_key,
                version=event.version,
                event_type=event.event_type,
                payload=parse_payload(event.event_type, event.schema_version, event.payload),
                occurred_at=event.occurred_at,
            )
            project(session, state, [row])
    return len(streams)
