"""OPT-IN: the full worker path with the REAL configured LLM (costs tokens; never in CI).

Race goal -> POST /v1/plans/generate -> the worker's claim/run (leases, validation, repair,
rate-limit backoff) with the real OpenAI-compatible provider -> draft -> acceptance.
Needs a database as for the integration tests:

    RUNCLOUD_LLM_LIVE_TESTS=1 LLM_API_KEY=... TEST_DATABASE_URL=... \
        uv run pytest -m llm_live -s tests/llm_live/test_llm_live_worker.py
"""

from __future__ import annotations

import os
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.providers.openai_compatible import OpenAICompatibleProvider
from tests.integration.helpers import accept, active_plan, create_race, run_jobs

pytestmark = pytest.mark.llm_live

if os.environ.get("RUNCLOUD_LLM_LIVE_TESTS") != "1" or not os.environ.get("LLM_API_KEY"):
    pytest.skip("opt-in: set RUNCLOUD_LLM_LIVE_TESTS=1 and LLM_API_KEY", allow_module_level=True)


def test_worker_generates_and_the_user_accepts_a_real_llm_plan(
    api: TestClient, app: FastAPI, make_user
) -> None:
    user = make_user()
    create_race(api, user, weeks=8, distance="10k", target_time_s=3000)
    started = api.post(
        "/v1/plans/generate", json={"time_zone": "Europe/Ljubljana"}, headers=user.headers
    )
    assert started.status_code == 202, started.text
    job_id = started.json()["id"]

    with httpx.Client() as http:
        provider = OpenAICompatibleProvider(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
            api_key=os.environ["LLM_API_KEY"],
            model=os.environ.get("LLM_MODEL", "openai/gpt-oss-120b"),
            http=http,
            timeout_seconds=180,
            max_output_tokens=int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "12000")),
            temperature=0.2,
            reasoning_effort="low",
        )
        deadline = time.monotonic() + 420
        job: dict = {}
        while time.monotonic() < deadline:
            run_jobs(app, provider, rounds=1)
            job = api.get(f"/v1/plans/jobs/{job_id}", headers=user.headers).json()
            if job["status"] in ("completed", "failed"):
                break
            time.sleep(30)  # the worker's backoff, shortened: wait out the rate limit window

    for entry in job.get("attempt_log", []):
        print(
            "\nattempt:",
            {
                k: entry.get(k)
                for k in (
                    "call",
                    "outcome",
                    "model",
                    "duration_ms",
                    "usage",
                    "error_count",
                    "issues",
                )
            },
        )
    assert job["status"] == "completed", job.get("error")
    draft = api.get(f"/v1/plans/drafts/{job['draft_id']}", headers=user.headers).json()
    assert draft["provider"] == "openai_compatible" and draft["model"].startswith("openai/")
    assert draft["workouts"][-1]["type"] == "race"
    print(
        f"Draft: {len(draft['weeks'])} weeks, {len(draft['workouts'])} workouts, "
        f"{draft['total_distance_m'] / 1000:.0f} km, warnings={[w['code'] for w in draft['warnings']]}"
    )
    accept(api, user, draft["id"])
    plan = active_plan(api, user)
    assert plan["generated_by"]["provider"] == "openai_compatible" and plan["version"] == 2
