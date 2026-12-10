"""Training Plan Service persistence models (training_db only).

`user_key` is the stable identity from the verified access token: "<tenant id>:<object id>".

Write model:
- race_goals, generation_jobs, plan_drafts: ordinary tables (not event sourced: a draft is
  not yet a plan).
- plan_events: the append-only event store. It is the only source of truth for accepted plans.
  UPDATE and DELETE are rejected by a database trigger.
- outbox_events: Kafka publication records, kept separate from the event store.
- activity_facts / activity_matches / match_decisions: activities learned from Kafka and the
  matching decisions about them.
- processed_messages / failed_messages: idempotent consumption and failed-message records.

Read model (CQRS projections, rebuildable from plan_events at any time):
- plan_view, workout_view, plan_version_view.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

ACTIVE_JOB_STATUSES = ("queued", "running", "validating", "retry_pending")
JOB_STATUSES = (*ACTIVE_JOB_STATUSES, "completed", "failed", "cancelled")


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class SchemaInfo(Base):
    """Created by migration 0001 (Milestone 1)."""

    __tablename__ = "schema_info"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    service_name: Mapped[str] = mapped_column(String(64), nullable=False)
    initialized_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


def _now_column() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class RaceGoal(Base):
    __tablename__ = "race_goals"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'completed', 'archived')", name="status_valid"),
        CheckConstraint("distance_m > 0", name="distance_positive"),
        CheckConstraint("target_time_s > 0", name="target_positive"),
        # One active race goal per user (initial version of the product).
        Index(
            "uq_race_goals_one_active",
            "user_key",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_race_goals_user", "user_key", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    name: Mapped[str | None] = mapped_column(String(120))
    distance: Mapped[str] = mapped_column(String(16), nullable=False)
    distance_m: Mapped[float] = mapped_column(Float, nullable=False)
    race_date: Mapped[date] = mapped_column(Date, nullable=False)
    target_time_s: Mapped[int] = mapped_column(Integer, nullable=False)
    experience_override: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = _now_column()
    updated_at: Mapped[datetime] = _now_column()


class GenerationJob(Base):
    """A durable plan-generation job, run by the worker. Holds the input snapshot."""

    __tablename__ = "generation_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in JOB_STATUSES) + ")", name="status_valid"
        ),
        UniqueConstraint("user_key", "idempotency_key", name="uq_generation_jobs_idempotency"),
        # One unfinished generation per user.
        Index(
            "uq_generation_jobs_one_active",
            "user_key",
            unique=True,
            postgresql_where=text(
                "status IN (" + ", ".join(f"'{s}'" for s in ACTIVE_JOB_STATUSES) + ")"
            ),
        ),
        Index(
            "ix_generation_jobs_due",
            "next_attempt_at",
            postgresql_where=text("status IN ('queued', 'retry_pending')"),
        ),
        Index("ix_generation_jobs_user", "user_key", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    race_goal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("race_goals.id"), nullable=False
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    # The validated training context the job runs with (race, preferences, history summary).
    input_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # One entry per LLM call: provider, model, outcome, duration, token usage, issue summary.
    attempt_log: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    next_attempt_at: Mapped[datetime] = _now_column()
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    provider: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(1000))
    error_details: Mapped[list | None] = mapped_column(JSONB)
    draft_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = _now_column()
    updated_at: Mapped[datetime] = _now_column()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlanDraft(Base):
    """A validated, generated plan waiting for the user's decision. Not yet a plan."""

    __tablename__ = "plan_drafts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'accepted', 'discarded', 'stale')", name="status_valid"
        ),
        Index("ix_plan_drafts_user", "user_key", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    job_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("generation_jobs.id"), nullable=False
    )
    race_goal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("race_goals.id"), nullable=False
    )
    # race_goals.updated_at when the job was queued: a later change makes the draft stale.
    race_goal_updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)  # PlanContent
    race: Mapped[dict] = mapped_column(JSONB, nullable=False)  # RaceSnapshot
    warnings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # set when accepted
    created_at: Mapped[datetime] = _now_column()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlanEvent(Base):
    """Append-only event store. (aggregate_id, aggregate_version) is unique: optimistic
    concurrency. A trigger (migration 0002) rejects UPDATE and DELETE."""

    __tablename__ = "plan_events"
    __table_args__ = (
        UniqueConstraint("aggregate_id", "aggregate_version", name="uq_plan_events_version"),
        CheckConstraint("aggregate_version >= 1", name="version_positive"),
        Index("ix_plan_events_user", "user_key", "aggregate_id"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(32), nullable=False)
    aggregate_version: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    causation_id: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)


