"""Plan generation jobs and drafts. Through Kong: /api/training/v1/plans/..."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response, status
from fastapi.responses import JSONResponse

from app.api.deps import AppSettings, BearerToken, Clients, CorrelationId, DbSession, UserKey
from app.api.plan_schemas import AcceptDraft, AcceptResult, DraftOut, GenerationJobOut
from app.api.schemas import AUTH_ERRORS, CONFLICT, INVALID, NOT_FOUND, ErrorResponse
from app.services import generation, plans, queries

router = APIRouter(prefix="/v1/plans", tags=["plan generation"], responses=AUTH_ERRORS)


@router.post(
    "/generate",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start AI plan generation (asynchronous: poll the job)",
    responses={
        200: {"model": GenerationJobOut, "description": "Same Idempotency-Key: existing job"},
        **CONFLICT,
        **INVALID,
        429: {"model": ErrorResponse, "description": "Generation limit reached"},
        502: {"model": ErrorResponse, "description": "User or Activity Service error"},
    },
)
def generate(
    body: generation.GenerateRequest,
    user: UserKey,
    token: BearerToken,
    session: DbSession,
    settings: AppSettings,
    clients: Clients,
    correlation: CorrelationId,
    idempotency_key: Annotated[
        str | None,
        Header(max_length=128, description="Repeat-safe key: the same key returns the same job."),
    ] = None,
) -> GenerationJobOut:
    job, created = generation.request_generation(
        session,
        settings,
        clients,
        user_key=user,
        token=token,
        body=body,
        idempotency_key=idempotency_key,
        correlation_id=correlation,
    )
    out = queries.job_out(job)
    if not created:
        return JSONResponse(status_code=200, content=out.model_dump(mode="json"))  # type: ignore[return-value]
    return out


@router.get("/jobs", summary="The user's recent generation jobs")
def list_jobs(user: UserKey, session: DbSession) -> list[GenerationJobOut]:
    return [queries.job_out(job) for job in queries.list_jobs(session, user)]


@router.get("/jobs/{job_id}", summary="Generation status", responses=NOT_FOUND)
def get_job(job_id: uuid.UUID, user: UserKey, session: DbSession) -> GenerationJobOut:
    return queries.job_out(generation.get_job(session, user, job_id))


@router.delete(
    "/jobs/{job_id}",
    summary="Cancel a queued or running generation",
    responses={**NOT_FOUND, **CONFLICT},
)
def cancel_job(job_id: uuid.UUID, user: UserKey, session: DbSession) -> GenerationJobOut:
    return queries.job_out(generation.cancel(session, user, job_id))


@router.get("/drafts", summary="The user's drafts, newest first")
def list_drafts(
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    draft_status: Annotated[str | None, Query(alias="status")] = None,
) -> list[DraftOut]:
    return [
        queries.draft_out(session, settings, d)
        for d in queries.list_drafts(session, user, draft_status)
    ]


@router.get("/drafts/{draft_id}", summary="Preview a generated draft", responses=NOT_FOUND)
def get_draft(
    draft_id: uuid.UUID, user: UserKey, session: DbSession, settings: AppSettings
) -> DraftOut:
    return queries.draft_out(session, settings, plans.get_draft(session, user, draft_id))


@router.post(
    "/drafts/{draft_id}/accept",
    status_code=status.HTTP_201_CREATED,
    summary="Accept a draft: it becomes the active plan (atomic, idempotent)",
    responses={
        200: {"model": AcceptResult, "description": "Already accepted: the same plan"},
        **NOT_FOUND,
        **CONFLICT,
    },
)
def accept_draft(
    draft_id: uuid.UUID,
    body: AcceptDraft,
    user: UserKey,
    session: DbSession,
    settings: AppSettings,
    correlation: CorrelationId,
) -> AcceptResult:
    state, created = plans.accept_draft(
        session,
        settings,
        user_key=user,
        draft_id=draft_id,
        replace_active=body.replace_active_plan,
        correlation_id=correlation,
    )
    result = AcceptResult(plan_id=state.plan_id, version=state.version, created=created)
    if not created:
        return JSONResponse(status_code=200, content=result.model_dump(mode="json"))  # type: ignore[return-value]
    return result


@router.delete(
    "/drafts/{draft_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Discard a draft",
    responses={**NOT_FOUND, **CONFLICT},
)
def discard_draft(draft_id: uuid.UUID, user: UserKey, session: DbSession) -> Response:
    plans.discard_draft(session, user, draft_id)
    return Response(status_code=204)
