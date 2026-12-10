"""Shared fixtures for the database tests: app, stubbed User/Activity services, worker helpers,
fake Kafka producer and consumer."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update

from alembic import command
from app.db.models import GenerationJob, OutboxEvent, PlanEvent
from app.main import create_app
from app.providers.base import LLMProvider
from app.providers.mock import MockProvider
from app.services import generation, projections
from runcloud_auth.testing import TestIdentityProvider
from tests.conftest import SettingsFactory

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "outbox_events, plan_version_view, workout_view, plan_view, match_decisions, "
    "activity_matches, activity_facts, processed_messages, failed_messages, plan_drafts, "
    "generation_jobs, race_goals, applied_proposals"
)
Headers = Callable[..., dict[str, str]]


@dataclass
class UserData:
    preferences: dict[str, Any] = field(
        default_factory=lambda: {
            "experience_level": "intermediate",
            "training_days": [2, 4, 6, 7],
            "long_run_day": 7,
            "weekly_run_count": 4,
            "distance_unit": "km",
            "updated_at": "2026-12-01T00:00:00Z",
        }
    )
    unavailability: list[dict[str, Any]] = field(default_factory=list)
    activities: list[dict[str, Any]] = field(default_factory=list)


class StubServices:
    """User Service + Activity Service stub. Data is per user (oid of the relayed token)."""

    def __init__(self) -> None:
        self.users: dict[str, UserData] = {}
        self.fail_with: int | None = None
        self.requests: list[httpx.Request] = []

    def user(self, object_id: str) -> UserData:
        return self.users.setdefault(object_id, UserData())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"error": {"message": "down"}})
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return httpx.Response(401, json={"error": {"message": "no token"}})
        oid = jwt.decode(auth[7:], options={"verify_signature": False})["oid"]
        data = self.user(oid)
        path = request.url.path
        if path == "/v1/me/preferences":
            return httpx.Response(200, json=data.preferences)
        if path == "/v1/me/unavailability":
            return httpx.Response(200, json=data.unavailability)
        if path == "/v1/activities":
            params = request.url.params
            start, end = (
                date.fromisoformat(params["date_from"]),
                date.fromisoformat(params["date_to"]),
            )
            items = [
                a for a in data.activities if start <= date.fromisoformat(a["local_date"]) <= end
            ]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        return httpx.Response(404, json={"error": {"message": "unknown"}})


def run_record(local_date: date, distance_m: float, duration_s: float) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "local_date": local_date.isoformat(),
        "distance_m": distance_m,
        "moving_duration_s": duration_s,
        "elapsed_duration_s": duration_s + 30,
        "average_pace_s_per_km": duration_s / (distance_m / 1000),
        "average_heart_rate": 148,
        "source": "garmin",
    }


COACH_TOKEN = "test-coach-internal-token-0123456789abcdef"
PROGRESS_TOKEN = "test-progress-internal-token-0123456789ab"


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, "head")
    return url


@pytest.fixture
def services() -> StubServices:
    return StubServices()


@pytest.fixture
def app(
    database_url: str,
    make_settings: SettingsFactory,
    idp: TestIdentityProvider,
    services: StubServices,
) -> Iterator[FastAPI]:
    settings = make_settings(
        database_url=database_url,
        generation_min_interval_seconds=0,
        generation_retry_base_seconds=1,
        internal_coach_token=COACH_TOKEN,
        internal_progress_token=PROGRESS_TOKEN,
    )
    application = create_app(
        settings, auth_transport=idp.transport(), services_transport=httpx.MockTransport(services)
    )
    with application.state.session_factory() as session:
        # TRUNCATE is a test-only reset; it does not fire the append-only row trigger.
        session.execute(text(f"TRUNCATE {TABLES}, plan_events"))
        session.commit()
    yield application


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as client:
        yield client


@dataclass
class TestUser:
    object_id: str
    headers: dict[str, str]
    user_key: str


@pytest.fixture
def make_user(idp: TestIdentityProvider) -> Callable[[], TestUser]:
    def _make() -> TestUser:
        object_id = str(uuid.uuid4())
        token = idp.issue_token(object_id=object_id)
        return TestUser(
            object_id=object_id,
            headers={"Authorization": f"Bearer {token}"},
            user_key=f"{idp.tenant_id}:{object_id}",
        )

    return _make


def today() -> date:
    return datetime.now(UTC).date()


def create_race(
    api: TestClient,
    user: TestUser,
    *,
    weeks: int = 10,
    distance: str = "10k",
    target_time_s: int = 3000,
    **extra: Any,
) -> dict[str, Any]:
    response = api.post(
        "/v1/races",
        json={
            "name": "City 10k",
            "distance": distance,
            "race_date": (today() + timedelta(days=weeks * 7)).isoformat(),
            "target_time_s": target_time_s,
            **extra,
        },
        headers=user.headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def run_jobs(app: FastAPI, provider: LLMProvider | None = None, rounds: int = 5) -> list[str]:
    """Run due jobs exactly as the worker does (claim + run), ignoring backoff delays."""
    provider = provider or MockProvider()
    outcomes = []
    for _ in range(rounds):
        with app.state.session_factory() as session:
            session.execute(update(GenerationJob).values(next_attempt_at=func.now()))
            session.commit()
            job_id = generation.claim_next(session, app.state.settings)
            if job_id is None:
                break
            outcomes.append(generation.run_job(session, app.state.settings, job_id, provider))
    return outcomes


def generate_draft(api: TestClient, app: FastAPI, user: TestUser, **race: Any) -> dict[str, Any]:
    if api.get("/v1/races/active", headers=user.headers).status_code != 200:
        create_race(api, user, **race)
    response = api.post("/v1/plans/generate", json={"time_zone": "UTC"}, headers=user.headers)
    assert response.status_code == 202, response.text
    assert run_jobs(app) == ["completed"]
    job = api.get(f"/v1/plans/jobs/{response.json()['id']}", headers=user.headers).json()
    assert job["status"] == "completed", job
    return api.get(f"/v1/plans/drafts/{job['draft_id']}", headers=user.headers).json()


def accept(api: TestClient, user: TestUser, draft_id: str, replace: bool = False) -> dict[str, Any]:
    response = api.post(
        f"/v1/plans/drafts/{draft_id}/accept",
        json={"replace_active_plan": replace},
        headers=user.headers,
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


def active_plan(api: TestClient, user: TestUser) -> dict[str, Any]:
    response = api.get("/v1/plans/active", headers=user.headers)
    assert response.status_code == 200, response.text
    return response.json()


def plan_workouts(api: TestClient, user: TestUser, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """All workouts of a plan through the calendar API (in 62-day windows)."""
    result: list[dict[str, Any]] = []
    start = date.fromisoformat(plan["start_date"])
    end = date.fromisoformat(plan["end_date"])
    while start <= end:
        stop = min(start + timedelta(days=60), end)
        response = api.get(
            f"/v1/plans/{plan['id']}/calendar",
            params={"from": start.isoformat(), "to": stop.isoformat()},
            headers=user.headers,
        )
        assert response.status_code == 200, response.text
        result.extend(response.json()["workouts"])
        start = stop + timedelta(days=1)
    return result


def outbox(app: FastAPI, event_type: str | None = None) -> list[OutboxEvent]:
    with app.state.session_factory() as session:
        query = select(OutboxEvent).order_by(OutboxEvent.sequence)
        if event_type:
            query = query.where(OutboxEvent.event_type == event_type)
        return list(session.scalars(query))


class FakeProducer:
    """confluent_kafka.Producer stand-in: records messages; can simulate an outage."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict[str, Any]] = []
        self._pending: list[tuple[Any, Any]] = []

    def produce(self, topic, value, key, headers, on_delivery) -> None:  # type: ignore[no-untyped-def]
        # Like librdkafka: a delivery report does not carry the message headers.
        message = _Message(topic, value, key, None)  # type: ignore[arg-type]
        self._pending.append((on_delivery, message))

    def flush(self, timeout: float) -> int:
        for callback, message in self._pending:
            if self.fail:
                callback("broker down", message)
            else:
                self.sent.append(
                    {
                        "topic": message.topic(),
                        "key": message.key(),
                        "value": json.loads(message.value()),
                    }
                )
                callback(None, message)
        self._pending.clear()
        return 0


