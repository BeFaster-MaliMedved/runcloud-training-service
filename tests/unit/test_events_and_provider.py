"""Event application/replay rules and the OpenAI-compatible provider adapter contract."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from app.domain.events import (
    InvalidEvent,
    PlanActivated,
    PlanCreated,
    PlanProposalApplied,
    RecordedEvent,
    WorkoutRemoved,
    WorkoutRescheduled,
    apply,
    parse_payload,
    replay,
)
from app.domain.plan import GeneratedBy, PlanConstraints, PlanContent, RaceSnapshot, Workout
from app.providers.base import GenerationRequest, Message, ProviderError
from app.providers.openai_compatible import OpenAICompatibleProvider
from tests.unit.test_plan_rules import context

PLAN = uuid.uuid4()
USER = "tenant:user"
NOW = datetime(2026, 12, 10, tzinfo=UTC)
W1 = Workout(
    id=uuid.uuid4(),
    date=date(2026, 12, 12),
    type="easy",
    title="Easy",
    distance_m=5000,
    intensity="easy",
)
RACE = Workout(
    id=uuid.uuid4(),
    date=date(2026, 12, 20),
    type="race",
    title="Race",
    distance_m=10000,
    intensity="race",
)


def created() -> PlanCreated:
    return PlanCreated(
        race=RaceSnapshot(
            race_goal_id=uuid.uuid4(),
            name=None,
            distance_m=10000,
            race_date=date(2026, 12, 20),
            target_time_s=3000,
        ),
        content=PlanContent(
            start_date=date(2026, 12, 11),
            end_date=date(2026, 12, 20),
            time_zone="UTC",
            constraints=PlanConstraints(
                training_days=(2, 4, 6, 7),
                long_run_day=7,
                runs_per_week=4,
                experience="intermediate",
            ),
            weeks=(),
            workouts=(W1, RACE),
        ),
        generated_by=GeneratedBy(provider="mock", model="m"),
    )


def record(version: int, event_type: str, payload) -> RecordedEvent:  # type: ignore[no-untyped-def]
    return RecordedEvent(
        event_id=uuid.uuid4(),
        aggregate_id=PLAN,
        version=version,
        event_type=event_type,
        schema_version=1,
        user_key=USER,
        occurred_at=NOW,
        payload=payload.model_dump(mode="json"),
    )


def test_replay_folds_events_deterministically() -> None:
    events = [
        record(1, "plan.created", created()),
        record(2, "plan.activated", PlanActivated()),
        record(
            3,
            "workout.rescheduled",
            WorkoutRescheduled(
                workout_id=W1.id, from_date=W1.date, to_date=W1.date + timedelta(days=1)
            ),
        ),
    ]
    first, second = replay(events), replay(events)
    assert first == second
    assert first.version == 3 and first.status == "active"
    assert first.workouts[W1.id].date == date(2026, 12, 13)


def _applied(**extra) -> PlanProposalApplied:  # type: ignore[no-untyped-def]
    moved = W1.model_copy(update={"date": W1.date + timedelta(days=2)})
    values = {
        "proposal_id": uuid.uuid4(),
        "conversation_id": uuid.uuid4(),
        "approved_at": NOW,
        "previous_version": 2,
        "operations": ({"op": "reschedule", "workout_id": str(W1.id)},),
        "upserted": (moved,),
    }
    values.update(extra)
    return PlanProposalApplied(**values)


def test_applied_proposals_replay_as_one_version() -> None:
    events = [
        record(1, "plan.created", created()),
        record(2, "plan.activated", PlanActivated()),
        record(3, "plan.proposal_applied", _applied()),
    ]
    state = replay(events)
    assert state.version == 3 and state.workouts[W1.id].date == W1.date + timedelta(days=2)
    removed = replay(
        [
            *events[:2],
            record(3, "plan.proposal_applied", _applied(upserted=(), removed_workout_ids=(W1.id,))),
        ]
    )
    assert W1.id not in removed.workouts
    with pytest.raises(InvalidEvent, match="active plan"):
        replay([events[0], record(2, "plan.proposal_applied", _applied())])
    with pytest.raises(InvalidEvent, match="not in the plan"):
        replay(
            [
                *events[:2],
                record(3, "plan.proposal_applied", _applied(removed_workout_ids=(uuid.uuid4(),))),
            ]
        )


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([], "at least one event"),
        ([record(1, "plan.activated", PlanActivated())], "first event"),
        (
            [record(1, "plan.created", created()), record(3, "plan.activated", PlanActivated())],
            "does not follow",
        ),
        (
            [
                record(1, "plan.created", created()),
                record(2, "workout.removed", WorkoutRemoved(workout_id=uuid.uuid4())),
            ],
            "not in the plan",
        ),
        (
            [record(1, "plan.created", created()), record(2, "plan.created", created())],
            "only be the first",
        ),
    ],
)
def test_invalid_event_streams_are_rejected(events: list[RecordedEvent], message: str) -> None:
    with pytest.raises(InvalidEvent, match=message):
        replay(events)


def test_unknown_types_versions_and_payloads_are_rejected() -> None:
    with pytest.raises(InvalidEvent, match="Unknown event type"):
        parse_payload("plan.exploded", 1, {})
    with pytest.raises(InvalidEvent, match="schema version"):
        parse_payload("plan.activated", 2, {})
    with pytest.raises(InvalidEvent, match=r"Invalid workout\.removed"):
        parse_payload("workout.removed", 1, {"workout_id": "nope"})


def test_events_of_another_user_cannot_be_applied() -> None:
    state = apply(
        None,
        aggregate_id=PLAN,
        user_key=USER,
        version=1,
        event_type="plan.created",
        payload=created(),
        occurred_at=NOW,
    )
    with pytest.raises(InvalidEvent, match="owner"):
        apply(
            state,
            aggregate_id=PLAN,
            user_key="other:user",
            version=2,
            event_type="plan.activated",
            payload=PlanActivated(),
            occurred_at=NOW,
        )


# ------------------------------------------------------------------------- provider adapter
def make_provider(handler, **kwargs) -> OpenAICompatibleProvider:  # type: ignore[no-untyped-def]
    return OpenAICompatibleProvider(
        base_url="https://api.groq.com/openai/v1",
        api_key="test-key-123",
        model="openai/gpt-oss-120b",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        timeout_seconds=5,
        max_output_tokens=8000,
        temperature=0.2,
        reasoning_effort="low",
        **kwargs,
    )


def request() -> GenerationRequest:
    ctx, _ = context()
    return GenerationRequest(
        context=ctx,
        messages=[Message("system", "s"), Message("user", "u")],
        schema={"type": "object"},
    )


def completion(content: str, finish: str = "stop") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "x",
            "object": "chat.completion",
            "model": "openai/gpt-oss-120b",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish,
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        },
    )


def test_request_follows_the_documented_structured_output_contract() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return completion('{"ok": true}')

    result = make_provider(handler).generate(request())
    body = json.loads(seen[0].content)
    assert seen[0].url == "https://api.groq.com/openai/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer test-key-123"
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "training_plan", "strict": True, "schema": {"type": "object"}},
    }
    assert body["max_completion_tokens"] == 8000 and "max_tokens" not in body
    assert body["stream"] is False and body["reasoning_effort"] == "low"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert result.text == '{"ok": true}' and result.usage["total_tokens"] == 30


@pytest.mark.parametrize(
    ("response", "code", "transient", "invalid_output"),
    [
        (
            httpx.Response(401, json={"error": {"message": "bad key"}}),
            "provider_auth",
            False,
            False,
        ),
        (
            httpx.Response(404, json={"error": {"message": "no model"}}),
            "provider_model",
            False,
            False,
        ),
        (httpx.Response(429, headers={"retry-after": "7"}), "rate_limited", True, False),
        (httpx.Response(503), "provider_unavailable", True, False),
        (
            httpx.Response(
                400,
                json={"error": {"message": "Generated JSON does not match the expected schema"}},
            ),
            "schema_rejected",
            False,
            True,
        ),
        (completion("{", finish="length"), "output_truncated", False, False),
        (httpx.Response(200, json={"unexpected": True}), "provider_response_error", True, False),
    ],
)
def test_errors_are_classified(
    response: httpx.Response, code: str, transient: bool, invalid_output: bool
) -> None:
    with pytest.raises(ProviderError) as error:
        make_provider(lambda _r: response).generate(request())
    assert (error.value.code, error.value.transient, error.value.invalid_output) == (
        code,
        transient,
        invalid_output,
    )
    if code == "rate_limited":
        assert error.value.retry_after == 7
    assert "test-key-123" not in error.value.message


def test_timeouts_are_transient_and_never_leak_the_key() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    provider = make_provider(handler)
    with pytest.raises(ProviderError) as error:
        provider.generate(request())
    assert error.value.code == "provider_timeout" and error.value.transient
    assert "test-key-123" not in repr(provider)


def test_provider_explanations_are_kept_without_account_ids() -> None:
    body = {
        "error": {
            "message": "Request too large for model in organization `org_01abcXYZ` on "
            "tokens per minute (TPM): Limit 8000, Requested 9500."
        }
    }
    with pytest.raises(ProviderError) as error:
        make_provider(lambda _r: httpx.Response(413, json=body)).generate(request())
    assert error.value.code == "request_too_large" and not error.value.transient
    assert "Limit 8000, Requested 9500" in error.value.message
    assert "org_01abcXYZ" not in error.value.message
