"""Activity matching through the Kafka consumer, and outbox publication (PostgreSQL via
TEST_DATABASE_URL; Kafka is replaced by in-memory fakes with the confluent-kafka interface)."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.db.models import ActivityFact, FailedMessage, MatchDecision, OutboxEvent
from app.messaging.consumer import ActivityConsumer
from app.messaging.publisher import publish_pending
from app.services import matching
from app.worker import Worker
from tests.integration.helpers import (
    FakeConsumer,
    FakeProducer,
    accept,
    active_plan,
    activity_event,
    generate_draft,
    outbox,
    plan_workouts,
    shift_plan_to_today,
    today,
)

pytestmark = pytest.mark.integration


def _plan(api: TestClient, app: FastAPI, user) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    draft = generate_draft(api, app, user)
    accept(api, user, draft["id"])
    plan = active_plan(api, user)
    return plan, plan_workouts(api, user, plan)


def consume(
    app: FastAPI, *messages: bytes, sleep=lambda _s: None
) -> tuple[list[str], FakeConsumer]:  # type: ignore[no-untyped-def]
    fake = FakeConsumer(list(messages))
    consumer = ActivityConsumer(app.state.settings, app.state.session_factory, fake, sleep=sleep)
    return consumer.poll_once(max_messages=50), fake


def _run(workouts: list[dict[str, Any]], kind: str = "easy", index: int = 0) -> dict[str, Any]:
    return [w for w in workouts if w["type"] == kind][index]


def _workout(api: TestClient, user, plan: dict[str, Any], workout_id: str) -> dict[str, Any]:
    return api.get(f"/v1/plans/{plan['id']}/workouts/{workout_id}", headers=user.headers).json()


def test_exact_date_match_completes_the_workout(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    easy = _run(workouts)
    activity_id = uuid.uuid4()
    outcomes, fake = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            local_date=date.fromisoformat(easy["date"]),
            distance_m=easy["distance_m"] * 1.05,
            duration_s=1900,
        ),
    )
    assert outcomes == ["matched"] and fake.committed == [0]
    workout = _workout(api, user, plan, easy["id"])
    assert workout["status"] == "completed"
    assert workout["completion"]["source"] == "activity"
    assert workout["activity"]["activity_id"] == str(activity_id)
    assert workout["activity"]["distance_m"] == pytest.approx(easy["distance_m"] * 1.05)
    assert active_plan(api, user)["version"] == plan["version"] + 1
    matched = outbox(app, "workout.activity_matched")
    assert len(matched) == 1 and matched[0].topic == "runcloud.workouts"
    assert matched[0].envelope["causation_id"] is not None  # caused by the activity event
    matches = api.get("/v1/matches", params={"status": "matched"}, headers=user.headers).json()
    assert matches[0]["workout_id"] == easy["id"] and matches[0]["decided_by"] == "auto"


def test_ambiguous_matches_wait_for_the_user(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    taken = {w["date"] for w in workouts}
    # An easy run with a free neighbouring day inside the plan (runs before the plan start are
    # not matched; which days are free depends on today's weekday).
    start = date.fromisoformat(plan["start_date"])

    def free_neighbours(workout: dict[str, Any]) -> list[date]:
        day = date.fromisoformat(workout["date"])
        return [
            d
            for d in (day - timedelta(days=1), day + timedelta(days=1))
            if d.isoformat() not in taken and d >= start
        ]

    easy = next(w for w in workouts if w["type"] == "easy" and free_neighbours(w))
    day = date.fromisoformat(easy["date"])
    free_neighbour = free_neighbours(easy)[0]
    far_off, moved = uuid.uuid4(), uuid.uuid4()
    outcomes, _ = consume(
        app,
        # Right day, but three times the planned distance.
        activity_event(
            user.user_key, activity_id=far_off, local_date=day, distance_m=easy["distance_m"] * 3
        ),
        # A day without a workout next to a planned run.
        activity_event(
            user.user_key,
            activity_id=moved,
            local_date=free_neighbour,
            distance_m=easy["distance_m"],
        ),
    )
    assert outcomes == ["suggested", "suggested"]
    suggested = {
        m["activity_id"]: m
        for m in api.get("/v1/matches", params={"status": "suggested"}, headers=user.headers).json()
    }
    assert suggested[str(far_off)]["reason"] == "distance_mismatch"
    assert suggested[str(moved)]["reason"] == "adjacent_day"
    assert easy["id"] in [str(c) for c in suggested[str(moved)]["candidate_workout_ids"]]
    assert _workout(api, user, plan, easy["id"])["status"] == "planned"

    confirmed = api.post(
        f"/v1/matches/{moved}/confirm", json={"workout_id": easy["id"]}, headers=user.headers
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()[0]["decided_by"] == "user"
    assert _workout(api, user, plan, easy["id"])["status"] == "completed"
    # One workout matches at most one activity.
    taken_again = api.post(
        f"/v1/matches/{far_off}/confirm", json={"workout_id": easy["id"]}, headers=user.headers
    )
    assert taken_again.status_code == 409


def test_unmatched_activities_are_recorded(api: TestClient, app: FastAPI, make_user) -> None:
    no_plan, user = make_user(), make_user()
    plan, _workouts = _plan(api, app, user)
    before_start = date.fromisoformat(plan["start_date"]) - timedelta(days=5)
    outcomes, _ = consume(
        app,
        activity_event(no_plan.user_key, local_date=today(), distance_m=5000),
        activity_event(user.user_key, local_date=before_start, distance_m=5000),
    )
    assert outcomes == ["unmatched", "unmatched"]
    reasons = {m["reason"] for m in api.get("/v1/matches", headers=user.headers).json()}
    assert reasons == {"outside_plan"}
    assert api.get("/v1/matches", headers=no_plan.headers).json()[0]["reason"] == "no_active_plan"
    assert active_plan(api, user)["version"] == plan["version"]


def test_duplicate_activity_events_are_processed_once(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    easy = _run(workouts)
    message = activity_event(
        user.user_key, local_date=date.fromisoformat(easy["date"]), distance_m=easy["distance_m"]
    )
    outcomes, fake = consume(app, message, message, message)
    assert outcomes == ["matched", "duplicate", "duplicate"]
    assert fake.committed == [0, 1, 2]
    assert len(outbox(app, "workout.activity_matched")) == 1
    assert active_plan(api, user)["version"] == plan["version"] + 1


def test_updated_activities_are_rematched(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    first, second = _run(workouts, index=0), _run(workouts, index=1)
    activity_id = uuid.uuid4()
    consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            local_date=date.fromisoformat(first["date"]),
            distance_m=first["distance_m"],
        ),
    )
    # Only the metrics change: the match stays and the new distance is shown.
    outcomes, _ = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            event_type="activity.updated",
            local_date=date.fromisoformat(first["date"]),
            distance_m=first["distance_m"] + 500,
        ),
    )
    assert outcomes == ["unchanged"]
    shown = _workout(api, user, plan, first["id"])["activity"]["distance_m"]
    assert shown == pytest.approx(first["distance_m"] + 500)
    # The date was wrong and is corrected to the day of another workout: re-matched there.
    outcomes, _ = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            event_type="activity.updated",
            local_date=date.fromisoformat(second["date"]),
            distance_m=second["distance_m"],
        ),
    )
    assert outcomes == ["matched"]
    assert _workout(api, user, plan, first["id"])["status"] == "planned"
    assert _workout(api, user, plan, second["id"])["status"] == "completed"
    types = [
        v["event_type"]
        for v in api.get(f"/v1/plans/{plan['id']}/versions", headers=user.headers).json()[:3]
    ]
    assert types == [
        "workout.activity_matched",
        "workout.activity_unmatched",
        "workout.activity_matched",
    ]
    # An older, out-of-order event does not undo the newer state.
    outcomes, _ = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            event_type="activity.updated",
            local_date=date.fromisoformat(first["date"]),
            distance_m=1000,
            occurred_at=__import__("datetime").datetime(
                2020, 1, 1, tzinfo=__import__("datetime").UTC
            ),
        ),
    )
    assert outcomes == ["stale"]


def test_deleted_activity_releases_the_workout(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    easy = _run(workouts)
    activity_id = uuid.uuid4()
    consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            local_date=date.fromisoformat(easy["date"]),
            distance_m=easy["distance_m"],
        ),
    )
    outcomes, _ = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            event_type="activity.deleted",
            local_date=today(),
            distance_m=0,
        ),
    )
    assert outcomes == ["released"]
    assert _workout(api, user, plan, easy["id"])["status"] == "planned"
    with app.state.session_factory() as session:
        decisions = session.scalars(
            select(MatchDecision.decision)
            .where(MatchDecision.activity_id == activity_id)
            .order_by(MatchDecision.id)
        ).all()
    assert decisions == ["matched", "unmatched"]  # every decision is kept


def test_rejected_match_is_undone_and_not_repeated(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    easy = _run(workouts)
    activity_id = uuid.uuid4()
    day = date.fromisoformat(easy["date"])
    consume(
        app,
        activity_event(
            user.user_key, activity_id=activity_id, local_date=day, distance_m=easy["distance_m"]
        ),
    )
    assert api.post(f"/v1/matches/{activity_id}/reject", headers=user.headers).status_code == 204
    assert _workout(api, user, plan, easy["id"])["status"] == "planned"
    outcomes, _ = consume(
        app,
        activity_event(
            user.user_key,
            activity_id=activity_id,
            event_type="activity.updated",
            local_date=day,
            distance_m=easy["distance_m"] + 100,
        ),
    )
    assert outcomes == ["dismissed"]
    assert _workout(api, user, plan, easy["id"])["status"] == "planned"


def test_activities_never_cross_users(api: TestClient, app: FastAPI, make_user) -> None:
    owner, intruder = make_user(), make_user()
    owner_plan, owner_workouts = _plan(api, app, owner)
    _plan(api, app, intruder)
    easy = _run(owner_workouts)
    activity_id = uuid.uuid4()
    consume(
        app,
        activity_event(
            owner.user_key,
            activity_id=activity_id,
            local_date=date.fromisoformat(easy["date"]),
            distance_m=easy["distance_m"],
        ),
    )
    # The same activity id arriving for another user is rejected, not applied.
    outcomes, fake = consume(
        app,
        activity_event(
            intruder.user_key,
            activity_id=activity_id,
            event_type="activity.updated",
            local_date=date.fromisoformat(easy["date"]),
            distance_m=1,
        ),
    )
    assert outcomes == ["invalid"] and fake.committed == [0]
    assert api.get("/v1/matches", headers=intruder.headers).json() == []
    assert (
        api.post(f"/v1/matches/{activity_id}/reject", headers=intruder.headers).status_code == 404
    )
    assert (
        _workout(api, owner, owner_plan, easy["id"])["activity"]["distance_m"] == easy["distance_m"]
    )


def test_invalid_messages_are_recorded_and_skipped(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    good = activity_event(user.user_key, local_date=today(), distance_m=5000)
    wrong_schema = json.loads(good)
    wrong_schema["payload"]["activity"]["local_date"] = "not-a-date"
    wrong_schema["event_id"] = str(uuid.uuid4())
    outcomes, fake = consume(
        app,
        b"{broken json",
        json.dumps(wrong_schema).encode(),
        good,
        json.dumps(
            {
                **json.loads(good),
                "event_type": "activity.sync.completed",
                "event_id": str(uuid.uuid4()),
            }
        ).encode(),
    )
    assert outcomes == ["invalid", "invalid", "unmatched", "ignored"]
    assert fake.committed == [0, 1, 2, 3]
    with app.state.session_factory() as session:
        failed = session.scalars(select(FailedMessage).order_by(FailedMessage.offset)).all()
    assert [f.offset for f in failed] == [0, 1]
    assert "Invalid" in failed[1].error


def test_processing_errors_are_retried_then_redelivered(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    message = activity_event(user.user_key, local_date=today(), distance_m=5000)
    real_factory = app.state.session_factory
    calls = {"n": 0}

    def broken_factory():  # type: ignore[no-untyped-def]
        calls["n"] += 1
        raise ConnectionError("database down")

    sleeps: list[float] = []
    fake = FakeConsumer([message])
    consumer = ActivityConsumer(app.state.settings, broken_factory, fake, sleep=sleeps.append)  # type: ignore[arg-type]
    assert consumer.poll_once() == []
    assert fake.committed == [] and fake.seeks == [0]  # not lost: delivered again later
    assert sleeps == [2, 4, 8, 16]  # bounded exponential backoff
    consumer.session_factory = real_factory
    assert consumer.poll_once() == ["unmatched"]
    assert fake.committed == [0]


def test_activation_matches_runs_already_done(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    draft = generate_draft(api, app, user)
    accept(api, user, draft["id"])
    plan = active_plan(api, user)
    first = plan_workouts(api, user, plan)[0]
    shift_plan_to_today(app, plan["id"], first["date"])
    consume(app, activity_event(make_user().user_key, local_date=today(), distance_m=4000))
    # The run is known before the user's plan exists for that day: simulate by storing it
    # unmatched, then backfill as acceptance does.
    activity_id = uuid.uuid4()
    with app.state.session_factory() as session:
        session.add(
            ActivityFact(
                activity_id=activity_id,
                user_key=user.user_key,
                local_date=today(),
                source="garmin",
                distance_m=first["distance_m"] or 5000,
                duration_s=1800,
                deleted=False,
                source_event_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
            )
        )
        session.commit()
        from app.services import eventstore

        state = eventstore.load_state(session, uuid.UUID(plan["id"]), user_key=user.user_key)
        assert state is not None
        matching.backfill(session, app.state.settings, state, correlation_id="test")
        session.commit()
    assert _workout(api, user, plan, first["id"])["status"] == "completed"


# ---------------------------------------------------------------------------------- outbox
def test_domain_events_are_published_to_the_right_topics(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan, workouts = _plan(api, app, user)
    easy = _run(workouts)
    api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy['id']}",
        json={"expected_version": plan["version"], "title": "Easy and relaxed"},
        headers=user.headers,
    )
    producer = FakeProducer()
    assert publish_pending(app.state.session_factory, producer, 100) == (3, 0)
    topics = [(m["topic"], m["value"]["event_type"]) for m in producer.sent]
    assert topics == [
        ("runcloud.training-plans", "plan.created"),
        ("runcloud.training-plans", "plan.activated"),
        ("runcloud.workouts", "workout.updated"),
    ]
    for message in producer.sent:
        envelope = message["value"]
        assert message["key"] == user.user_key.encode()  # one partition per user
        assert envelope["user_id"] == user.user_key and envelope["envelope_version"] == 1
        assert envelope["payload"]["plan_id"] == plan["id"]
        text_value = json.dumps(envelope).lower()
        assert "running coach" not in text_value and "api_key" not in text_value
    created = producer.sent[0]["value"]["payload"]
    assert created["content"]["workouts"] and created["generated_by"]["provider"] == "mock"
    assert {e.status for e in outbox(app)} == {"published"}


def test_outbox_survives_a_kafka_outage(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    _plan(api, app, user)
    assert publish_pending(app.state.session_factory, FakeProducer(fail=True), 100) == (0, 2)
    rows = outbox(app)
    assert {r.status for r in rows} == {"pending"} and all(r.attempts == 1 for r in rows)
    assert all(r.last_error == "broker down" for r in rows)
    # Not due yet: nothing is retried immediately.
    assert publish_pending(app.state.session_factory, FakeProducer(), 100) == (0, 0)
    with app.state.session_factory() as session:
        session.execute(update(OutboxEvent).values(next_attempt_at=func.now()))
        session.commit()
    producer = FakeProducer()
    assert publish_pending(app.state.session_factory, producer, 100) == (2, 0)
    assert [m["value"]["event_type"] for m in producer.sent] == ["plan.created", "plan.activated"]


def test_worker_tick_runs_jobs_consumes_and_publishes(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    draft = generate_draft(api, app, user)
    accept(api, user, draft["id"])
    plan = active_plan(api, user)
    easy = _run(plan_workouts(api, user, plan))
    producer = FakeProducer()
    consumer = FakeConsumer(
        [
            activity_event(
                user.user_key,
                local_date=date.fromisoformat(easy["date"]),
                distance_m=easy["distance_m"],
            )
        ]
    )
    worker = Worker(app.state.settings, producer=producer, consumer=consumer)
    try:
        worker.tick()
    finally:
        worker.close()
    assert consumer.committed == [0]
    assert [m["value"]["event_type"] for m in producer.sent] == [
        "plan.created",
        "plan.activated",
        "workout.activity_matched",
    ]
