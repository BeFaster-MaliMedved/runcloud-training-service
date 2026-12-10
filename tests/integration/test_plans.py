"""Draft approval, calendar, workout editing, event sourcing, CQRS and restoration
(PostgreSQL via TEST_DATABASE_URL)."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.cli import snapshot, verify
from app.db.models import PlanDraft, PlanEvent, PlanVersionView, WorkoutView
from app.domain.events import NewEvent, PlanArchived, replay
from app.services import eventstore, projections
from tests.integration.helpers import (
    accept,
    active_plan,
    generate_draft,
    plan_workouts,
    shift_plan_to_today,
    today,
)

pytestmark = pytest.mark.integration


def _setup_plan(api: TestClient, app: FastAPI, user, **race: Any) -> dict[str, Any]:
    draft = generate_draft(api, app, user, **race)
    accept(api, user, draft["id"])
    return active_plan(api, user)


def _future(workouts: list[dict[str, Any]], kind: str | None = None) -> list[dict[str, Any]]:
    return [w for w in workouts if w["editable"] and (kind is None or w["type"] == kind)]


def _free_training_day(plan: dict[str, Any], workouts: list[dict[str, Any]], after: str) -> str:
    """A future day without a workout (every training day is used, so usually a Monday)."""
    taken = {w["date"] for w in workouts}
    day = date.fromisoformat(after) + timedelta(days=1)
    end = date.fromisoformat(plan["end_date"])
    while day < end - timedelta(days=2):
        if day.isoformat() not in taken and day > today():
            return day.isoformat()
        day += timedelta(days=1)
    raise AssertionError("no free day")


# ------------------------------------------------------------------------------ draft approval
def test_draft_must_be_accepted_explicitly(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    draft = generate_draft(api, app, user)
    assert api.get("/v1/plans/active", headers=user.headers).status_code == 404

    result = accept(api, user, draft["id"])
    assert result["created"] is True and result["version"] == 2
    plan = active_plan(api, user)
    assert plan["id"] == result["plan_id"] and plan["status"] == "active"
    assert plan["generated_by"]["provider"] == "mock"
    assert (
        api.get(f"/v1/plans/drafts/{draft['id']}", headers=user.headers).json()["status"]
        == "accepted"
    )

    again = accept(api, user, draft["id"])  # idempotent
    assert again == {**result, "created": False}
    assert len(api.get("/v1/plans", headers=user.headers).json()) == 1


def test_concurrent_acceptance_creates_one_plan(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    draft = generate_draft(api, app, user)

    def go(_: int) -> int:
        return api.post(
            f"/v1/plans/drafts/{draft['id']}/accept", json={}, headers=user.headers
        ).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(go, range(4)))
    assert codes == [200, 200, 200, 201]
    with app.state.session_factory() as session:
        streams = session.scalars(select(PlanEvent.aggregate_id).distinct()).all()
    assert len(streams) == 1


def test_replacing_an_active_plan_needs_confirmation(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    old = _setup_plan(api, app, user)
    new_draft = generate_draft(api, app, user)

    refused = api.post(f"/v1/plans/drafts/{new_draft['id']}/accept", json={}, headers=user.headers)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "active_plan_exists"
    assert refused.json()["error"]["details"]["active_plan_id"] == old["id"]

    result = accept(api, user, new_draft["id"], replace=True)
    plans = {p["id"]: p for p in api.get("/v1/plans", headers=user.headers).json()}
    assert plans[result["plan_id"]]["status"] == "active"
    assert plans[old["id"]]["status"] == "archived"
    # The old plan's history is preserved and still readable.
    versions = api.get(f"/v1/plans/{old['id']}/versions", headers=user.headers).json()
    assert [v["event_type"] for v in versions] == [
        "plan.archived",
        "plan.activated",
        "plan.created",
    ]


def test_rejected_and_stale_drafts_cannot_be_accepted(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    discarded = generate_draft(api, app, user)
    assert (
        api.delete(f"/v1/plans/drafts/{discarded['id']}", headers=user.headers).status_code == 204
    )
    refused = api.post(f"/v1/plans/drafts/{discarded['id']}/accept", json={}, headers=user.headers)
    assert refused.json()["error"]["code"] == "draft_discarded"

    stale = generate_draft(api, app, user)
    race = api.get("/v1/races/active", headers=user.headers).json()
    api.patch(f"/v1/races/{race['id']}", json={"target_time_s": 2900}, headers=user.headers)
    assert api.get(f"/v1/plans/drafts/{stale['id']}", headers=user.headers).json()["stale_reason"]
    refused = api.post(f"/v1/plans/drafts/{stale['id']}/accept", json={}, headers=user.headers)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "draft_stale"

    old = generate_draft(api, app, user)
    with app.state.session_factory() as session:
        session.execute(
            update(PlanDraft)
            .where(PlanDraft.id == old["id"])
            .values(created_at=datetime.now(UTC) - timedelta(days=10))
        )
        session.commit()
    refused = api.post(f"/v1/plans/drafts/{old['id']}/accept", json={}, headers=user.headers)
    assert refused.json()["error"]["code"] == "draft_stale"
    assert api.get("/v1/plans/active", headers=user.headers).status_code == 404


# ------------------------------------------------------------------------------------ calendar
def test_calendar_week_and_month_queries(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    start = date.fromisoformat(plan["start_date"])
    monday = start - timedelta(days=start.weekday()) + timedelta(days=7)
    week = api.get(
        f"/v1/plans/{plan['id']}/calendar",
        params={"from": monday.isoformat(), "to": (monday + timedelta(days=6)).isoformat()},
        headers=user.headers,
    ).json()
    assert week["version"] == plan["version"]
    assert [w["number"] for w in week["weeks"]] == [2]
    assert all(
        monday.isoformat() <= w["date"] <= (monday + timedelta(days=6)).isoformat()
        for w in week["workouts"]
    )
    assert week["weeks"][0]["run_count"] == len(
        [w for w in week["workouts"] if w["type"] != "rest"]
    )
    assert week["weeks"][0]["planned_distance_m"] > 0

    month = api.get(
        f"/v1/plans/{plan['id']}/calendar",
        params={"from": monday.isoformat(), "to": (monday + timedelta(days=30)).isoformat()},
        headers=user.headers,
    ).json()
    assert len(month["weeks"]) == 5 and len(month["workouts"]) > len(week["workouts"])
    too_long = api.get(
        f"/v1/plans/{plan['id']}/calendar",
        params={"from": monday.isoformat(), "to": (monday + timedelta(days=100)).isoformat()},
        headers=user.headers,
    )
    assert too_long.status_code == 422
    workout = month["workouts"][0]
    detail = api.get(f"/v1/plans/{plan['id']}/workouts/{workout['id']}", headers=user.headers)
    assert detail.json() == workout


def test_plans_are_isolated_between_users(api: TestClient, app: FastAPI, make_user) -> None:
    owner, other = make_user(), make_user()
    plan = _setup_plan(api, app, owner)
    workout = plan_workouts(api, owner, plan)[0]
    for path in (
        f"/v1/plans/{plan['id']}",
        f"/v1/plans/{plan['id']}/versions",
        f"/v1/plans/{plan['id']}/versions/1",
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
    ):
        assert api.get(path, headers=other.headers).status_code == 404, path
    edit = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
        json={"expected_version": plan["version"], "title": "mine"},
        headers=other.headers,
    )
    assert edit.status_code == 404


# ----------------------------------------------------------------------------- workout editing
def test_valid_rescheduling_creates_a_new_version(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workouts = plan_workouts(api, user, plan)
    easy = _future(workouts, "easy")[1]
    target = _free_training_day(plan, workouts, easy["date"])

    preview = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy['id']}?dry_run=true",
        json={"expected_version": plan["version"], "date": target},
        headers=user.headers,
    ).json()
    assert preview["applied"] is False and preview["version"] == plan["version"]
    assert active_plan(api, user)["version"] == plan["version"]

    response = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy['id']}",
        json={"expected_version": plan["version"], "date": target},
        headers=user.headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == plan["version"] + 1 and body["workout"]["date"] == target
    # Moving to a non-training day is the user's choice: allowed, with a warning.
    assert "not_training_day" in {w["code"] for w in body["warnings"]}
    versions = api.get(f"/v1/plans/{plan['id']}/versions", headers=user.headers).json()
    assert versions[0]["event_type"] == "workout.rescheduled"
    assert easy["date"] in versions[0]["description"] and target in versions[0]["description"]


@pytest.mark.parametrize("problem", ["past", "after_race", "occupied"])
def test_invalid_rescheduling_is_rejected(
    api: TestClient, app: FastAPI, make_user, problem: str
) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workouts = plan_workouts(api, user, plan)
    easy = _future(workouts, "easy")[0]
    target = {
        "past": (today() - timedelta(days=1)).isoformat(),
        "after_race": (date.fromisoformat(plan["end_date"]) + timedelta(days=1)).isoformat(),
        "occupied": next(w["date"] for w in workouts if w["id"] != easy["id"]),
    }[problem]
    response = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy['id']}",
        json={"expected_version": plan["version"], "date": target},
        headers=user.headers,
    )
    assert response.status_code == 422, response.text
    assert active_plan(api, user)["version"] == plan["version"]


def test_segment_pace_and_type_edits_are_validated(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workout = _future(plan_workouts(api, user, plan), "easy")[0]
    segments = [
        {"order": 1, "type": "warmup", "distance_m": 2000, "repetitions": 1},
        {
            "order": 2,
            "type": "interval",
            "distance_m": 400,
            "repetitions": 6,
            "pace": {"min_s_per_km": 250, "max_s_per_km": 260},
            "recovery": "200 m jog",
        },
        {"order": 3, "type": "cooldown", "distance_m": 1500, "repetitions": 1},
    ]
    response = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
        json={
            "expected_version": plan["version"],
            "type": "intervals",
            "intensity": "hard",
            "segments": segments,
            "title": "Short intervals",
        },
        headers=user.headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["workout"]["segments"][1]["repetitions"] == 6
    version = body["version"]
    changes = api.get(f"/v1/plans/{plan['id']}/versions/{version}", headers=user.headers).json()
    changed = changes["changes_from_previous"]["changed"][0]
    assert set(changed["fields"]) == {"type", "title", "intensity", "segments"}

    bad = [{**segments[0], "order": 2}, {**segments[1], "order": 1}]
    response = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
        json={"expected_version": version, "segments": bad},
        headers=user.headers,
    )
    assert response.status_code == 422
    bad_pace = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
        json={"expected_version": version, "pace": {"min_s_per_km": 400, "max_s_per_km": 300}},
        headers=user.headers,
    )
    assert bad_pace.status_code == 422


def test_training_load_issues_in_edits_are_warnings(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workout = _future(plan_workouts(api, user, plan), "easy")[0]
    response = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}?dry_run=true",
        json={"expected_version": plan["version"], "distance_m": 35000},
        headers=user.headers,
    )
    assert response.status_code == 200, response.text
    codes = {w["code"] for w in response.json()["warnings"]}
    assert "long_run_jump" in codes


def test_add_and_remove_future_workouts(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workouts = plan_workouts(api, user, plan)
    day = _free_training_day(plan, workouts, today().isoformat())
    added = api.post(
        f"/v1/plans/{plan['id']}/workouts",
        json={
            "expected_version": plan["version"],
            "date": day,
            "type": "recovery",
            "title": "Shake-out",
            "distance_m": 3000,
            "intensity": "easy",
            "pace": {"min_s_per_km": 380, "max_s_per_km": 420},
        },
        headers=user.headers,
    )
    assert added.status_code == 201, added.text
    new_id = added.json()["workout"]["id"]
    version = added.json()["version"]
    race = next(w for w in workouts if w["type"] == "race")
    locked = api.delete(
        f"/v1/plans/{plan['id']}/workouts/{race['id']}",
        params={"expected_version": version},
        headers=user.headers,
    )
    assert locked.status_code == 409 and locked.json()["error"]["code"] == "workout_locked"
    removed = api.delete(
        f"/v1/plans/{plan['id']}/workouts/{new_id}",
        params={"expected_version": version},
        headers=user.headers,
    )
    assert removed.status_code == 200 and removed.json()["version"] == version + 1
    assert (
        api.get(f"/v1/plans/{plan['id']}/workouts/{new_id}", headers=user.headers).status_code
        == 404
    )


def test_completed_workouts_are_protected(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workout = _future(plan_workouts(api, user, plan))[0]
    future = api.post(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}/complete",
        json={"expected_version": plan["version"]},
        headers=user.headers,
    )
    assert future.status_code == 422  # cannot complete a future workout
    # Pretend the plan started earlier: the first workout is due today.
    shift_plan_to_today(app, plan["id"], workout["date"])
    done = api.post(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}/complete",
        json={"expected_version": plan["version"], "note": "felt good"},
        headers=user.headers,
    )
    assert done.status_code == 200, done.text
    assert done.json()["workout"]["status"] == "completed"
    version = done.json()["version"]
    for request in (
        lambda: api.patch(
            f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
            json={"expected_version": version, "title": "edited"},
            headers=user.headers,
        ),
        lambda: api.delete(
            f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
            params={"expected_version": version},
            headers=user.headers,
        ),
    ):
        response = request()
        assert response.status_code == 409 and response.json()["error"]["code"] == "workout_locked"


def test_concurrent_edits_conflict(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    first, second = _future(plan_workouts(api, user, plan), "easy")[:2]
    ok = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{first['id']}",
        json={"expected_version": plan["version"], "title": "A"},
        headers=user.headers,
    )
    assert ok.status_code == 200
    stale = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{second['id']}",
        json={"expected_version": plan["version"], "title": "B"},
        headers=user.headers,
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"
    assert stale.json()["error"]["details"]["current_version"] == plan["version"] + 1


def test_simultaneous_appends_are_serialized_by_the_event_store(
    app: FastAPI, api: TestClient, make_user
) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workouts = _future(plan_workouts(api, user, plan), "easy")

    def edit(index: int) -> int:
        return api.patch(
            f"/v1/plans/{plan['id']}/workouts/{workouts[index]['id']}",
            json={"expected_version": plan["version"], "title": f"Edit {index}"},
            headers=user.headers,
        ).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = sorted(pool.map(edit, range(4)))
    assert codes.count(200) == 1 and codes.count(409) == 3
    assert active_plan(api, user)["version"] == plan["version"] + 1


# ------------------------------------------------------------------------------ event sourcing
def test_event_store_is_append_only(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    _setup_plan(api, app, user)
    with app.state.session_factory() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(update(PlanEvent).values(event_type="tampered"))
        session.rollback()
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(text("DELETE FROM plan_events"))
        session.rollback()


def test_event_store_rejects_stale_appends_itself(api: TestClient, app: FastAPI, make_user) -> None:
    """The store does not rely on the API's version check (second and third line of defence)."""
    user = make_user()
    plan = _setup_plan(api, app, user)
    plan_id = uuid.UUID(plan["id"])
    event = NewEvent("plan.archived", PlanArchived(reason="user"))
    with app.state.session_factory() as session:
        state = eventstore.load_state(session, plan_id, user_key=user.user_key)
        with pytest.raises(eventstore.ConcurrencyConflict):
            eventstore.append(
                session,
                app.state.settings,
                state,
                [event],
                plan_id=plan_id,
                user_key=user.user_key,
                expected_version=state.version - 1,
                correlation_id="t",
            )
        session.rollback()
    # Two writers that both read version N: the unique (plan, version) index stops the second.
    with app.state.session_factory() as first, app.state.session_factory() as second:
        state_a = eventstore.load_state(first, plan_id, user_key=user.user_key)
        state_b = eventstore.load_state(second, plan_id, user_key=user.user_key)
        eventstore.append(
            first,
            app.state.settings,
            state_a,
            [event],
            plan_id=plan_id,
            user_key=user.user_key,
            expected_version=state_a.version,
            correlation_id="t",
        )
        first.commit()
        with pytest.raises(eventstore.ConcurrencyConflict):
            eventstore.append(
                second,
                app.state.settings,
                state_b,
                [event],
                plan_id=plan_id,
                user_key=user.user_key,
                expected_version=state_b.version,
                correlation_id="t",
            )
    with app.state.session_factory() as session:
        assert len(eventstore.load_events(session, plan_id)) == plan["version"] + 1


