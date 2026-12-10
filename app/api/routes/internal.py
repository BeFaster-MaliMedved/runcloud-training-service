"""Internal (service-to-service) endpoints for AI Coach plan-change proposals.

Not routed by Kong (it answers 404 for /api/training/internal). Every call needs both the AI
Coach's shared secret (X-Internal-Token) and the user's own validated access token: the plan
owner comes from the token, never from the request body, so the AI Coach cannot act for another
user and a caller with only a user token cannot impersonate the AI Coach.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends

from app.api.deps import AppSettings, CorrelationId, DbSession, UserKey, require_coach_service
from app.api.schemas import ErrorResponse
from app.domain.plan_changes import ApplyRequest, ApplyResult, ProposalRequest, ProposalValidation
from app.services import plan_changes

ERRORS: dict[int | str, dict] = {
    401: {"model": ErrorResponse, "description": "Missing/wrong internal or user token"},
    404: {"model": ErrorResponse, "description": "Plan or proposal not found (or not yours)"},
    409: {"model": ErrorResponse, "description": "stale_proposal or plan_not_active"},
}
router = APIRouter(
    prefix="/internal/v1/proposals",
    tags=["internal"],
    dependencies=[Depends(require_coach_service)],
    responses=ERRORS,
)


@router.post(
    "/validate",
    summary="Validate a proposal and preview the resulting plan (nothing is saved)",
)
def validate_proposal(
    body: ProposalRequest, user: UserKey, session: DbSession, settings: AppSettings
) -> ProposalValidation:
    return plan_changes.validate(session, settings, user_key=user, request=body)


@router.post(
    "/apply",
    summary="Apply an approved proposal (idempotent per proposal id)",
    responses={422: {"model": ErrorResponse, "description": "plan_validation"}},
)
def apply_proposal(
    body: ApplyRequest,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> ApplyResult:
    return plan_changes.apply(
        session, settings, user_key=user, request=body, correlation_id=correlation
    )


@router.get("/{proposal_id}", summary="Application status of a proposal (404: not applied)")
def proposal_status(proposal_id: uuid.UUID, user: UserKey, session: DbSession) -> ApplyResult:
    return plan_changes.application_status(session, user_key=user, proposal_id=proposal_id)
