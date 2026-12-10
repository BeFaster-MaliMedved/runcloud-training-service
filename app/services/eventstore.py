"""Event store access: load and replay streams, append with optimistic concurrency.

`append` is the single write path for accepted plans. In ONE database transaction it:
1. applies the new events to the current state (the same `apply` that replay uses),
2. inserts them into plan_events with consecutive versions (a unique constraint on
   (aggregate_id, aggregate_version) turns a concurrent writer into a ConcurrencyConflict),
3. writes one outbox row per event for Kafka (separate from the event store),
4. updates the CQRS projections synchronously.
The caller commits.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import SERVICE_NAME, Settings
from app.db.models import OutboxEvent, PlanEvent
from app.domain.events import (
    AGGREGATE_TYPE,
    SCHEMA_VERSION,
    NewEvent,
    RecordedEvent,
    apply,
    replay,
)
from app.domain.plan import PlanState
from app.services import projections

ENVELOPE_VERSION = 1


class ConcurrencyConflict(Exception):
    """Another writer appended to the stream first (expected version is stale)."""

    def __init__(self, expected: int, actual: int | None = None) -> None:
        super().__init__(f"Expected plan version {expected}, but the plan has changed.")
        self.expected = expected
        self.actual = actual


def recorded(row: PlanEvent) -> RecordedEvent:
    return RecordedEvent(
        event_id=row.event_id,
        aggregate_id=row.aggregate_id,
        version=row.aggregate_version,
        event_type=row.event_type,
        schema_version=row.schema_version,
        user_key=row.user_key,
        occurred_at=row.occurred_at,
        payload=row.payload,
    )


def load_events(
    session: Session, plan_id: uuid.UUID, *, user_key: str | None = None, upto: int | None = None
) -> list[PlanEvent]:
    query = select(PlanEvent).where(PlanEvent.aggregate_id == plan_id)
    if user_key is not None:
        query = query.where(PlanEvent.user_key == user_key)
    if upto is not None:
        query = query.where(PlanEvent.aggregate_version <= upto)
    return list(session.scalars(query.order_by(PlanEvent.aggregate_version)))


def load_state(
    session: Session, plan_id: uuid.UUID, *, user_key: str, upto: int | None = None
) -> PlanState | None:
    """The plan's state by replay (None if it does not exist or belongs to another user)."""
    rows = load_events(session, plan_id, user_key=user_key, upto=upto)
    return replay([recorded(row) for row in rows]) if rows else None


def topic_for(settings: Settings, event_type: str) -> str:
    return (
        settings.kafka_workouts_topic
        if event_type.startswith("workout.")
        else settings.kafka_training_plans_topic
    )


def append(
    session: Session,
    settings: Settings,
    state: PlanState | None,
    events: list[NewEvent],
    *,
    plan_id: uuid.UUID,
    user_key: str,
    expected_version: int,
    correlation_id: str,
    causation_id: str | None = None,
) -> PlanState:
    """Append events to a plan stream. Returns the new state. Raises ConcurrencyConflict."""
    current_version = state.version if state is not None else 0
    if current_version != expected_version:
        raise ConcurrencyConflict(expected_version, current_version)
    now = datetime.now(UTC)
    rows: list[PlanEvent] = []
    states: list[PlanState] = []
    new_state = state
    for offset, event in enumerate(events, start=1):
        version = expected_version + offset
        new_state = apply(
            new_state,
            aggregate_id=plan_id,
            user_key=user_key,
            version=version,
            event_type=event.event_type,
            payload=event.payload,
            occurred_at=now,
        )
        row = PlanEvent(
            event_id=uuid.uuid4(),
            aggregate_id=plan_id,
            aggregate_type=AGGREGATE_TYPE,
            aggregate_version=version,
            event_type=event.event_type,
            schema_version=SCHEMA_VERSION,
            user_key=user_key,
            occurred_at=now,
            correlation_id=(correlation_id or "unknown")[:128],
            causation_id=causation_id[:128] if causation_id else None,
            payload=event.payload_json(),
        )
        session.add(row)
        rows.append(row)
        states.append(new_state)
    assert new_state is not None
    try:
        with session.begin_nested():
            session.flush()
    except IntegrityError:
        raise ConcurrencyConflict(expected_version) from None
    for row, row_state in zip(rows, states, strict=True):
        add_outbox(session, settings, row)
        # Projected after every event, exactly like a rebuild replays them.
        projections.project(session, row_state, [row])
    return new_state


def kafka_payload(row: PlanEvent) -> dict[str, Any]:
    """Kafka carries the domain payload plus the plan id. Never prompts or credentials."""
    return {"plan_id": str(row.aggregate_id), "plan_version": row.aggregate_version, **row.payload}


def add_outbox(session: Session, settings: Settings, row: PlanEvent) -> OutboxEvent:
    envelope = {
        "envelope_version": ENVELOPE_VERSION,
        "event_id": str(row.event_id),
        "event_type": row.event_type,
        "schema_version": row.schema_version,
        "occurred_at": row.occurred_at.isoformat(),
        "producer": SERVICE_NAME,
        "correlation_id": row.correlation_id,
        "causation_id": row.causation_id,
        "user_id": row.user_key,
        "aggregate_id": str(row.aggregate_id),
        "payload": kafka_payload(row),
    }
    outbox = OutboxEvent(
        id=row.event_id,
        topic=topic_for(settings, row.event_type),
        event_type=row.event_type,
        aggregate_id=str(row.aggregate_id),
        user_key=row.user_key,
        schema_version=row.schema_version,
        envelope=envelope,
        status="pending",
    )
    session.add(outbox)
    return outbox