class _Message:
    def __init__(
        self,
        topic: str,
        value: bytes,
        key: bytes,
        headers: list[tuple[str, bytes]],
        offset: int = 0,
    ) -> None:
        self._topic, self._value, self._key, self._headers, self._offset = (
            topic,
            value,
            key,
            headers,
            offset,
        )

    def topic(self) -> str:
        return self._topic

    def value(self) -> bytes:
        return self._value

    def key(self) -> bytes:
        return self._key

    def headers(self) -> list[tuple[str, bytes]]:
        return self._headers

    def error(self) -> None:
        return None

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return self._offset


class FakeConsumer:
    def __init__(self, messages: list[bytes]) -> None:
        self.queue = [
            _Message("runcloud.activities", value, b"k", [], offset)
            for offset, value in enumerate(messages)
        ]
        self.position = 0
        self.committed: list[int] = []
        self.seeks: list[int] = []

    def consume(self, num_messages: int, timeout: float) -> list[Any]:
        batch = self.queue[self.position : self.position + num_messages]
        self.position += len(batch)
        return batch

    def commit(self, message: Any, asynchronous: bool) -> None:
        self.committed.append(message.offset())

    def seek(self, partition: Any) -> None:
        self.seeks.append(partition.offset)
        self.position = partition.offset

    def close(self) -> None:
        pass


