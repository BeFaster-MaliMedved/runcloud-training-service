"""Internal AI Coach proposal API: validation, preview, idempotent application, staleness,
authorization and event sourcing (PostgreSQL via TEST_DATABASE_URL)."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import AppliedProposal, PlanEvent
from app.domain.events import replay
from app.services import eventstore, queries
from tests.integration.helpers import (
    COACH_TOKEN,
    accept,
    active_plan,
    generate_draft,
    outbox,
    plan_workouts,
    shift_plan_to_today,
    today,
)

pytestmark = pytest.mark.integration


def _setup(api: TestClient, app: FastAPI, user) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    draft = generate_draft(api, app, user)
    accept(api, user, draft["id"])
    plan = active_plan(api, user)
    return plan, plan_workouts(api, user, plan)


def _future(workouts: list[dict[str, Any]], kind: str | None = None) -> list[dict[str, Any]]:
    return [w for w in workouts if w["editable"] and (kind is None or w["type"] == kind)]


def _free_day(plan: dict[str, Any], workouts: list[dict[str, Any]], near: str) -> str:
    """A free future day close to `near` (before the race)."""
    taken = {w["date"] for w in workouts}
    race = date.fromisoformat(plan["race"]["race_date"])
    start = date.fromisoformat(near)
    for delta in (1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6):
        day = start + timedelta(days=delta)
        if day.isoformat() not in taken and today() < day < race:
            return day.isoformat()
    raise AssertionError("no free day")


def _free_day_in_week(plan: dict[str, Any], workouts: list[dict[str, Any]], near: str) -> str:
    """A free future day in the same ISO week as `near`: moving or adding a workout there does
    not shift load between weeks, so the result does not depend on today's weekday."""
    taken = {w["date"] for w in workouts}
    race = date.fromisoformat(plan["race"]["race_date"])
    anchor = date.fromisoformat(near)
    monday = anchor - timedelta(days=anchor.weekday())
    days = sorted((monday + timedelta(days=n) for n in range(7)), key=lambda d: abs(d - anchor))
    for day in days:
        if day.isoformat() not in taken and today() < day < race:
            return day.isoformat()
    raise AssertionError("no free day in that week")


def _body(plan: dict[str, Any], operations: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "proposal_id": str(uuid.uuid4()),
        "plan_id": plan["id"],
        "base_version": plan["version"],
        "operations": operations,
        "origin": {"conversation_id": str(uuid.uuid4()), "source_message_id": str(uuid.uuid4())},
        **extra,
    }


def _headers(user, token: str | None = COACH_TOKEN) -> dict[str, str]:
    headers = dict(user.headers)
    if token is not None:
        headers["X-Internal-Token"] = token
    return headers


def _validate(api: TestClient, user, body: dict[str, Any]):
    return api.post("/internal/v1/proposals/validate", json=body, headers=_headers(user))


def _apply(api: TestClient, user, body: dict[str, Any]):
    applied = {**body, "approved_at": datetime.now(UTC).isoformat()}
    return api.post("/internal/v1/proposals/apply", json=applied, headers=_headers(user))


def _codes(result: dict[str, Any], key: str = "errors") -> set[str]:
    return {issue["code"] for issue in result[key]}


def _events(app: FastAPI, plan_id: str) -> list[PlanEvent]:
    with app.state.session_factory() as session:
        return list(
            session.scalars(
                select(PlanEvent)
                .where(PlanEvent.aggregate_id == uuid.UUID(plan_id))
                .order_by(PlanEvent.aggregate_version)
            )
        )