def test_replay_matches_command_processing_and_history_stays_unchanged(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    with app.state.session_factory() as session:
        before = [
            (r.event_id, r.aggregate_version, r.payload)
            for r in eventstore.load_events(session, plan["id"])
        ]
    workouts = _future(plan_workouts(api, user, plan), "easy")
    version = plan["version"]
    for index, workout in enumerate(workouts[:3]):
        response = api.patch(
            f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
            json={"expected_version": version, "distance_m": 4000 + index * 500},
            headers=user.headers,
        )
        assert response.status_code == 200, response.text
        version = response.json()["version"]

    with app.state.session_factory() as session:
        rows = eventstore.load_events(session, plan["id"])
        assert [r.aggregate_version for r in rows] == list(range(1, version + 1))
        # Earlier events are exactly as they were.
        assert [(r.event_id, r.aggregate_version, r.payload) for r in rows[: len(before)]] == before
        state = replay([eventstore.recorded(r) for r in rows])
        views = {
            str(r.workout_id): r.data
            for r in session.scalars(select(WorkoutView).where(WorkoutView.plan_id == plan["id"]))
        }
    assert state.version == version
    assert {str(k): w.model_dump(mode="json") for k, w in state.workouts.items()} == views


def test_projection_rebuild_and_recovery(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    old = _setup_plan(api, app, user)
    new_draft = generate_draft(api, app, user)
    accept(api, user, new_draft["id"], replace=True)
    plan = active_plan(api, user)
    workout = _future(plan_workouts(api, user, plan), "easy")[0]
    api.patch(
        f"/v1/plans/{plan['id']}/workouts/{workout['id']}",
        json={"expected_version": plan["version"], "title": "Edited"},
        headers=user.headers,
    )
    calendar_before = plan_workouts(api, user, active_plan(api, user))

    with app.state.session_factory() as session:
        reference = snapshot(session)
        assert verify(session) == []
        # Simulate a corrupted / lost read model, then recover it from the event store.
        session.execute(text("DELETE FROM workout_view"))
        session.execute(text("DELETE FROM plan_version_view WHERE version > 1"))
        session.execute(text("UPDATE plan_view SET version = 0"))
        session.commit()
        assert verify(session) != []
        assert projections.rebuild(session) == 2
        session.commit()
        assert snapshot(session) == reference
        projections.rebuild(session)  # rebuilding again changes nothing
        session.commit()
        assert snapshot(session) == reference
    assert plan_workouts(api, user, active_plan(api, user)) == calendar_before
    assert {p["id"]: p["status"] for p in api.get("/v1/plans", headers=user.headers).json()}[
        old["id"]
    ] == "archived"


# ---------------------------------------------------------------------- history and restoring
def test_version_history_compare_and_restore(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    workouts = plan_workouts(api, user, plan)
    easy = _future(workouts, "easy")
    original = {w["id"]: w for w in workouts}

    v = plan["version"]
    r1 = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{easy[0]['id']}",
        json={"expected_version": v, "distance_m": 3500},
        headers=user.headers,
    ).json()
    r2 = api.delete(
        f"/v1/plans/{plan['id']}/workouts/{easy[1]['id']}",
        params={"expected_version": r1["version"]},
        headers=user.headers,
    ).json()
    current = r2["version"]

    compared = api.get(
        f"/v1/plans/{plan['id']}/compare", params={"from": v, "to": current}, headers=user.headers
    ).json()["diff"]
    assert [w["id"] for w in compared["removed"]] == [easy[1]["id"]]
    assert compared["changed"][0]["fields"] == ["distance_m"]

    historic = api.get(f"/v1/plans/{plan['id']}/versions/{v}", headers=user.headers).json()
    assert len(historic["workouts"]) == len(workouts)

    restored = api.post(
        f"/v1/plans/{plan['id']}/restore",
        json={"version": v, "expected_version": current},
        headers=user.headers,
    )
    assert restored.status_code == 200, restored.text
    new_version = restored.json()["version"]
    assert new_version == current + 1  # a new version, never a rollback of the counter

    versions = api.get(f"/v1/plans/{plan['id']}/versions", headers=user.headers).json()
    assert versions[0]["event_type"] == "plan.restored"
    assert f"version {v}" in versions[0]["description"]
    assert [x["version"] for x in versions] == list(range(new_version, 0, -1))
    after = {w["id"]: w for w in plan_workouts(api, user, active_plan(api, user))}
    assert after[easy[0]["id"]]["distance_m"] == original[easy[0]["id"]]["distance_m"]
    assert easy[1]["id"] in after

    again = api.post(
        f"/v1/plans/{plan['id']}/restore",
        json={"version": v, "expected_version": new_version},
        headers=user.headers,
    )
    assert again.status_code == 409 and again.json()["error"]["code"] == "no_changes"
    with app.state.session_factory() as session:
        assert (
            session.scalar(
                select(PlanVersionView.version)
                .where(PlanVersionView.plan_id == plan["id"])
                .order_by(PlanVersionView.version.desc())
            )
            == new_version
        )


def test_restore_keeps_completed_workouts(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    first = _future(plan_workouts(api, user, plan))[0]
    shift_plan_to_today(app, plan["id"], first["date"])
    v = plan["version"]
    done = api.post(
        f"/v1/plans/{plan['id']}/workouts/{first['id']}/complete",
        json={"expected_version": v},
        headers=user.headers,
    ).json()
    restored = api.post(
        f"/v1/plans/{plan['id']}/restore",
        json={"version": v, "expected_version": done["version"]},
        headers=user.headers,
    )
    # Version v differs only by the completion, which is kept: nothing to restore.
    assert restored.status_code == 409
    workout = api.get(f"/v1/plans/{plan['id']}/workouts/{first['id']}", headers=user.headers).json()
    assert workout["status"] == "completed"


def test_restore_never_brings_back_past_days(api: TestClient, app: FastAPI, make_user) -> None:
    user = make_user()
    plan = _setup_plan(api, app, user)
    first = _future(plan_workouts(api, user, plan))[0]
    shift_plan_to_today(app, plan["id"], first["date"])  # the first workout is due today
    v = plan["version"]
    removed = api.delete(
        f"/v1/plans/{plan['id']}/workouts/{first['id']}",
        params={"expected_version": v},
        headers=user.headers,
    ).json()
    second = _future(plan_workouts(api, user, plan), "easy")[0]
    edited = api.patch(
        f"/v1/plans/{plan['id']}/workouts/{second['id']}",
        json={"expected_version": removed["version"], "title": "Changed"},
        headers=user.headers,
    ).json()
    # A day passes: the removed workout's date is now in the past.
    shift_plan_to_today(app, plan["id"], (today() + timedelta(days=1)).isoformat())
    restored = api.post(
        f"/v1/plans/{plan['id']}/restore",
        json={"version": v, "expected_version": edited["version"]},
        headers=user.headers,
    )
    assert restored.status_code == 200, restored.text
    after = {w["id"]: w for w in plan_workouts(api, user, active_plan(api, user))}
    assert first["id"] not in after  # the past is not rewritten
    assert after[second["id"]]["title"] == second["title"]  # the future schedule is restored
