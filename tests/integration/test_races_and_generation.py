"""Race goals and AI plan generation against PostgreSQL (TEST_DATABASE_URL).

The User and Activity services are stubbed at the HTTP level (token relay is checked); the LLM
is the deterministic mock or a scripted provider. No paid calls.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.db.models import GenerationJob
from app.providers.base import GenerationRequest, ProviderError, ProviderResult
from app.providers.mock import MockProvider, build_proposal
from app.services import generation
from tests.integration.helpers import (
    StubServices,
    create_race,
    generate_draft,
    run_jobs,
    run_record,
    today,
)

pytestmark = pytest.mark.integration


# ------------------------------------------------------------------------------------- races
def test_race_goal_lifecycle(api: TestClient, make_user) -> None:
    user = make_user()
    race = create_race(api, user, distance="half_marathon", target_time_s=6300)
    assert race["distance_m"] == 21097.5
    assert race["target_pace_s_per_km"] == pytest.approx(298.6, abs=0.1)
    assert api.get("/v1/races/active", headers=user.headers).json()["id"] == race["id"]

    patched = api.patch(
        f"/v1/races/{race['id']}",
        json={"target_time_s": 6000, "name": "Spring half"},
        headers=user.headers,
    )
    assert patched.status_code == 200
    assert patched.json()["target_time_s"] == 6000
    assert patched.json()["updated_at"] > race["updated_at"]


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"race_date": "2020-01-01"}, "past"),
        ({"distance": "custom"}, "custom_distance_m"),
        ({"distance": "custom", "custom_distance_m": -5}, "greater than or equal"),
        ({"distance": "10k", "custom_distance_m": 10000}, "custom_distance_m"),
        ({"distance": "marathon", "target_time_s": 3600}, "plausible"),
        ({"target_time_s": 0}, "greater than"),
        ({"target_time_s": 100000}, "not walking"),
        ({"target_time_s": 200000}, "less than or equal"),
    ],
)
def test_invalid_race_goals_are_rejected(
    api: TestClient, make_user, body: dict[str, Any], fragment: str
) -> None:
    user = make_user()
    payload = {
        "distance": "10k",
        "race_date": (today() + timedelta(days=60)).isoformat(),
        "target_time_s": 3000,
        **body,
    }
    response = api.post("/v1/races", json=payload, headers=user.headers)
    assert response.status_code == 422
    assert fragment in response.text


def test_only_one_active_race_goal(api: TestClient, make_user) -> None:
    user = make_user()
    first = create_race(api, user)
    second = api.post(
        "/v1/races",
        json={
            "distance": "5k",
            "race_date": (today() + timedelta(days=30)).isoformat(),
            "target_time_s": 1500,
        },
        headers=user.headers,
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "active_race_exists"

    replaced = create_race(api, user, distance="5k", target_time_s=1500, replace_active=True)
    races = api.get("/v1/races", headers=user.headers).json()
    assert {r["id"]: r["status"] for r in races} == {
        replaced["id"]: "active",
        first["id"]: "archived",
    }
    # History stays readable, but only the active goal can change.
    assert api.get(f"/v1/races/{first['id']}", headers=user.headers).status_code == 200
    assert (
        api.patch(f"/v1/races/{first['id']}", json={"name": "x"}, headers=user.headers).status_code
        == 409
    )


def test_race_goals_are_isolated_between_users(api: TestClient, make_user) -> None:
    owner, other = make_user(), make_user()
    race = create_race(api, owner)
    assert api.get(f"/v1/races/{race['id']}", headers=other.headers).status_code == 404
    assert (
        api.patch(f"/v1/races/{race['id']}", json={"name": "x"}, headers=other.headers).status_code
        == 404
    )
    assert api.get("/v1/races", headers=other.headers).json() == []
    assert api.get("/v1/races", headers={}).status_code == 401


# -------------------------------------------------------------------------------- generation
def test_generation_runs_asynchronously_and_produces_a_valid_draft(
    api: TestClient, app: FastAPI, make_user, services: StubServices
) -> None:
    user = make_user()
    services.user(user.object_id).activities = [
        run_record(today() - timedelta(days=d), 8000, 2700) for d in (2, 4, 6, 9, 11, 13, 16)
    ]
    create_race(api, user, weeks=12)
    response = api.post(
        "/v1/plans/generate", json={"time_zone": "Europe/Ljubljana"}, headers=user.headers
    )
    assert response.status_code == 202
    job = response.json()
    assert job["status"] == "queued" and job["draft_id"] is None

    # Context came from the other services with the caller's own token (relay).
    paths = {r.url.path for r in services.requests}
    assert paths == {"/v1/me/preferences", "/v1/me/unavailability", "/v1/activities"}
    assert all(
        r.headers["authorization"] == user.headers["Authorization"] for r in services.requests
    )

    assert run_jobs(app) == ["completed"]
    job = api.get(f"/v1/plans/jobs/{job['id']}", headers=user.headers).json()
    assert job["status"] == "completed"
    assert job["provider"] == "mock" and job["model"] == "runcloud-mock-planner-v1"
    assert job["attempt_log"][0]["outcome"] == "valid"
    assert "running coach" not in json.dumps(job["attempt_log"]).lower()  # no prompt text

    draft = api.get(f"/v1/plans/drafts/{job['draft_id']}", headers=user.headers).json()
    assert draft["status"] == "pending" and draft["stale_reason"] is None
    assert draft["time_zone"] == "Europe/Ljubljana"
    assert draft["workouts"][-1]["type"] == "race"
    assert draft["workouts"][-1]["date"] == draft["end_date"]
    assert all(
        w["date"] > today().isoformat() or w["date"] == draft["start_date"]
        for w in draft["workouts"]
    )
    types = {w["type"] for w in draft["workouts"]}
    assert {"easy", "long", "race"} <= types
    assert len(draft["weeks"]) >= 12 and draft["total_distance_m"] > 0
    intervals = [w for w in draft["workouts"] if w["type"] == "intervals"]
    assert intervals and intervals[0]["segments"][1]["repetitions"] >= 3


def test_users_without_history_can_generate_with_a_warning(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    draft = generate_draft(api, app, user)
    codes = {w["code"] for w in draft["warnings"]}
    assert "no_recent_history" in codes


def test_short_preparation_window_gives_a_warning(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    create_race(api, user, weeks=5, distance="half_marathon", target_time_s=7200)
    draft = generate_draft(api, app, user)
    assert "short_preparation" in {w["code"] for w in draft["warnings"]}


@pytest.mark.parametrize(
    ("preferences", "unavailability", "code"),
    [
        (
            {"training_days": [], "long_run_day": None, "weekly_run_count": None},
            [],
            "no_training_days",
        ),
        (
            {"training_days": [1, 2], "long_run_day": 7, "weekly_run_count": 2},
            [],
            "long_run_day_not_training_day",
        ),
        (
            {"training_days": [1, 2], "long_run_day": 2, "weekly_run_count": 4},
            [],
            "too_many_runs_per_week",
        ),
        ({}, "race", "race_during_unavailability"),
        ({}, "everything", "no_available_days"),
    ],
)
def test_contradictory_or_impossible_settings_are_reported(
    api: TestClient,
    make_user,
    services: StubServices,
    preferences: dict[str, Any],
    unavailability: Any,
    code: str,
) -> None:
    user = make_user()
    race = create_race(api, user, weeks=6)
    data = services.user(user.object_id)
    data.preferences.update(preferences)
    if unavailability == "race":
        data.unavailability = [{"start_date": race["race_date"], "end_date": race["race_date"]}]
    elif unavailability == "everything":
        data.unavailability = [
            {
                "start_date": today().isoformat(),
                # The whole preparation up to the day before the race (not a fixed number of
                # days, which would leave training days free on some weekdays).
                "end_date": (date.fromisoformat(race["race_date"]) - timedelta(days=1)).isoformat(),
            }
        ]
    response = api.post("/v1/plans/generate", json={}, headers=user.headers)
    assert response.status_code == 422
    body = response.json()["error"]
    assert body["code"] == "context_invalid"
    assert code in {issue["code"] for issue in body["details"]}


def test_duplicate_generation_requests(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    create_race(api, user)
    headers = {**user.headers, "Idempotency-Key": "gen-1"}
    first = api.post("/v1/plans/generate", json={}, headers=headers)
    again = api.post("/v1/plans/generate", json={}, headers=headers)
    assert first.status_code == 202 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"]

    other_body = api.post("/v1/plans/generate", json={"time_zone": "Asia/Tokyo"}, headers=headers)
    assert other_body.status_code == 409
    assert other_body.json()["error"]["code"] == "idempotency_conflict"

    parallel = api.post("/v1/plans/generate", json={}, headers=user.headers)
    assert parallel.status_code == 409
    assert parallel.json()["error"]["code"] == "generation_in_progress"
    assert run_jobs(app) == ["completed"]


def test_generation_frequency_is_limited(api: TestClient, app: FastAPI, make_user) -> None:
    app.state.settings.generation_daily_limit = 1
    user = make_user()
    create_race(api, user)
    assert api.post("/v1/plans/generate", json={}, headers=user.headers).status_code == 202
    run_jobs(app)
    limited = api.post("/v1/plans/generate", json={}, headers=user.headers)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "generation_limit"


def test_dependency_outage_is_reported_not_hidden(
    api: TestClient, make_user, services: StubServices
) -> None:
    user = make_user()
    create_race(api, user)
    services.fail_with = 500
    response = api.post("/v1/plans/generate", json={}, headers=user.headers)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "dependency_error"


# ------------------------------------------------------------------ provider failure handling
class ScriptedProvider:
    """Returns scripted outputs (text, or a ProviderError to raise) in order."""

    name = "scripted"
    model = "scripted-1"

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[GenerationRequest] = []

    def generate(self, request: GenerationRequest) -> ProviderResult:
        self.requests.append(request)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        text = item(request) if callable(item) else item
        return ProviderResult(text=text, provider=self.name, model=self.model)


def valid_output(request: GenerationRequest) -> str:
    return json.dumps(build_proposal(request.context))


def _start(api: TestClient, user, **race: Any) -> str:
    create_race(api, user, **race)
    response = api.post("/v1/plans/generate", json={}, headers=user.headers)
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _job(api: TestClient, user, job_id: str) -> dict[str, Any]:
    return api.get(f"/v1/plans/jobs/{job_id}", headers=user.headers).json()


def test_invalid_llm_json_is_repaired_with_the_validation_feedback(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    job_id = _start(api, user)
    provider = ScriptedProvider(["this is not json {", valid_output])
    assert run_jobs(app, provider) == ["completed"]
    job = _job(api, user, job_id)
    assert [a["outcome"] for a in job["attempt_log"]] == ["invalid", "valid"]
    first, repair = provider.requests[0].messages, provider.requests[1].messages
    # The original prompt plus the validator's feedback; the rejected answer is not resent, so
    # repair requests stay as small as the first one (provider token-per-minute limits).
    assert repair[:-1] == first and "not valid JSON" in repair[-1].content
    assert all(m.role != "assistant" for m in repair)
    assert "this is not json" not in " ".join(m.content for m in repair)


def _with(request: GenerationRequest, change) -> str:  # type: ignore[no-untyped-def]
    proposal = build_proposal(request.context)
    change(proposal)
    return json.dumps(proposal)


def _double_volume(proposal: dict[str, Any]) -> None:
    for workout in proposal["workouts"]:
        if workout["type"] not in ("race", "rest"):
            workout["distance_km"] = workout["distance_km"] * 3


def _conflicting_dates(proposal: dict[str, Any]) -> None:
    runs = [w for w in proposal["workouts"] if w["type"] == "easy"]
    runs[1]["date"] = runs[0]["date"]


def _bad_structure(proposal: dict[str, Any]) -> None:
    interval = next(w for w in proposal["workouts"] if w["type"] in ("intervals", "tempo"))
    interval["segments"][0]["order"] = 3
    interval["pace_fast_s_per_km"] = 500
    interval["pace_slow_s_per_km"] = 400


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_double_volume, "weekly_increase"),
        (_conflicting_dates, "duplicate_date"),
        (_bad_structure, "invalid_workout"),
    ],
)
def test_invalid_plans_are_rejected_after_bounded_repairs(
    api: TestClient, app: FastAPI, make_user, change, code: str
) -> None:
    user = make_user()
    job_id = _start(api, user, weeks=10)
    attempts = app.state.settings.generation_repair_attempts + 1
    provider = ScriptedProvider([lambda r, c=change: _with(r, c)] * attempts)
    assert run_jobs(app, provider) == ["failed"]
    job = _job(api, user, job_id)
    assert job["status"] == "failed" and job["draft_id"] is None
    assert job["error"]["code"] == "plan_invalid"
    assert code in {issue["code"] for issue in job["error"]["details"]}
    assert len(provider.requests) == attempts  # bounded: no endless repairs
    assert api.get("/v1/plans/drafts", headers=user.headers).json() == []


def test_provider_timeout_is_retried_with_backoff(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    job_id = _start(api, user)
    timeout = ProviderError("provider_timeout", "No answer within 120 s.", transient=True)
    provider = ScriptedProvider([timeout, valid_output])
    assert run_jobs(app, provider, rounds=1) == ["retry_pending"]
    job = _job(api, user, job_id)
    assert job["status"] == "retry_pending" and job["next_attempt_at"] is not None
    assert job["error"]["code"] == "provider_timeout"
    assert run_jobs(app, provider) == ["completed"]
    assert _job(api, user, job_id)["attempts"] == 2


def test_retry_exhaustion_fails_the_job(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    job_id = _start(api, user)
    limited = ProviderError("rate_limited", "Rate limit reached.", transient=True, retry_after=1)
    provider = ScriptedProvider([limited] * 5)
    assert run_jobs(app, provider) == ["retry_pending", "retry_pending", "failed"]
    job = _job(api, user, job_id)
    assert job["status"] == "failed" and job["error"]["code"] == "rate_limited"
    assert "Gave up after 3 attempt(s)" in job["error"]["message"]


def test_configuration_errors_are_not_retried(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    job_id = _start(api, user)
    auth = ProviderError("provider_auth", "The LLM provider rejected the API key.", transient=False)
    assert run_jobs(app, ScriptedProvider([auth])) == ["failed"]
    assert _job(api, user, job_id)["error"]["code"] == "provider_auth"


def test_cancelled_job_is_not_completed_by_a_running_worker(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    job_id = _start(api, user)

    def cancel_meanwhile(request: GenerationRequest) -> str:
        assert api.delete(f"/v1/plans/jobs/{job_id}", headers=user.headers).status_code == 200
        return valid_output(request)

    assert run_jobs(app, ScriptedProvider([cancel_meanwhile])) == ["lost"]
    job = _job(api, user, job_id)
    assert job["status"] == "cancelled" and job["draft_id"] is None


def test_interrupted_job_is_recovered(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    job_id = _start(api, user)
    with app.state.session_factory() as session:
        claimed = generation.claim_next(session, app.state.settings)
        assert str(claimed) == job_id
        # The worker "dies": its lease expires.
        session.execute(
            update(GenerationJob).values(
                locked_until=GenerationJob.locked_until - timedelta(hours=1)
            )
        )
        session.commit()
        assert generation.recover_expired(session, app.state.settings) == 1
    assert _job(api, user, job_id)["status"] == "retry_pending"
    assert run_jobs(app) == ["completed"]


def test_concurrent_llm_requests_are_bounded(api: TestClient, app: FastAPI, make_user) -> None:
    app.state.settings.llm_max_concurrent = 1
    first, second = make_user(), make_user()
    _start(api, first)
    _start(api, second)
    with app.state.session_factory() as session:
        assert generation.claim_next(session, app.state.settings) is not None
        assert generation.claim_next(session, app.state.settings) is None  # bound reached


def test_jobs_and_drafts_are_isolated_between_users(
    api: TestClient, app: FastAPI, make_user
) -> None:
    owner, other = make_user(), make_user()
    draft = generate_draft(api, app, owner)
    assert api.get(f"/v1/plans/jobs/{draft['job_id']}", headers=other.headers).status_code == 404
    assert api.get(f"/v1/plans/drafts/{draft['id']}", headers=other.headers).status_code == 404
    accepted = api.post(f"/v1/plans/drafts/{draft['id']}/accept", json={}, headers=other.headers)
    assert accepted.status_code == 404


def test_mock_provider_is_deterministic(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    _start(api, user)
    with app.state.session_factory() as session:
        job = session.query(GenerationJob).one()
        from app.domain.context import TrainingContext

        context = TrainingContext.model_validate(job.input_snapshot["context"])
    request = GenerationRequest(context=context, messages=[], schema={})
    assert MockProvider().generate(request).text == MockProvider().generate(request).text
    assert uuid.UUID(job.id.hex)  # job ids are real UUIDs


def test_worker_whose_job_was_taken_over_writes_nothing(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    job_id = _start(api, user)
    claimed: list[Any] = []

    def slow_worker_output(request: GenerationRequest) -> str:
        # While this worker is "slow", its lease expires and another worker takes the job.
        with app.state.session_factory() as session:
            session.execute(
                update(GenerationJob).values(
                    locked_until=GenerationJob.locked_until - timedelta(hours=1)
                )
            )
            session.commit()
            generation.recover_expired(session, app.state.settings)
            session.execute(update(GenerationJob).values(next_attempt_at=GenerationJob.created_at))
            session.commit()
            # The new owner holds the job (still running) when the old worker returns.
            claimed.append(generation.claim_next(session, app.state.settings))
        return valid_output(request)

    assert run_jobs(app, ScriptedProvider([slow_worker_output]), rounds=1) == ["lost"]
    assert _job(api, user, job_id)["status"] == "running"  # the old worker wrote nothing
    assert api.get("/v1/plans/drafts", headers=user.headers).json() == []
    with app.state.session_factory() as session:
        outcome = generation.run_job(session, app.state.settings, claimed[0], MockProvider())
    assert outcome == "completed"
    job = _job(api, user, job_id)
    assert job["status"] == "completed" and job["attempts"] == 2
    assert len(api.get("/v1/plans/drafts", headers=user.headers).json()) == 1