# ---------------------------------------------------------------------------------- validation
def test_valid_single_change_preview_saves_nothing(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[1]
    target = _free_day(plan, workouts, easy["date"])
    body = _body(plan, [{"op": "reschedule", "workout_id": easy["id"], "new_date": target}])
    response = _validate(api, user, body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["valid"] is True, result["errors"]
    assert result["current_version"] == plan["version"]
    [change] = result["changes"]
    assert change["op"] == "reschedule"
    assert change["before"]["date"] == easy["date"]
    assert change["after"]["date"] == target
    # A preview changes nothing.
    assert active_plan(api, user)["version"] == plan["version"]
    assert len(_events(app, plan["id"])) == plan["version"]


def test_valid_multi_workout_change(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    hard = _future(workouts, "tempo")[0] if _future(workouts, "tempo") else None
    hard = hard or _future(workouts, "intervals")[0]
    easy = next(w for w in _future(workouts, "easy") if w["date"] != hard["date"])
    body = _body(
        plan,
        [
            {
                "op": "replace",
                "workout_id": hard["id"],
                "workout": {"type": "easy", "distance_m": 5000},
            },
            {
                "op": "update",
                "workout_id": easy["id"],
                "changes": {"distance_m": easy["distance_m"] * 0.8},
            },
        ],
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is True, result["errors"]
    assert {c["op"] for c in result["changes"]} == {"replace", "update"}
    replaced = next(c for c in result["changes"] if c["op"] == "replace")
    assert replaced["after"]["type"] == "easy" and replaced["after"]["intensity"] == "easy"
    assert replaced["after"]["date"] == hard["date"]


def test_replace_with_rest_day_and_remove(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    first, second = _future(workouts, "easy")[:2]
    body = _body(
        plan,
        [
            {"op": "replace", "workout_id": first["id"], "workout": {"type": "rest"}},
            {"op": "remove", "workout_id": second["id"]},
        ],
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is True, result["errors"]
    rest = next(c for c in result["changes"] if c["op"] == "replace")["after"]
    assert rest["type"] == "rest" and rest["distance_m"] is None and rest["intensity"] == "rest"
    removed = next(c for c in result["changes"] if c["op"] == "remove")
    assert removed["after"] is None


@pytest.mark.parametrize("where", ["past", "after_race"])
def test_invalid_dates(api, app, make_user, where: str) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    race = date.fromisoformat(plan["race"]["race_date"])
    day = today() - timedelta(days=1) if where == "past" else race + timedelta(days=1)
    body = _body(
        plan, [{"op": "reschedule", "workout_id": easy["id"], "new_date": day.isoformat()}]
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is False
    assert _codes(result) & {"date_in_past", "after_race"}


def test_scheduling_conflict(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    first, second = _future(workouts, "easy")[:2]
    body = _body(
        plan, [{"op": "reschedule", "workout_id": first["id"], "new_date": second["date"]}]
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is False
    assert "duplicate_date" in _codes(result)


def test_completed_workout_cannot_be_changed(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    first = _future(workouts)[0]
    shift_plan_to_today(app, plan["id"], first["date"])
    done = api.post(
        f"/v1/plans/{plan['id']}/workouts/{first['id']}/complete",
        json={"expected_version": plan["version"]},
        headers=user.headers,
    ).json()
    plan["version"] = done["version"]
    body = _body(plan, [{"op": "update", "workout_id": first["id"], "changes": {"title": "Again"}}])
    result = _validate(api, user, body).json()
    assert result["valid"] is False
    assert _codes(result) == {"workout_locked"}


def test_race_and_unknown_workouts_are_rejected(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    race = next(w for w in workouts if w["type"] == "race")
    body = _body(
        plan,
        [
            {"op": "remove", "workout_id": race["id"]},
            {"op": "remove", "workout_id": str(uuid.uuid4())},
        ],
    )
    result = _validate(api, user, body).json()
    assert _codes(result) == {"workout_locked", "unknown_workout"}


def test_invalid_pace(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    # A schema-valid pace that is far faster than the goal pace (5:00/km): blocked.
    body = _body(
        plan,
        [
            {
                "op": "update",
                "workout_id": easy["id"],
                "changes": {"pace": {"min_s_per_km": 200, "max_s_per_km": 220}},
            }
        ],
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is False
    assert {"pace_too_aggressive", "easy_pace_too_fast"} <= _codes(result)
    # Out of range or reversed paces fail the schema itself.
    body["operations"][0]["changes"]["pace"] = {"min_s_per_km": 400, "max_s_per_km": 300}
    assert _validate(api, user, body).status_code == 422


def test_excessive_volume_change_is_an_error_for_ai(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[2]
    body = _body(
        plan,
        [{"op": "update", "workout_id": easy["id"], "changes": {"distance_m": 30000}}],
    )
    result = _validate(api, user, body).json()
    assert result["valid"] is False
    assert _codes(result) & {"weekly_increase", "long_run_jump", "multiple_long_runs"}
    # The same change as a manual edit is the user's decision: only warnings.
    manual = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy['id']}",
        params={"dry_run": True},
        json={"expected_version": plan["version"], "distance_m": 30000},
        headers=user.headers,
    )
    assert manual.status_code == 200, manual.text


def test_replace_must_be_easier(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    body = _body(
        plan,
        [
            {
                "op": "replace",
                "workout_id": easy["id"],
                "workout": {"type": "tempo", "distance_m": 6000},
            }
        ],
    )
    assert _codes(_validate(api, user, body).json()) == {"replace_not_easier"}


def test_schema_is_strict(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    bad = [
        [{"op": "delete_plan"}],
        [{"op": "remove", "workout_id": easy["id"], "sql": "DROP TABLE"}],
        [{"op": "update", "workout_id": easy["id"], "changes": {}}],
        [],
    ]
    for operations in bad:
        assert _validate(api, user, _body(plan, operations)).status_code == 422
    body = _body(plan, [{"op": "remove", "workout_id": easy["id"]}], schema_version=2)
    assert _validate(api, user, body).status_code == 422


def test_wrong_plan_version_is_stale(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    body = _body(
        plan, [{"op": "remove", "workout_id": easy["id"]}], base_version=plan["version"] - 1
    )
    response = _validate(api, user, body)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "stale_proposal"
    assert error["details"]["current_version"] == plan["version"]


# ------------------------------------------------------------------------------- authorization
def test_internal_endpoints_need_the_coach_secret_and_the_user(api, app, make_user) -> None:
    user, other = make_user(), make_user()
    plan, workouts = _setup(api, app, user)
    body = _body(plan, [{"op": "remove", "workout_id": _future(workouts)[0]["id"]}])
    url = "/internal/v1/proposals/validate"
    # A user token alone cannot impersonate the AI Coach.
    assert api.post(url, json=body, headers=_headers(user, None)).status_code == 401
    assert api.post(url, json=body, headers=_headers(user, "wrong" * 10)).status_code == 401
    # The coach secret alone is not a user.
    assert api.post(url, json=body, headers={"X-Internal-Token": COACH_TOKEN}).status_code == 401
    # Another user's plan does not exist for this user.
    response = api.post(url, json=body, headers=_headers(other))
    assert response.status_code == 404
    response = _apply(api, other, body)
    assert response.status_code == 404
    assert active_plan(api, user)["version"] == plan["version"]


def test_internal_endpoints_are_off_without_a_configured_secret(
    database_url, make_settings, idp, services, make_user
) -> None:
    import httpx

    from app.main import create_app

    settings = make_settings(database_url=database_url)
    application = create_app(
        settings, auth_transport=idp.transport(), services_transport=httpx.MockTransport(services)
    )
    user = make_user()
    with TestClient(application) as client:
        response = client.post("/internal/v1/proposals/validate", json={}, headers=_headers(user))
    assert response.status_code == 503


# -------------------------------------------------------------------------------- application
def test_apply_creates_one_event_and_a_new_version(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    # Load-neutral on any weekday: the reschedule stays in its week, and the added 3 km
    # shakeout is offset by shortening `second` (same week) by 3 km.
    candidates = [w for w in _future(workouts, "easy") if (w["distance_m"] or 0) >= 6000]
    first, second = candidates[:2]
    target = _free_day_in_week(plan, workouts, first["date"])
    shakeout_day = _free_day_in_week(plan, [*workouts, {"date": target}], second["date"])
    body = _body(
        plan,
        [
            {"op": "reschedule", "workout_id": first["id"], "new_date": target},
            {
                "op": "update",
                "workout_id": second["id"],
                "changes": {
                    "description": "Keep it relaxed.",
                    "distance_m": second["distance_m"] - 3000,
                },
            },
            {
                "op": "add",
                "workout": {
                    "date": shakeout_day,
                    "type": "recovery",
                    "title": "Shakeout",
                    "distance_m": 3000,
                    "intensity": "easy",
                },
            },
        ],
    )
    before = _events(app, plan["id"])
    preview = _validate(api, user, body).json()
    assert preview["valid"], preview["errors"]
    response = _apply(api, user, body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "applied"
    assert result["applied_version"] == plan["version"] + 1

    after = _events(app, plan["id"])
    assert len(after) == len(before) + 1
    event = after[-1]
    assert event.event_type == "plan.proposal_applied"
    assert event.payload["proposal_id"] == body["proposal_id"]
    assert event.payload["origin"] == "ai_coach"
    assert event.payload["conversation_id"] == body["origin"]["conversation_id"]
    assert event.payload["previous_version"] == plan["version"]
    assert event.causation_id == body["proposal_id"]
    # Historical events are unchanged.
    assert [(e.event_id, e.payload) for e in after[:-1]] == [
        (e.event_id, e.payload) for e in before
    ]

    # Projections show exactly the previewed result; the added workout keeps its preview id.
    calendar = {w["id"]: w for w in plan_workouts(api, user, active_plan(api, user))}
    assert calendar[first["id"]]["date"] == target
    assert calendar[second["id"]]["description"] == "Keep it relaxed."
    added = next(c for c in preview["changes"] if c["op"] == "add")
    assert calendar[added["workout_id"]]["title"] == "Shakeout"

    # Replaying the stream reconstructs the projected plan.
    with app.state.session_factory() as session:
        rows = eventstore.load_events(session, uuid.UUID(plan["id"]))
        replayed = replay([eventstore.recorded(row) for row in rows])
        assert replayed.version == result["applied_version"]
        projected = queries.plan_out(
            queries.get_plan_view(session, user.user_key, replayed.plan_id)
        )
        assert projected.version == replayed.version
    assert {str(i) for i in replayed.workouts} == set(calendar)

    # History says who changed it; Kafka gets the event without any prompt or token.
    versions = api.get(f"/v1/plans/{plan['id']}/versions", headers=user.headers).json()
    assert "AI Coach proposal applied" in versions[0]["description"]
    [message] = outbox(app, "plan.proposal_applied")
    envelope = str(message.envelope)
    assert message.topic == "runcloud.training-plans"
    assert "Bearer" not in envelope and COACH_TOKEN not in envelope


def test_apply_is_idempotent(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    body = _body(plan, [{"op": "remove", "workout_id": _future(workouts, "easy")[0]["id"]}])
    first = _apply(api, user, body).json()
    again = _apply(api, user, body)
    assert again.status_code == 200
    assert again.json()["status"] == "already_applied"
    assert again.json()["applied_version"] == first["applied_version"]
    assert active_plan(api, user)["version"] == plan["version"] + 1
    status = api.get(f"/internal/v1/proposals/{body['proposal_id']}", headers=_headers(user))
    assert status.json()["applied_version"] == first["applied_version"]
    unknown = api.get(f"/internal/v1/proposals/{uuid.uuid4()}", headers=_headers(user))
    assert unknown.status_code == 404
    other = api.get(f"/internal/v1/proposals/{body['proposal_id']}", headers=_headers(make_user()))
    assert other.status_code == 404


def test_concurrent_duplicate_application_applies_once(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    body = _body(plan, [{"op": "remove", "workout_id": _future(workouts, "easy")[0]["id"]}])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _apply(api, user, body), range(4)))
    assert {r.status_code for r in results} == {200}
    assert sorted(r.json()["status"] for r in results).count("applied") == 1
    assert active_plan(api, user)["version"] == plan["version"] + 1
    with app.state.session_factory() as session:
        assert len(session.scalars(select(AppliedProposal)).all()) == 1


def test_manual_edit_makes_the_proposal_stale(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    first, second = _future(workouts, "easy")[:2]
    body = _body(plan, [{"op": "remove", "workout_id": first["id"]}])
    assert _validate(api, user, body).json()["valid"]
    edited = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{second['id']}",
        json={"expected_version": plan["version"], "title": "My own change"},
        headers=user.headers,
    )
    assert edited.status_code == 200
    response = _apply(api, user, body)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_proposal"
    # The manual edit stays, nothing of the proposal was applied.
    calendar = {w["id"]: w for w in plan_workouts(api, user, plan)}
    assert first["id"] in calendar and calendar[second["id"]]["title"] == "My own change"


def test_invalid_proposal_is_not_applied(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    first, second = _future(workouts, "easy")[:2]
    body = _body(
        plan, [{"op": "reschedule", "workout_id": first["id"], "new_date": second["date"]}]
    )
    response = _apply(api, user, body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "plan_validation"
    assert active_plan(api, user)["version"] == plan["version"]
    assert outbox(app, "plan.proposal_applied") == []


def test_restore_after_an_applied_proposal(api, app, make_user) -> None:
    user = make_user()
    plan, workouts = _setup(api, app, user)
    easy = _future(workouts, "easy")[0]
    body = _body(plan, [{"op": "remove", "workout_id": easy["id"]}])
    applied = _apply(api, user, body).json()
    restored = api.post(
        f"/v1/plans/{plan['id']}/restore",
        json={"version": plan["version"], "expected_version": applied["applied_version"]},
        headers=user.headers,
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["version"] == applied["applied_version"] + 1
    calendar = {w["id"] for w in plan_workouts(api, user, plan)}
    assert easy["id"] in calendar
    types = [e.event_type for e in _events(app, plan["id"])]
    assert types[-2:] == ["plan.proposal_applied", "plan.restored"]