class OutboxEvent(Base):
    """Kafka publication records (transactional outbox), separate from the event store."""

    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'published')", name="status_valid"),
        Index(
            "ix_outbox_events_pending",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_outbox_events_user_pending",
            "user_key",
            "sequence",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)  # = envelope event_id
    sequence: Mapped[int] = mapped_column(BigInteger, Identity(always=True), nullable=False)
    topic: Mapped[str] = mapped_column(String(100), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(128), nullable=False)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    envelope: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = _now_column()
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = _now_column()
    last_error: Mapped[str | None] = mapped_column(String(1000))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ------------------------------------------------------------------------------ projections
class PlanView(Base):
    __tablename__ = "plan_view"
    __table_args__ = (
        Index(
            "uq_plan_view_one_active",
            "user_key",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("ix_plan_view_user", "user_key", "created_at"),
    )

    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    race_goal_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    race: Mapped[dict] = mapped_column(JSONB, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    weeks: Mapped[list] = mapped_column(JSONB, nullable=False)
    constraints: Mapped[dict] = mapped_column(JSONB, nullable=False)
    generated_by: Mapped[dict] = mapped_column(JSONB, nullable=False)
    workout_count: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_count: Mapped[int] = mapped_column(Integer, nullable=False)
    planned_distance_m: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkoutView(Base):
    __tablename__ = "workout_view"
    __table_args__ = (
        Index("ix_workout_view_plan_date", "plan_id", "date"),
        Index("ix_workout_view_user_date", "user_key", "date"),
    )

    workout_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    week_number: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)  # the full Workout
    distance_m: Mapped[float | None] = mapped_column(Float)
    matched_activity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    last_changed_version: Mapped[int] = mapped_column(Integer, nullable=False)


class PlanVersionView(Base):
    __tablename__ = "plan_version_view"

    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    changed_workout_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)


# ----------------------------------------------------------------------- activity matching
class ActivityFact(Base):
    """What the service knows about an activity, from runcloud.activities events."""

    __tablename__ = "activity_facts"
    __table_args__ = (Index("ix_activity_facts_user_date", "user_key", "local_date"),)

    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    distance_m: Mapped[float] = mapped_column(Float, nullable=False)
    duration_s: Mapped[float | None] = mapped_column(Float)
    average_pace_s_per_km: Mapped[float | None] = mapped_column(Float)
    average_heart_rate: Mapped[int | None] = mapped_column(Integer)
    deleted: Mapped[bool] = mapped_column(nullable=False, default=False)
    # occurred_at of the last applied event: older (out-of-order) events are ignored.
    source_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = _now_column()


class ActivityMatch(Base):
    """Current matching state of one activity."""

    __tablename__ = "activity_matches"
    __table_args__ = (
        CheckConstraint(
            "status IN ('matched', 'suggested', 'unmatched', 'dismissed')", name="status_valid"
        ),
        Index("ix_activity_matches_user", "user_key", "status"),
        Index(
            "uq_activity_matches_workout",
            "workout_id",
            unique=True,
            postgresql_where=text("status = 'matched'"),
        ),
    )

    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    workout_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    candidate_workout_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[datetime] = _now_column()


class MatchDecision(Base):
    """Append-only record of every matching decision (automatic or by the user)."""

    __tablename__ = "match_decisions"
    __table_args__ = (Index("ix_match_decisions_activity", "activity_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    activity_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    workout_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_by: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = _now_column()


# ----------------------------------------------------------------------- Kafka consumption
class AppliedProposal(Base):
    """AI Coach proposals already applied: makes applying idempotent per proposal id."""

    __tablename__ = "applied_proposals"

    proposal_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    user_key: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    plan_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    base_version: Mapped[int] = mapped_column(Integer, nullable=False)
    applied_version: Mapped[int] = mapped_column(Integer, nullable=False)
    applied_at: Mapped[datetime] = _now_column()


class ProcessedMessage(Base):
    __tablename__ = "processed_messages"

    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    topic: Mapped[str] = mapped_column(String(100), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    processed_at: Mapped[datetime] = _now_column()


class FailedMessage(Base):
    __tablename__ = "failed_messages"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    topic: Mapped[str] = mapped_column(String(100), nullable=False)
    partition: Mapped[int] = mapped_column(Integer, nullable=False)
    offset: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_id: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str] = mapped_column(String(1000), nullable=False)
    raw: Mapped[str] = mapped_column(Text, nullable=False)  # truncated message value
    failed_at: Mapped[datetime] = _now_column()
