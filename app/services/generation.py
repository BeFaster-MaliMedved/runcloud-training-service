"""Plan generation: request handling (API) and job execution (worker).

API side: idempotency, rate limits, context collection (User + Activity Service), context
validation, then a durable job row with the input snapshot. The HTTP request never waits for
the LLM.

Worker side: claim with SKIP LOCKED (globally at most LLM_MAX_CONCURRENT running jobs), call
the provider outside any database transaction, parse + validate, repair invalid output a
bounded number of times, then store a draft. Transient provider failures are retried with
exponential backoff; configuration errors and invalid output after the repair attempts fail the
job for good. Every write checks the job's lease token, so a job taken over after a lease
expiry, or cancelled by the user, can never be completed by a stale worker.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import ACTIVE_JOB_STATUSES, GenerationJob, PlanDraft
from app.domain.context import TrainingContext, build_context
from app.domain.issues import Issue
from app.domain.plan import PlanContent
from app.domain.proposal import (
    PROPOSAL_JSON_SCHEMA,
    ProposalError,
    parse_proposal,
    to_plan_content,
)
from app.domain.validation import Rules, validate_plan
from app.providers.base import GenerationRequest, LLMProvider, ProviderError
from app.providers.prompts import initial_messages, repair_messages
from app.services import races as race_service
from app.services.clients import ServiceClients

logger = logging.getLogger(__name__)
CLAIM_LOCK_KEY = 7_303_021  # advisory lock serializing claims (global concurrency bound)
MAX_BACKOFF_SECONDS = 1800


class GenerateRequest(BaseModel):
    race_goal_id: uuid.UUID | None = Field(
        default=None, description="Defaults to the active race goal."
    )
    time_zone: str = Field(
        default="UTC",
        max_length=64,
        description="IANA time zone of the runner (e.g. Europe/Ljubljana): defines 'today'.",
    )


class JobLost(Exception):
    """The job is no longer owned by this worker (lease taken over, cancelled)."""


def local_today(time_zone: str) -> datetime:
    return datetime.now(ZoneInfo(time_zone))


def _request_hash(user_key: str, body: GenerateRequest, race_id: uuid.UUID) -> str:
    raw = json.dumps({"user": user_key, "race": str(race_id), "tz": body.time_zone}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def request_generation(
    session: Session,
    settings: Settings,
    clients: ServiceClients,
    *,
    user_key: str,
    token: str,
    body: GenerateRequest,
    idempotency_key: str | None,
    correlation_id: str,
) -> tuple[GenerationJob, bool]:
    """Queue a generation job. Returns (job, created). Raises ServiceError (4xx/5xx)."""
    try:
        ZoneInfo(body.time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ServiceError(422, f"Unknown time zone '{body.time_zone}'.") from None

    if body.race_goal_id is not None:
        race = race_service.get_owned(session, user_key, body.race_goal_id)
    else:
        race = race_service.active(session, user_key)
        if race is None:
            raise ServiceError(409, "Create a race goal first.", code="no_active_race")
    request_hash = _request_hash(user_key, body, race.id)

    if idempotency_key:
        existing = session.scalars(
            select(GenerationJob).where(
                GenerationJob.user_key == user_key,
                GenerationJob.idempotency_key == idempotency_key,
            )
        ).first()
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ServiceError(
                    409,
                    "This Idempotency-Key was already used for a different request.",
                    code="idempotency_conflict",
                )
            return existing, False

    if race.status != "active":
        raise ServiceError(409, "Plans can only be generated for the active race goal.")
    running = session.scalars(
        select(GenerationJob).where(
            GenerationJob.user_key == user_key, GenerationJob.status.in_(ACTIVE_JOB_STATUSES)
        )
    ).first()
    if running is not None:
        raise ServiceError(
            409,
            "A plan is already being generated. Wait for it or cancel it.",
            code="generation_in_progress",
        )
    now = datetime.now(UTC)
    recent = session.execute(
        select(func.count(), func.max(GenerationJob.created_at)).where(
            GenerationJob.user_key == user_key,
            GenerationJob.created_at > now - timedelta(days=1),
        )
    ).one()
    if recent[0] >= settings.generation_daily_limit:
        raise ServiceError(
            429,
            f"At most {settings.generation_daily_limit} plan generations per 24 hours.",
            code="generation_limit",
            headers={"Retry-After": "3600"},
        )
    if recent[1] is not None:
        wait = settings.generation_min_interval_seconds - (now - recent[1]).total_seconds()
        if wait > 0:
            raise ServiceError(
                429,
                "Please wait a moment before generating again.",
                code="generation_too_frequent",
                headers={"Retry-After": str(int(wait) + 1)},
            )

    today = local_today(body.time_zone).date()
    preferences = clients.preferences(token)
    unavailability = clients.unavailability(token)
    activities = clients.activities(token, today - timedelta(days=settings.history_days), today)
    context, issues = build_context(
        today=today,
        time_zone=body.time_zone,
        race=race_service.snapshot(race),
        experience_override=race.experience_override,  # type: ignore[arg-type]
        preferences=preferences,
        unavailability=unavailability,
        activities=activities,
        history_days=settings.history_days,
        max_plan_weeks=settings.max_plan_weeks,
    )
    if context is None:
        raise_context_errors(issues)
    assert context is not None

    job = GenerationJob(
        user_key=user_key,
        race_goal_id=race.id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status="queued",
        input_snapshot={
            "context": context.model_dump(mode="json"),
            "race_goal_updated_at": race.updated_at.isoformat(),
        },
        warnings=[issue.model_dump(mode="json") for issue in issues],
        attempt_log=[],
        max_attempts=settings.generation_max_attempts,
        correlation_id=correlation_id[:128],
    )
    session.add(job)
    try:
        session.commit()
    except IntegrityError:  # a concurrent request won the race
        session.rollback()
        if idempotency_key:
            existing = session.scalars(
                select(GenerationJob).where(
                    GenerationJob.user_key == user_key,
                    GenerationJob.idempotency_key == idempotency_key,
                )
            ).first()
            if existing is not None and existing.request_hash == request_hash:
                return existing, False
        raise ServiceError(
            409, "A plan is already being generated.", code="generation_in_progress"
        ) from None
    return job, True


def raise_context_errors(issues: list[Issue]) -> None:
    errors = [i for i in issues if i.severity == "error"]
    raise ServiceError(
        422,
        "The plan cannot be generated with the current settings: "
        + " ".join(e.message for e in errors),
        code="context_invalid",
        details=[i.model_dump(mode="json") for i in issues],
    )


def get_job(session: Session, user_key: str, job_id: uuid.UUID) -> GenerationJob:
    job = session.get(GenerationJob, job_id)
    if job is None or job.user_key != user_key:
        raise ServiceError(404, "Generation job not found.")
    return job


def cancel(session: Session, user_key: str, job_id: uuid.UUID) -> GenerationJob:
    job = session.scalars(
        select(GenerationJob)
        .where(GenerationJob.id == job_id, GenerationJob.user_key == user_key)
        .with_for_update()
    ).first()
    if job is None:
        raise ServiceError(404, "Generation job not found.")
    if job.status not in ACTIVE_JOB_STATUSES:
        raise ServiceError(409, f"The job is already {job.status}.", code="job_finished")
    job.status = "cancelled"
    job.lease_token = None
    job.locked_until = None
    job.finished_at = datetime.now(UTC)
    job.updated_at = job.finished_at
    session.commit()
    return job


# ------------------------------------------------------------------------------- worker side
def recover_expired(session: Session, settings: Settings) -> int:
    """Jobs whose lease expired (worker crash): retry or fail. Clears the lease token, so the
    old worker can no longer write if it was only slow."""
    now = datetime.now(UTC)
    jobs = session.scalars(
        select(GenerationJob)
        .where(
            GenerationJob.status.in_(("running", "validating")),
            GenerationJob.locked_until < now,
        )
        .with_for_update(skip_locked=True)
    ).all()
    for job in jobs:
        job.lease_token = None
        job.locked_until = None
        job.updated_at = now
        if job.attempts >= job.max_attempts:
            _set_failed(job, "interrupted", "Generation was interrupted too often.")
        else:
            job.status = "retry_pending"
            job.next_attempt_at = now
    session.commit()
    return len(jobs)


def claim_next(session: Session, settings: Settings) -> uuid.UUID | None:
    now = datetime.now(UTC)
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CLAIM_LOCK_KEY})
    running = session.scalar(
        select(func.count()).where(
            GenerationJob.status.in_(("running", "validating")),
            GenerationJob.locked_until > now,
        )
    )
    if (running or 0) >= settings.llm_max_concurrent:
        session.rollback()
        return None
    job = session.scalars(
        select(GenerationJob)
        .where(
            GenerationJob.status.in_(("queued", "retry_pending")),
            GenerationJob.next_attempt_at <= now,
        )
        .order_by(GenerationJob.next_attempt_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    ).first()
    if job is None:
        session.rollback()
        return None
    job.status = "running"
    job.attempts += 1
    job.lease_token = uuid.uuid4()
    job.locked_until = now + timedelta(seconds=settings.generation_lease_seconds)
    job.started_at = job.started_at or now
    job.updated_at = now
    session.commit()
    return job.id


def _lock_owned(
    session: Session, settings: Settings, job_id: uuid.UUID, token: uuid.UUID
) -> GenerationJob:
    job = session.scalars(
        select(GenerationJob)
        .where(
            GenerationJob.id == job_id,
            GenerationJob.lease_token == token,
            GenerationJob.status.in_(("running", "validating")),
        )
        .with_for_update()
    ).first()
    if job is None:
        session.rollback()
        raise JobLost(str(job_id))
    now = datetime.now(UTC)
    job.locked_until = now + timedelta(seconds=settings.generation_lease_seconds)
    job.updated_at = now
    return job


def _set_failed(
    job: GenerationJob, code: str, message: str, details: list[Any] | None = None
) -> None:
    now = datetime.now(UTC)
    job.status = "failed"
    job.error_code = code
    job.error_message = message[:1000]
    job.error_details = details
    job.lease_token = None
    job.locked_until = None
    job.finished_at = now
    job.updated_at = now


def _log_attempt(job: GenerationJob, entry: dict[str, Any]) -> None:
    job.attempt_log = [*job.attempt_log, {"attempt": job.attempts, **entry}][-30:]


def evaluate(
    text_output: str, context: TrainingContext, job_id: uuid.UUID, rules: Rules
) -> tuple[PlanContent | None, list[Issue], list[Issue]]:
    """Parse and validate one model output. Returns (content, errors, warnings)."""
    try:
        proposal = parse_proposal(text_output)
    except ProposalError as exc:
        return None, [Issue(code=exc.code, severity="error", message=m) for m in exc.messages], []
    content, problems, model_warnings = to_plan_content(
        proposal,
        start_date=context.start_date,
        end_date=context.race.race_date,
        time_zone=context.time_zone,
        constraints=context.constraints(),
        namespace=job_id,
    )
    if content is None:
        return None, problems, model_warnings
    issues = validate_plan(
        list(content.workouts),
        start_date=content.start_date,
        end_date=content.end_date,
        race_distance_m=context.race.distance_m,
        target_time_s=context.race.target_time_s,
        constraints=content.constraints,
        rules=rules,
        mode="generation",
        weeks=content.weeks,
    )
    errors = [i for i in issues if i.severity == "error"]
    warnings = [i for i in issues if i.severity == "warning"] + model_warnings
    return (content if not errors else None), errors, warnings


def run_job(session: Session, settings: Settings, job_id: uuid.UUID, provider: LLMProvider) -> str:
    """Run one claimed job. Returns completed / failed / retry_pending / lost."""
    job = session.get(GenerationJob, job_id)
    if job is None or job.lease_token is None:
        return "lost"
    token = job.lease_token
    try:
        return _run_owned(session, settings, job_id, token, provider)
    except JobLost:
        logger.info("Generation job %s is no longer owned by this worker", job_id)
        return "lost"


def _run_owned(
    session: Session,
    settings: Settings,
    job_id: uuid.UUID,
    token: uuid.UUID,
    provider: LLMProvider,
) -> str:
    rules = Rules.from_settings(settings)
    job = _lock_owned(session, settings, job_id, token)
    context = TrainingContext.model_validate(job.input_snapshot["context"])
    race_goal_updated_at = datetime.fromisoformat(job.input_snapshot["race_goal_updated_at"])
    job.provider, job.model = provider.name, provider.model
    session.commit()

    initial = initial_messages(context, rules)
    messages = initial
    repairs = 0
    while True:
        started = time.monotonic()
        try:
            result = provider.generate(
                GenerationRequest(context=context, messages=messages, schema=PROPOSAL_JSON_SCHEMA)
            )
        except ProviderError as error:
            job = _lock_owned(session, settings, job_id, token)
            _log_attempt(
                job,
                {
                    "call": repairs + 1,
                    "provider": provider.name,
                    "model": provider.model,
                    "outcome": error.code,
                    "duration_ms": round((time.monotonic() - started) * 1000),
                    "issues": [error.message],
                },
            )
            if error.invalid_output and repairs < settings.generation_repair_attempts:
                repairs += 1
                session.commit()
                continue
            if error.invalid_output:
                _set_failed(job, "plan_invalid", error.message)
            elif error.transient:
                _retry_or_fail(job, settings, error.code, error.message, error.retry_after)
            else:
                _set_failed(job, error.code, error.message)
            session.commit()
            return job.status

        job = _lock_owned(session, settings, job_id, token)
        job.status = "validating"
        job.model = result.model
        session.commit()
        content, errors, warnings = evaluate(result.text, context, job_id, rules)

        job = _lock_owned(session, settings, job_id, token)
        _log_attempt(
            job,
            {
                "call": repairs + 1,
                "provider": result.provider,
                "model": result.model,
                "outcome": "valid" if content is not None else "invalid",
                "duration_ms": round((time.monotonic() - started) * 1000),
                "usage": result.usage,
                "error_count": len(errors),
                "issues": [e.message for e in errors[:5]],
            },
        )
        if content is not None:
            draft = PlanDraft(
                user_key=job.user_key,
                job_id=job.id,
                race_goal_id=job.race_goal_id,
                race_goal_updated_at=race_goal_updated_at,
                status="pending",
                content=content.model_dump(mode="json"),
                race=context.race.model_dump(mode="json"),
                warnings=[*job.warnings, *(w.model_dump(mode="json") for w in warnings)],
                provider=result.provider,
                model=result.model,
            )
            session.add(draft)
            session.flush()
            now = datetime.now(UTC)
            job.status = "completed"
            job.draft_id = draft.id
            job.warnings = draft.warnings
            job.lease_token = None
            job.locked_until = None
            job.finished_at = now
            session.commit()
            return "completed"
        if repairs < settings.generation_repair_attempts:
            repairs += 1
            job.status = "running"
            session.commit()
            messages = repair_messages(initial, [e.message for e in errors])
            continue
        _set_failed(
            job,
            "plan_invalid",
            f"The generated plan did not pass validation after {repairs + 1} attempt(s). "
            "Adjust your goal or preferences, or try again.",
            [e.model_dump(mode="json") for e in errors[:25]],
        )
        session.commit()
        return "failed"


def _retry_or_fail(
    job: GenerationJob,
    settings: Settings,
    code: str,
    message: str,
    retry_after: float | None,
) -> None:
    if job.attempts >= job.max_attempts:
        _set_failed(job, code, f"{message} Gave up after {job.attempts} attempt(s).")
        return
    delay = min(
        settings.generation_retry_base_seconds * 2 ** (job.attempts - 1), MAX_BACKOFF_SECONDS
    )
    if retry_after:
        delay = max(delay, min(retry_after, MAX_BACKOFF_SECONDS))
    now = datetime.now(UTC)
    job.status = "retry_pending"
    job.error_code = code
    job.error_message = message[:1000]
    job.next_attempt_at = now + timedelta(seconds=delay)
    job.lease_token = None
    job.locked_until = None
    job.updated_at = now
