"""Activity-to-workout matches. Through Kong: /api/training/v1/matches."""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response, status

from app.api.deps import AppSettings, CorrelationId, DbSession, UserKey
from app.api.plan_schemas import ConfirmMatch, MatchOut
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND
from app.services import matching, queries

router = APIRouter(prefix="/v1/matches", tags=["activity matching"], responses=AUTH_ERRORS)


@router.get("", summary="Matching state of the user's activities (e.g. suggestions to review)")
def list_matches(
    user: UserKey,
    session: DbSession,
    match_status: Annotated[
        Literal["matched", "suggested", "unmatched", "dismissed"] | None, Query(alias="status")
    ] = None,
) -> list[MatchOut]:
    return queries.matches_out(session, matching.list_matches(session, user, match_status))


@router.post(
    "/{activity_id}/confirm",
    summary="Match an activity to a workout of the active plan",
    responses={**NOT_FOUND, **CONFLICT, **INVALID},
)
def confirm_match(
    activity_id: uuid.UUID,
    body: ConfirmMatch,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> list[MatchOut]:
    matching.confirm(
        session,
        settings,
        user_key=user,
        activity_id=activity_id,
        workout_id=body.workout_id,
        correlation_id=correlation,
    )
    return queries.matches_out(
        session, [m for m in [session.get(matching.ActivityMatch, activity_id)] if m]
    )


@router.post(
    "/{activity_id}/reject",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="This activity does not belong to a workout (also undoes a wrong match)",
    responses={**NOT_FOUND, **CONFLICT},
)
def reject_match(
    activity_id: uuid.UUID,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> Response:
    matching.reject(
        session, settings, user_key=user, activity_id=activity_id, correlation_id=correlation
    )
    return Response(status_code=204)
