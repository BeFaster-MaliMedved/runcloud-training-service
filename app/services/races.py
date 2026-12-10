"""Race goals: one active goal per user; history stays accessible."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ServiceError
from app.db.models import RaceGoal as RaceGoalRow
from app.domain.plan import RaceSnapshot
from app.domain.races import (
    DISTANCE_METRES,
    RaceCreate,
    RaceDistance,
    RaceGoal,
    RaceStatus,
    RaceUpdate,
    check_target,
)


def to_api(row: RaceGoalRow) -> RaceGoal:
    return RaceGoal(
        id=row.id,
        name=row.name,
        distance=RaceDistance(row.distance),
        distance_m=row.distance_m,
        race_date=row.race_date,
        target_time_s=row.target_time_s,
        target_pace_s_per_km=round(row.target_time_s / (row.distance_m / 1000), 1),
        experience_override=row.experience_override,
        status=RaceStatus(row.status),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def snapshot(row: RaceGoalRow) -> RaceSnapshot:
    return RaceSnapshot(
        race_goal_id=row.id,
        name=row.name,
        distance_m=row.distance_m,
        race_date=row.race_date,
        target_time_s=row.target_time_s,
    )


def _today_utc() -> date:
    return datetime.now(UTC).date()


def get_owned(session: Session, user_key: str, race_id: uuid.UUID) -> RaceGoalRow:
    row = session.get(RaceGoalRow, race_id)
    if row is None or row.user_key != user_key:  # another user's goal looks like a missing one
        raise ServiceError(404, "Race goal not found.")
    return row


def active(session: Session, user_key: str) -> RaceGoalRow | None:
    return session.scalars(
        select(RaceGoalRow).where(RaceGoalRow.user_key == user_key, RaceGoalRow.status == "active")
    ).first()


def list_races(session: Session, user_key: str) -> list[RaceGoalRow]:
    return list(
        session.scalars(
            select(RaceGoalRow)
            .where(RaceGoalRow.user_key == user_key)
            .order_by(RaceGoalRow.created_at.desc())
        )
    )


def create(session: Session, user_key: str, data: RaceCreate) -> RaceGoalRow:
    # Dates are compared with today in UTC here; generation re-checks with the user's time zone.
    if data.race_date < _today_utc():
        raise ServiceError(422, "The race date is in the past.", code="race_date_in_past")
    session.execute(
        select(RaceGoalRow.id).where(RaceGoalRow.user_key == user_key).with_for_update()
    )
    current = active(session, user_key)
    if current is not None:
        if not data.replace_active:
            raise ServiceError(
                409,
                "You already have an active race goal. Archive it first or set replace_active.",
                code="active_race_exists",
            )
        current.status = "archived"
        current.updated_at = datetime.now(UTC)
        session.flush()
    row = RaceGoalRow(
        user_key=user_key,
        name=data.name,
        distance=data.distance.value,
        distance_m=data.distance_m(),
        race_date=data.race_date,
        target_time_s=data.target_time_s,
        experience_override=data.experience_override.value if data.experience_override else None,
        status="active",
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:  # a concurrent request created one first
        session.rollback()
        raise ServiceError(
            409, "You already have an active race goal.", code="active_race_exists"
        ) from None
    return row


def update(session: Session, user_key: str, race_id: uuid.UUID, data: RaceUpdate) -> RaceGoalRow:
    row = get_owned(session, user_key, race_id)
    if row.status != "active":
        raise ServiceError(409, "Only the active race goal can be changed.", code="race_not_active")
    fields = data.model_fields_set
    if "status" in fields and data.status is not None:
        if data.status == RaceStatus.ACTIVE:
            raise ServiceError(422, "A race goal can only be ended (completed or archived).")
        row.status = data.status.value
    if "name" in fields:
        row.name = data.name
    if "distance" in fields or "custom_distance_m" in fields:
        distance = data.distance or RaceDistance(row.distance)
        if distance == RaceDistance.CUSTOM:
            if data.custom_distance_m is None:
                raise ServiceError(422, "custom_distance_m is required for a custom distance.")
            row.distance_m = float(data.custom_distance_m)
        else:
            if data.custom_distance_m is not None:
                raise ServiceError(422, "custom_distance_m is only allowed for 'custom'.")
            row.distance_m = DISTANCE_METRES[distance]
        row.distance = distance.value
    if "race_date" in fields and data.race_date is not None:
        if data.race_date < _today_utc():
            raise ServiceError(422, "The race date is in the past.", code="race_date_in_past")
        row.race_date = data.race_date
    if "target_time_s" in fields and data.target_time_s is not None:
        row.target_time_s = data.target_time_s
    if "experience_override" in fields:
        row.experience_override = (
            data.experience_override.value if data.experience_override else None
        )
    try:
        check_target(row.distance_m, row.target_time_s)
    except ValueError as exc:
        session.rollback()
        raise ServiceError(422, str(exc), code="implausible_target") from None
    # Any change makes drafts generated for the old values stale.
    row.updated_at = datetime.now(UTC)
    session.commit()
    return row