def activity_event(
    user_key: str,
    *,
    activity_id: uuid.UUID | None = None,
    local_date: date,
    distance_m: float,
    duration_s: float = 1800,
    event_type: str = "activity.imported",
    occurred_at: datetime | None = None,
    event_id: uuid.UUID | None = None,
) -> bytes:
    activity_id = activity_id or uuid.uuid4()
    payload: dict[str, Any] = (
        {"activity_id": str(activity_id), "source": "garmin"}
        if event_type == "activity.deleted"
        else {
            "activity": {
                "activity_id": str(activity_id),
                "source": "garmin",
                "external_id": "1",
                "activity_type": "running",
                "start_time": f"{local_date.isoformat()}T07:00:00+00:00",
                "local_date": local_date.isoformat(),
                "utc_offset_minutes": 0,
                "distance_m": distance_m,
                "moving_duration_s": duration_s,
                "elapsed_duration_s": duration_s + 20,
                "average_pace_s_per_km": duration_s / (distance_m / 1000) if distance_m else None,
                "average_heart_rate": 150,
                "max_heart_rate": 170,
                "elevation_gain_m": 10,
                "calories": 500,
            }
        }
    )
    return json.dumps(
        {
            "envelope_version": 1,
            "event_id": str(event_id or uuid.uuid4()),
            "event_type": event_type,
            "schema_version": 1,
            "occurred_at": (occurred_at or datetime.now(UTC)).isoformat(),
            "producer": "activity-service",
            "correlation_id": "test-correlation",
            "causation_id": None,
            "user_id": user_key,
            "aggregate_id": str(activity_id),
            "payload": payload,
        }
    ).encode()


def shift_plan_to_today(app: FastAPI, plan_id: str, workout_date: str) -> None:
    """Test helper: rewrites dates of a whole plan stream so `workout_date` becomes today.

    It bypasses the append-only trigger on purpose (test setup only) and rebuilds projections.
    """
    delta = (today() - date.fromisoformat(workout_date)).days
    with app.state.session_factory() as session:
        session.execute(text("ALTER TABLE plan_events DISABLE TRIGGER plan_events_append_only"))
        for row in session.scalars(select(PlanEvent).where(PlanEvent.aggregate_id == plan_id)):
            raw = json.dumps(row.payload)
            for value in sorted(set(_dates(row.payload)), reverse=delta > 0):
                shifted = (date.fromisoformat(value) + timedelta(days=delta)).isoformat()
                raw = raw.replace(f'"{value}"', f'"{shifted}"')
            session.execute(
                update(PlanEvent)
                .where(PlanEvent.event_id == row.event_id)
                .values(payload=json.loads(raw))
            )
        session.execute(text("ALTER TABLE plan_events ENABLE TRIGGER plan_events_append_only"))
        projections.rebuild(session, plan_id)
        session.commit()


def _dates(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for item in value.values():
            found.extend(_dates(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_dates(item))
    elif isinstance(value, str) and len(value) == 10 and value[4] == "-" and value[7] == "-":
        found.append(value)
    return found
