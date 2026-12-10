"""Internal read-only plan snapshots for the Progress Service (analytics backfill/rebuild)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.integration.helpers import (
    COACH_TOKEN,
    PROGRESS_TOKEN,
    accept,
    active_plan,
    generate_draft,
    plan_workouts,
    today,
)

pytestmark = pytest.mark.integration
H = {"X-Internal-Token": PROGRESS_TOKEN}


def test_snapshots_match_the_event_sourced_state(api: TestClient, app: FastAPI, make_user) -> None:
    user, other = make_user(), make_user()
    first = generate_draft(api, app, user)
    accept(api, user, first["id"])
    old = active_plan(api, user)
    second = generate_draft(api, app, user)
    accept(api, user, second["id"], replace=True)  # replaces the first plan
    plan = active_plan(api, user)
    workouts = plan_workouts(api, user, plan)
    future = next(w for w in workouts if w["date"] > today().isoformat() and w["type"] != "race")
    removed = api.delete(
        f"/v1/plans/{plan['id']}/workouts/{future['id']}",
        params={"expected_version": plan["version"]},
        headers=user.headers,
    )
    assert removed.status_code == 200, removed.text
    generate_draft(api, app, other)

    body = api.get("/internal/v1/progress/plans", params={"user_key": user.user_key}, headers=H)
    assert body.status_code == 200, body.text
    snapshot = body.json()
    assert snapshot["user_key"] == user.user_key
    plans = {p["plan_id"]: p for p in snapshot["plans"]}
    assert set(plans) == {old["id"], plan["id"]}
    current, archived = plans[plan["id"]], plans[old["id"]]
    assert current["status"] == "active" and current["version"] == plan["version"] + 1
    assert current["activated_at"] is not None and current["ended_at"] is None
    assert archived["status"] == "archived" and archived["ended_at"] is not None
    ids = {w["workout_id"] for w in current["workouts"]}
    assert future["id"] not in ids and len(ids) == len(workouts) - 1
    sample = current["workouts"][0]
    assert set(sample) == {
        "workout_id",
        "date",
        "type",
        "title",
        "distance_m",
        "duration_s",
        "status",
        "completion",
    }

    third = make_user()
    accept(api, third, generate_draft(api, app, third)["id"])
    users = api.get("/internal/v1/progress/users", params={"limit": 1}, headers=H).json()
    assert len(users["user_keys"]) == 1 and users["next_after"] is not None
    rest = api.get(
        "/internal/v1/progress/users", params={"after": users["next_after"]}, headers=H
    ).json()
    # Only users with a plan (the other user has a draft only); sorted; complete.
    assert users["user_keys"] + rest["user_keys"] == sorted([user.user_key, third.user_key])
    assert rest["next_after"] is None


def test_needs_the_progress_secret(api: TestClient, make_user) -> None:
    user = make_user()
    for headers in ({}, {"X-Internal-Token": COACH_TOKEN}, user.headers):
        response = api.get(
            "/internal/v1/progress/plans", params={"user_key": user.user_key}, headers=headers
        )
        assert response.status_code == 401
    assert api.get("/internal/v1/progress/users", headers=H).status_code == 200


def test_off_without_a_configured_secret(database_url, make_settings, idp, services) -> None:
    from app.main import create_app

    application = create_app(
        make_settings(database_url=database_url),
        auth_transport=idp.transport(),
        services_transport=httpx.MockTransport(services),
    )
    with TestClient(application) as client:
        response = client.get("/internal/v1/progress/users", headers=H)
    assert response.status_code == 503 and response.json()["error"]["code"] == "not_configured"
