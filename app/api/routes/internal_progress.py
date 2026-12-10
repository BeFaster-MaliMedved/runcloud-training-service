"""Internal read-only plan snapshots for the Progress Service (Milestone 6).

The Progress Service keeps analytics projections built from Kafka events. To recover them
(Kafka retention is limited, a projection may be lost or corrupted) it re-fetches the
authoritative state here: every plan of a user, replayed from the event store, with its workouts,
completion and matching state and the times it became active and ended.

Not routed by Kong (404 for /api/training/internal). Authenticated with the Progress Service's
own secret (X-Internal-Token = INTERNAL_PROGRESS_TOKEN); read-only; bounded responses.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import DbSession, require_progress_service
from app.api.schemas import ErrorResponse
from app.db.models import PlanEvent, PlanView
from app.services import eventstore

MAX_PLANS = 200
router = APIRouter(
    prefix="/internal/v1/progress",
    tags=["internal"],
    dependencies=[Depends(require_progress_service)],
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)


class UserKeyPage(BaseModel):
    user_keys: list[str]
    next_after: str | None = Field(description="Pass as `after` for the next page; null = done.")


class CompletionSnapshot(BaseModel):
    source: str
    completed_at: datetime
    activity_id: str | None


class WorkoutSnapshot(BaseModel):
    workout_id: str
    date: date
    type: str
    title: str
    distance_m: float | None
    duration_s: int | None
    status: str
    completion: CompletionSnapshot | None


class PlanSnapshot(BaseModel):
    plan_id: str
    version: int
    status: str
    time_zone: str
    start_date: date
    end_date: date
    race_date: date
    activated_at: datetime | None
    ended_at: datetime | None = Field(description="When it was archived or completed.")
    updated_at: datetime
    workouts: list[WorkoutSnapshot]


class UserPlans(BaseModel):
    user_key: str
    plans: list[PlanSnapshot]


@router.get("/users", summary="Users that have plans, paginated (for rebuilding all users)")
def list_users(
    session: DbSession,
    after: Annotated[str | None, Query(max_length=160)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
) -> UserKeyPage:
    query = select(PlanView.user_key).distinct().order_by(PlanView.user_key)
    if after:
        query = query.where(PlanView.user_key > after)
    keys = list(session.scalars(query.limit(limit + 1)))
    more = len(keys) > limit
    keys = keys[:limit]
    return UserKeyPage(user_keys=keys, next_after=keys[-1] if more else None)


@router.get("/plans", summary="Authoritative state of all of one user's plans")
def user_plans(
    session: DbSession, user_key: Annotated[str, Query(min_length=3, max_length=160)]
) -> UserPlans:
    plan_ids = list(
        session.scalars(
            select(PlanView.plan_id)
            .where(PlanView.user_key == user_key)
            .order_by(PlanView.plan_id)
            .limit(MAX_PLANS)
        )
    )
    plans = []
    for plan_id in plan_ids:
        rows = eventstore.load_events(session, plan_id, user_key=user_key)
        if not rows:
            continue
        state = eventstore.replay([eventstore.recorded(row) for row in rows])
        plans.append(_snapshot(state, rows))
    return UserPlans(user_key=user_key, plans=plans)


def _snapshot(state, rows: list[PlanEvent]) -> PlanSnapshot:
    activated = next((r.occurred_at for r in rows if r.event_type == "plan.activated"), None)
    ended = next(
        (r.occurred_at for r in rows if r.event_type in ("plan.archived", "plan.completed")), None
    )
    return PlanSnapshot(
        plan_id=str(state.plan_id),
        version=state.version,
        status=state.status.value,
        time_zone=state.time_zone,
        start_date=state.start_date,
        end_date=state.end_date,
        race_date=state.race.race_date,
        activated_at=activated,
        ended_at=ended,
        updated_at=state.updated_at,
        workouts=[
            WorkoutSnapshot(
                workout_id=str(w.id),
                date=w.date,
                type=w.type.value,
                title=w.title,
                distance_m=w.distance_m,
                duration_s=w.duration_s,
                status=w.status.value,
                completion=None
                if w.completion is None
                else CompletionSnapshot(
                    source=w.completion.source,
                    completed_at=w.completion.completed_at,
                    activity_id=str(w.completion.activity_id) if w.completion.activity_id else None,
                ),
            )
            for w in state.sorted_workouts()
        ],
    )
