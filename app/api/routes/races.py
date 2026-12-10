"""Race goals. Through Kong: /api/training/v1/races."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, status

from app.api.deps import DbSession, UserKey
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND
from app.core.errors import ServiceError
from app.domain.races import RaceCreate, RaceGoal, RaceUpdate
from app.services import races

router = APIRouter(prefix="/v1/races", tags=["races"], responses=AUTH_ERRORS)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Create a race goal (one active goal per user)",
    responses={**CONFLICT, **INVALID},
)
def create_race(body: RaceCreate, user: UserKey, session: DbSession) -> RaceGoal:
    return races.to_api(races.create(session, user, body))


@router.get("", summary="All race goals of the user, newest first")
def list_races(user: UserKey, session: DbSession) -> list[RaceGoal]:
    return [races.to_api(row) for row in races.list_races(session, user)]


@router.get("/active", summary="The active race goal", responses=NOT_FOUND)
def active_race(user: UserKey, session: DbSession) -> RaceGoal:
    row = races.active(session, user)
    if row is None:
        raise ServiceError(404, "You have no active race goal.", code="no_active_race")
    return races.to_api(row)


@router.get("/{race_id}", summary="One race goal", responses=NOT_FOUND)
def get_race(race_id: uuid.UUID, user: UserKey, session: DbSession) -> RaceGoal:
    return races.to_api(races.get_owned(session, user, race_id))


@router.patch(
    "/{race_id}",
    summary="Change the active race goal (drafts generated before become stale)",
    responses={**NOT_FOUND, **CONFLICT, **INVALID},
)
def update_race(
    race_id: uuid.UUID, body: RaceUpdate, user: UserKey, session: DbSession
) -> RaceGoal:
    return races.to_api(races.update(session, user, race_id, body))
