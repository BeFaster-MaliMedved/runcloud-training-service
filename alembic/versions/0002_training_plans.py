"""Milestone 4: race goals, generation jobs, drafts, the plan event store, the outbox,
CQRS projections, activity matching and Kafka consumption records.

The event store (plan_events) is append-only: a trigger rejects UPDATE and DELETE, so history
can never be rewritten, even by a bug.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APPEND_ONLY_FUNCTION = """
CREATE FUNCTION reject_plan_event_changes() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'plan_events is append-only: % is not allowed', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql
"""
APPEND_ONLY_TRIGGER = """
CREATE TRIGGER plan_events_append_only
BEFORE UPDATE OR DELETE ON plan_events
FOR EACH ROW EXECUTE FUNCTION reject_plan_event_changes()
"""


def upgrade() -> None:
    op.create_table(
        "activity_facts",
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("local_date", sa.Date(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("distance_m", sa.Float(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("average_pace_s_per_km", sa.Float(), nullable=True),
        sa.Column("average_heart_rate", sa.Integer(), nullable=True),
        sa.Column("deleted", sa.Boolean(), nullable=False),
        sa.Column("source_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("activity_id", name=op.f("pk_activity_facts")),
    )
    op.create_index(
        "ix_activity_facts_user_date", "activity_facts", ["user_key", "local_date"], unique=False
    )
    op.create_table(
        "activity_matches",
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=True),
        sa.Column("workout_id", sa.Uuid(), nullable=True),
        sa.Column("candidate_workout_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("decided_by", sa.String(length=16), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('matched', 'suggested', 'unmatched', 'dismissed')",
            name=op.f("ck_activity_matches_status_valid"),
        ),
        sa.PrimaryKeyConstraint("activity_id", name=op.f("pk_activity_matches")),
    )
    op.create_index(
        "ix_activity_matches_user", "activity_matches", ["user_key", "status"], unique=False
    )
    op.create_index(
        "uq_activity_matches_workout",
        "activity_matches",
        ["workout_id"],
        unique=True,
        postgresql_where=sa.text("status = 'matched'"),
    )
    op.create_table(
        "failed_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("topic", sa.String(length=100), nullable=False),
        sa.Column("partition", sa.Integer(), nullable=False),
        sa.Column("offset", sa.BigInteger(), nullable=False),
        sa.Column("event_id", sa.String(length=64), nullable=True),
        sa.Column("error", sa.String(length=1000), nullable=False),
        sa.Column("raw", sa.Text(), nullable=False),
        sa.Column(
            "failed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_failed_messages")),
    )
    op.create_table(
        "match_decisions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("workout_id", sa.Uuid(), nullable=True),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("decided_by", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_match_decisions")),
    )
    op.create_index(
        "ix_match_decisions_activity", "match_decisions", ["activity_id", "id"], unique=False
    )
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("topic", sa.String(length=100), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("aggregate_id", sa.String(length=128), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("envelope", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_error", sa.String(length=1000), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'published')", name=op.f("ck_outbox_events_status_valid")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox_events")),
    )
    op.create_index(
        "ix_outbox_events_pending",
        "outbox_events",
        ["next_attempt_at"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_outbox_events_user_pending",
        "outbox_events",
        ["user_key", "sequence"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_table(
        "plan_events",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("sequence", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("aggregate_id", sa.Uuid(), nullable=False),
        sa.Column("aggregate_type", sa.String(length=32), nullable=False),
        sa.Column("aggregate_version", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column("causation_id", sa.String(length=128), nullable=True),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("aggregate_version >= 1", name=op.f("ck_plan_events_version_positive")),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_plan_events")),
        sa.UniqueConstraint("aggregate_id", "aggregate_version", name="uq_plan_events_version"),
    )
    op.create_index(
        "ix_plan_events_user", "plan_events", ["user_key", "aggregate_id"], unique=False
    )
    op.create_table(
        "plan_version_view",
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("changed_workout_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint("plan_id", "version", name=op.f("pk_plan_version_view")),
    )
    op.create_table(
        "plan_view",
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("race_goal_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("time_zone", sa.String(length=64), nullable=False),
        sa.Column("race", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("weeks", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("constraints", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("generated_by", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("workout_count", sa.Integer(), nullable=False),
        sa.Column("completed_count", sa.Integer(), nullable=False),
        sa.Column("planned_distance_m", sa.Float(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("plan_id", name=op.f("pk_plan_view")),
    )
    op.create_index("ix_plan_view_user", "plan_view", ["user_key", "created_at"], unique=False)
    op.create_index(
        "uq_plan_view_one_active",
        "plan_view",
        ["user_key"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "processed_messages",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("topic", sa.String(length=100), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_processed_messages")),
    )
    op.create_table(
        "race_goals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("distance", sa.String(length=16), nullable=False),
        sa.Column("distance_m", sa.Float(), nullable=False),
        sa.Column("race_date", sa.Date(), nullable=False),
        sa.Column("target_time_s", sa.Integer(), nullable=False),
        sa.Column("experience_override", sa.String(length=16), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'completed', 'archived')", name=op.f("ck_race_goals_status_valid")
        ),
        sa.CheckConstraint("distance_m > 0", name=op.f("ck_race_goals_distance_positive")),
        sa.CheckConstraint("target_time_s > 0", name=op.f("ck_race_goals_target_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_race_goals")),
    )
    op.create_index("ix_race_goals_user", "race_goals", ["user_key", "created_at"], unique=False)
    op.create_index(
        "uq_race_goals_one_active",
        "race_goals",
        ["user_key"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_table(
        "workout_view",
        sa.Column("workout_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("week_number", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("distance_m", sa.Float(), nullable=True),
        sa.Column("matched_activity_id", sa.Uuid(), nullable=True),
        sa.Column("last_changed_version", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("workout_id", name=op.f("pk_workout_view")),
    )
    op.create_index("ix_workout_view_plan_date", "workout_view", ["plan_id", "date"], unique=False)
    op.create_index("ix_workout_view_user_date", "workout_view", ["user_key", "date"], unique=False)
    op.create_table(
        "generation_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("race_goal_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("warnings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempt_log", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.Column("error_details", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("draft_id", sa.Uuid(), nullable=True),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'validating', 'retry_pending', 'completed', 'failed', 'cancelled')",  # noqa: E501
            name=op.f("ck_generation_jobs_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["race_goal_id"],
            ["race_goals.id"],
            name=op.f("fk_generation_jobs_race_goal_id_race_goals"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_generation_jobs")),
        sa.UniqueConstraint("user_key", "idempotency_key", name="uq_generation_jobs_idempotency"),
    )
    op.create_index(
        "ix_generation_jobs_due",
        "generation_jobs",
        ["next_attempt_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued', 'retry_pending')"),
    )
    op.create_index(
        "ix_generation_jobs_user", "generation_jobs", ["user_key", "created_at"], unique=False
    )
    op.create_index(
        "uq_generation_jobs_one_active",
        "generation_jobs",
        ["user_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running', 'validating', 'retry_pending')"),
    )
    op.create_table(
        "plan_drafts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("race_goal_id", sa.Uuid(), nullable=False),
        sa.Column("race_goal_updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("race", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("warnings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'discarded', 'stale')",
            name=op.f("ck_plan_drafts_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["generation_jobs.id"], name=op.f("fk_plan_drafts_job_id_generation_jobs")
        ),
        sa.ForeignKeyConstraint(
            ["race_goal_id"], ["race_goals.id"], name=op.f("fk_plan_drafts_race_goal_id_race_goals")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_plan_drafts")),
    )
    op.create_index("ix_plan_drafts_user", "plan_drafts", ["user_key", "created_at"], unique=False)
    op.execute(APPEND_ONLY_FUNCTION)
    op.execute(APPEND_ONLY_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS plan_events_append_only ON plan_events")
    op.execute("DROP FUNCTION IF EXISTS reject_plan_event_changes()")
    op.drop_index("ix_plan_drafts_user", table_name="plan_drafts")
    op.drop_table("plan_drafts")
    op.drop_index(
        "uq_generation_jobs_one_active",
        table_name="generation_jobs",
        postgresql_where=sa.text("status IN ('queued', 'running', 'validating', 'retry_pending')"),
    )
    op.drop_index("ix_generation_jobs_user", table_name="generation_jobs")
    op.drop_index(
        "ix_generation_jobs_due",
        table_name="generation_jobs",
        postgresql_where=sa.text("status IN ('queued', 'retry_pending')"),
    )
    op.drop_table("generation_jobs")
    op.drop_index("ix_workout_view_user_date", table_name="workout_view")
    op.drop_index("ix_workout_view_plan_date", table_name="workout_view")
    op.drop_table("workout_view")
    op.drop_index(
        "uq_race_goals_one_active",
        table_name="race_goals",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index("ix_race_goals_user", table_name="race_goals")
    op.drop_table("race_goals")
    op.drop_table("processed_messages")
    op.drop_index(
        "uq_plan_view_one_active",
        table_name="plan_view",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index("ix_plan_view_user", table_name="plan_view")
    op.drop_table("plan_view")
    op.drop_table("plan_version_view")
    op.drop_index("ix_plan_events_user", table_name="plan_events")
    op.drop_table("plan_events")
    op.drop_index(
        "ix_outbox_events_user_pending",
        table_name="outbox_events",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index(
        "ix_outbox_events_pending",
        table_name="outbox_events",
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_table("outbox_events")
    op.drop_index("ix_match_decisions_activity", table_name="match_decisions")
    op.drop_table("match_decisions")
    op.drop_table("failed_messages")
    op.drop_index(
        "uq_activity_matches_workout",
        table_name="activity_matches",
        postgresql_where=sa.text("status = 'matched'"),
    )
    op.drop_index("ix_activity_matches_user", table_name="activity_matches")
    op.drop_table("activity_matches")
    op.drop_index("ix_activity_facts_user_date", table_name="activity_facts")
    op.drop_table("activity_facts")
