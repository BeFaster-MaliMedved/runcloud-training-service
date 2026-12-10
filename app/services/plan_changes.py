"""Validation, preview and idempotent application of AI Coach plan-change proposals.

The AI Coach never changes a plan itself. It sends the structured operations here (with the
user's own access token, so ownership is checked against the verified identity), and this
service:

1. loads the plan from its event stream (owner and status checked),
2. checks the base version the proposal was made for (optimistic concurrency),
3. applies the operations to an in-memory candidate (never to the database),
4. validates the whole candidate plan with the same rules as manual edits, plus: an AI
   proposal may not *newly* break a training-load rule (`AI_STRICT_CODES`),
5. returns the before/after preview with errors and warnings, or, for an approved proposal,
   appends one `plan.proposal_applied` event (new version, projections, outbox) together with an
   `applied_proposals` row in the same transaction. That row makes applying idempotent: a retry
   with the same proposal id returns the earlier result instead of changing the plan twice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.db.models import AppliedProposal
from app.domain.events import PlanProposalApplied
from app.domain.issues import Issue
from app.domain.plan import (
    Intensity,
    PlanState,
    PlanStatus,
    Workout,
    WorkoutSpec,
    WorkoutType,
)
from app.domain.plan_changes import (
    AI_STRICT_CODES,
    Add,
    ApplyRequest,
    ApplyResult,
    Change,
    ProposalRequest,
    ProposalValidation,
    Remove,
    Replace,
    Reschedule,
    Update,
    WorkoutFields,
)
from app.domain.validation import Rules, validate_plan
from app.services import eventstore
from app.services.eventstore import ConcurrencyConflict, NewEvent
from app.services.plans import plan_today

RUN_FIELDS = ("distance_m", "duration_s", "pace", "segments")
DEFAULT_TITLES = {
    WorkoutType.EASY: "Easy run",
    WorkoutType.RECOVERY: "Recovery run",
    WorkoutType.REST: "Rest day",
    WorkoutType.LONG: "Long run",
    WorkoutType.TEMPO: "Tempo run",
    WorkoutType.INTERVALS: "Intervals",
}
DEFAULT_INTENSITY = {
    WorkoutType.EASY: Intensity.EASY,
    WorkoutType.RECOVERY: Intensity.EASY,
    WorkoutType.REST: Intensity.REST,
    WorkoutType.LONG: Intensity.MODERATE,
    WorkoutType.TEMPO: Intensity.HARD,
    WorkoutType.INTERVALS: Intensity.HARD,
}
INTENSITY_RANK = {
    Intensity.REST: 0,
    Intensity.EASY: 1,
    Intensity.MODERATE: 2,
    Intensity.HARD: 3,
    Intensity.RACE: 4,
}


@dataclass
class Candidate:
    state: PlanState
    upserted: dict[uuid.UUID, Workout] = field(default_factory=dict)
    removed: list[uuid.UUID] = field(default_factory=list)
    ops: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    errors: list[Issue] = field(default_factory=list)


def _error(code: str, message: str, *ids: uuid.UUID, day: date | None = None) -> Issue:
    return Issue(code=code, severity="error", message=message, date=day, workout_ids=list(ids))


def _load(session: Session, user_key: str, request: ProposalRequest) -> PlanState:
    state = eventstore.load_state(session, request.plan_id, user_key=user_key)
    if state is None:
        # Another user's plan looks exactly like a missing one.
        raise ServiceError(404, "Plan not found.", code="plan_not_found")
    if state.status != PlanStatus.ACTIVE:
        raise ServiceError(
            409,
            f"The plan is {state.status.value}; only the active plan can be changed.",
            code="plan_not_active",
        )
    return state


def _stale(state: PlanState, request: ProposalRequest) -> ServiceError:
    return ServiceError(
        409,
        f"The plan has changed since this proposal was made (proposal for version "
        f"{request.base_version}, the plan is now at version {state.version}). "
        "Ask the coach for a new proposal based on the current plan.",
        code="stale_proposal",
        details={"base_version": request.base_version, "current_version": state.version},
    )


def _normalize(values: dict[str, Any]) -> dict[str, Any]:
    """A rest day carries no run fields; defaults for a changed type."""
    if values.get("type") == WorkoutType.REST:
        values = {**values, **dict.fromkeys(RUN_FIELDS)}
        values["segments"] = ()
        values["intensity"] = Intensity.REST
    if values.get("segments") is None:
        values["segments"] = ()
    return values


def _spec(values: dict[str, Any]) -> WorkoutSpec | str:
    try:
        return WorkoutSpec.model_validate(_normalize(values))
    except ValueError as exc:
        return str(exc).splitlines()[-1] if str(exc) else "invalid workout"


def build_candidate(state: PlanState, request: ProposalRequest, today: date) -> Candidate:
    """Apply the operations in memory. Never touches the database."""
    candidate = Candidate(state=state)
    workouts = dict(state.workouts)
    race_date = state.race.race_date

    def editable(workout_id: uuid.UUID) -> Workout | None:
        workout = workouts.get(workout_id)
        if workout is None:
            gone = workout_id in candidate.removed
            candidate.errors.append(
                _error(
                    "unknown_workout",
                    "The workout was already removed by this proposal."
                    if gone
                    else f"Workout {workout_id} is not part of this plan.",
                    workout_id,
                )
            )
            return None
        reason = None
        if workout.is_completed:
            reason = "it is already completed"
        elif workout.date < today:
            reason = "it is in the past"
        elif workout.type == WorkoutType.RACE:
            reason = "the race is defined by the race goal"
        if reason:
            candidate.errors.append(
                _error(
                    "workout_locked",
                    f"'{workout.title}' on {workout.date} cannot be changed: {reason}.",
                    workout.id,
                    day=workout.date,
                )
            )
            return None
        return workout

    def check_date(day: date, ids: list[uuid.UUID]) -> bool:
        if day < today:
            candidate.errors.append(_error("date_in_past", f"{day} is in the past.", *ids, day=day))
            return False
        if day >= race_date:
            candidate.errors.append(
                _error(
                    "after_race",
                    f"{day} is not before the race on {race_date}.",
                    *ids,
                    day=day,
                )
            )
            return False
        return True

    def store(workout: Workout, op: str) -> None:
        workouts[workout.id] = workout
        candidate.upserted[workout.id] = workout
        candidate.ops.setdefault(workout.id, []).append(op)

    for index, operation in enumerate(request.operations):
        if isinstance(operation, Reschedule):
            workout = editable(operation.workout_id)
            if workout is None or not check_date(operation.new_date, [workout.id]):
                continue
            if operation.new_date == workout.date:
                candidate.errors.append(
                    _error("no_change", f"'{workout.title}' is already on that date.", workout.id)
                )
                continue
            store(workout.model_copy(update={"date": operation.new_date}), "reschedule")
        elif isinstance(operation, Update | Replace):
            workout = editable(operation.workout_id)
            if workout is None:
                continue
            fields: WorkoutFields = (
                operation.changes if isinstance(operation, Update) else operation.workout
            )
            given = fields.model_dump(exclude_none=True)
            if given.get("type") == WorkoutType.RACE:
                candidate.errors.append(
                    _error("invalid_workout", "A workout cannot become the race.", workout.id)
                )
                continue
            if isinstance(operation, Update):
                values = workout.spec().model_dump() | given
            else:
                new_type = WorkoutType(given.get("type", WorkoutType.EASY))
                values = {
                    "date": workout.date,
                    "title": DEFAULT_TITLES[new_type],
                    "intensity": DEFAULT_INTENSITY[new_type],
                    **given,
                    "type": new_type,
                }
            spec = _spec(values)
            if isinstance(spec, str):
                candidate.errors.append(
                    _error("invalid_workout", f"'{workout.title}': {spec}", workout.id)
                )
                continue
            if isinstance(operation, Replace) and (
                INTENSITY_RANK[spec.intensity] > INTENSITY_RANK[workout.intensity]
                or (spec.distance_m or 0) > (workout.distance_m or 0) * 1.05
            ):
                candidate.errors.append(
                    _error(
                        "replace_not_easier",
                        f"A replacement must be easier than '{workout.title}' "
                        "(not more intense and not longer).",
                        workout.id,
                    )
                )
                continue
            if spec.date != workout.date and not check_date(spec.date, [workout.id]):
                continue
            updated = Workout(id=workout.id, status=workout.status, **spec.model_dump())
            if updated == workout:
                candidate.errors.append(
                    _error("no_change", f"'{workout.title}' already has these values.", workout.id)
                )
                continue
            store(updated, operation.op)
        elif isinstance(operation, Add):
            values = operation.workout.model_dump()
            if values["type"] == WorkoutType.RACE:
                candidate.errors.append(_error("invalid_workout", "The plan already has its race."))
                continue
            spec = _spec(values)
            if isinstance(spec, str):
                candidate.errors.append(_error("invalid_workout", f"New workout: {spec}"))
                continue
            if not check_date(spec.date, []):
                continue
            # Deterministic id: the preview and the applied plan show the same workout.
            new_id = uuid.uuid5(request.proposal_id, f"add-{index}")
            store(Workout(id=new_id, **spec.model_dump()), "add")
        elif isinstance(operation, Remove):
            workout = editable(operation.workout_id)
            if workout is None:
                continue
            del workouts[workout.id]
            candidate.upserted.pop(workout.id, None)
            if workout.id in state.workouts:
                candidate.removed.append(workout.id)
            candidate.ops.setdefault(workout.id, []).append("remove")

    candidate.state = state.model_copy(update={"workouts": workouts})
    return candidate


def _validate(
    settings: Settings, base: PlanState, candidate: Candidate, today: date
) -> tuple[list[Issue], list[Issue]]:
    rules = Rules.from_settings(settings)

    def check(state: PlanState) -> list[Issue]:
        return validate_plan(
            list(state.workouts.values()),
            start_date=state.start_date,
            end_date=state.end_date,
            race_distance_m=state.race.distance_m,
            target_time_s=state.race.target_time_s,
            constraints=state.constraints,
            rules=rules,
            mode="edit",
            today=today,
        )

    existing = {(i.code, i.date) for i in check(base)}
    errors = list(candidate.errors)
    warnings: list[Issue] = []
    for issue in check(candidate.state):
        # A training-load rule the plan did not break before is not acceptable from an AI.
        newly_broken = (issue.code, issue.date) not in existing
        if issue.severity == "warning" and issue.code in AI_STRICT_CODES and newly_broken:
            issue = issue.model_copy(update={"severity": "error"})
        (errors if issue.severity == "error" else warnings).append(issue)
    return errors, warnings


def _changes(base: PlanState, candidate: Candidate) -> list[Change]:
    changes = []
    for workout_id, ops in candidate.ops.items():
        before = base.workouts.get(workout_id)
        after = candidate.state.workouts.get(workout_id)
        if before is None and after is None:
            continue  # added and removed again in the same proposal
        changes.append(Change(op="+".join(ops), workout_id=workout_id, before=before, after=after))
    changes.sort(key=lambda c: ((c.after or c.before).date, str(c.workout_id)))  # type: ignore[union-attr]
    return changes


def validate(
    session: Session, settings: Settings, *, user_key: str, request: ProposalRequest
) -> ProposalValidation:
    """Dry run: the preview of the resulting plan with every error and warning."""
    state = _load(session, user_key, request)
    if state.version != request.base_version:
        raise _stale(state, request)
    today = plan_today(state)
    candidate = build_candidate(state, request, today)
    errors, warnings = _validate(settings, state, candidate, today)
    session.rollback()
    return ProposalValidation(
        proposal_id=request.proposal_id,
        plan_id=state.plan_id,
        base_version=request.base_version,
        current_version=state.version,
        valid=not errors,
        errors=errors,
        warnings=warnings,
        changes=_changes(state, candidate),
    )


def _applied(session: Session, user_key: str, proposal_id: uuid.UUID) -> AppliedProposal | None:
    row = session.get(AppliedProposal, proposal_id)
    if row is not None and row.user_key != user_key:
        raise ServiceError(404, "Proposal not found.", code="proposal_not_found")
    return row


def _result(row: AppliedProposal, status: str) -> ApplyResult:
    return ApplyResult(
        proposal_id=row.proposal_id,
        plan_id=row.plan_id,
        status=status,  # type: ignore[arg-type]
        base_version=row.base_version,
        applied_version=row.applied_version,
    )


def application_status(session: Session, *, user_key: str, proposal_id: uuid.UUID) -> ApplyResult:
    row = _applied(session, user_key, proposal_id)
    if row is None:
        raise ServiceError(404, "This proposal has not been applied.", code="not_applied")
    return _result(row, "already_applied")


def apply(
    session: Session,
    settings: Settings,
    *,
    user_key: str,
    request: ApplyRequest,
    correlation_id: str,
) -> ApplyResult:
    """Apply an approved proposal exactly once (idempotent per proposal id)."""
    done = _applied(session, user_key, request.proposal_id)
    if done is not None:
        if done.plan_id != request.plan_id:
            raise ServiceError(409, "The proposal id was used for another plan.", code="conflict")
        return _result(done, "already_applied")
    state = _load(session, user_key, request)
    if state.version != request.base_version:
        # A concurrent retry of this same proposal may have just committed: then the plan moved
        # because of it, and the answer is "already applied", not "stale".
        session.rollback()
        done = _applied(session, user_key, request.proposal_id)
        if done is not None:
            return _result(done, "already_applied")
        raise _stale(state, request)
    today = plan_today(state)
    candidate = build_candidate(state, request, today)
    errors, warnings = _validate(settings, state, candidate, today)
    if errors:
        session.rollback()
        raise ServiceError(
            422,
            "The proposal would make the plan invalid: " + " ".join(e.message for e in errors),
            code="plan_validation",
            details=[i.model_dump(mode="json") for i in errors + warnings],
        )
    payload = PlanProposalApplied(
        proposal_id=request.proposal_id,
        conversation_id=request.origin.conversation_id,
        source_message_id=request.origin.source_message_id,
        approved_at=request.approved_at,
        previous_version=state.version,
        operations=tuple(op.model_dump(mode="json") for op in request.operations),
        upserted=tuple(candidate.upserted.values()),
        removed_workout_ids=tuple(candidate.removed),
    )
    try:
        new_state = eventstore.append(
            session,
            settings,
            state,
            [NewEvent("plan.proposal_applied", payload)],
            plan_id=state.plan_id,
            user_key=user_key,
            expected_version=state.version,
            correlation_id=correlation_id,
            # The approved proposal caused this event (the envelope requires a UUID here).
            causation_id=str(request.proposal_id),
        )
        row = AppliedProposal(
            proposal_id=request.proposal_id,
            user_key=user_key,
            plan_id=state.plan_id,
            base_version=state.version,
            applied_version=new_state.version,
        )
        session.add(row)
        session.flush()
        session.commit()
    except (ConcurrencyConflict, IntegrityError):
        session.rollback()
        # A concurrent retry of the same proposal may have won: then it is applied (once).
        done = session.scalars(
            select(AppliedProposal).where(AppliedProposal.proposal_id == request.proposal_id)
        ).first()
        if done is not None and done.user_key == user_key:
            return _result(done, "already_applied")
        current = eventstore.load_state(session, request.plan_id, user_key=user_key)
        raise _stale(current or state, request) from None
    result = _result(row, "applied")
    result.warnings = warnings
    return result
