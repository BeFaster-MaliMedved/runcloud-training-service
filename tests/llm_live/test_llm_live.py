"""OPT-IN test against the REAL configured LLM provider (costs tokens; never in CI).

Run (in runcloud-training-service, with your own key in the environment, never in a file
that is committed):

    RUNCLOUD_LLM_LIVE_TESTS=1 LLM_API_KEY=... uv run pytest -m llm_live -s

Optional: LLM_BASE_URL (default Groq), LLM_MODEL (default openai/gpt-oss-120b),
LLM_LIVE_WEEKS (plan length, default 6). It generates one plan for a fictional runner through
the real adapter and runs it through the same parsing and validation as the worker (including
up to GENERATION_REPAIR_ATTEMPTS repairs). Output: counts and validation codes only.
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import date, timedelta

import httpx
import pytest

from app.domain.context import ActivityRecord, Preferences, build_context
from app.domain.plan import RaceSnapshot
from app.domain.proposal import PROPOSAL_JSON_SCHEMA
from app.domain.validation import Rules
from app.providers.base import GenerationRequest, ProviderError
from app.providers.openai_compatible import OpenAICompatibleProvider
from app.providers.prompts import initial_messages, repair_messages
from app.services.generation import evaluate

pytestmark = pytest.mark.llm_live

if os.environ.get("RUNCLOUD_LLM_LIVE_TESTS") != "1" or not os.environ.get("LLM_API_KEY"):
    pytest.skip("opt-in: set RUNCLOUD_LLM_LIVE_TESTS=1 and LLM_API_KEY", allow_module_level=True)


def test_real_provider_generates_a_valid_plan() -> None:
    today = date.today()
    weeks = int(os.environ.get("LLM_LIVE_WEEKS", "6"))
    context, issues = build_context(
        today=today,
        time_zone="UTC",
        race=RaceSnapshot(
            race_goal_id=uuid.uuid4(),
            name=None,
            distance_m=10000,
            race_date=today + timedelta(days=weeks * 7),
            target_time_s=3000,
        ),
        experience_override=None,
        preferences=Preferences(
            experience_level="intermediate",
            training_days=[2, 4, 6, 7],
            long_run_day=7,
            weekly_run_count=4,
        ),
        unavailability=[],
        activities=[
            ActivityRecord(
                local_date=today - timedelta(days=d), distance_m=8000, moving_duration_s=8 * 330
            )
            for d in (2, 4, 7, 9, 12, 15, 18)
        ],
        history_days=30,
        max_plan_weeks=26,
    )
    assert context is not None, issues
    rules = Rules()
    with httpx.Client() as http:
        provider = OpenAICompatibleProvider(
            base_url=os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
            api_key=os.environ["LLM_API_KEY"],
            model=os.environ.get("LLM_MODEL", "openai/gpt-oss-120b"),
            http=http,
            timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", "180")),
            max_output_tokens=int(os.environ.get("LLM_MAX_OUTPUT_TOKENS", "12000")),
            temperature=0.2,
            reasoning_effort=os.environ.get("LLM_REASONING_EFFORT", "low"),
        )
        initial = initial_messages(context, rules)
        messages = initial
        repairs = int(os.environ.get("GENERATION_REPAIR_ATTEMPTS", "2"))
        for attempt in range(repairs + 1):
            started = time.monotonic()
            result = None
            for _ in range(4):  # like the worker: wait out rate limits (free tiers are small)
                try:
                    result = provider.generate(
                        GenerationRequest(
                            context=context, messages=messages, schema=PROPOSAL_JSON_SCHEMA
                        )
                    )
                    break
                except ProviderError as error:
                    if not error.transient:
                        raise
                    wait = min(error.retry_after or 30, 90)
                    print(f"\n{error.code}: waiting {wait:g} s")
                    time.sleep(wait)
            assert result is not None, "provider kept failing transiently"
            content, errors, warnings = evaluate(result.text, context, uuid.uuid4(), rules)
            print(
                f"\nLLM live attempt {attempt + 1}: model={result.model} "
                f"{time.monotonic() - started:.1f}s usage={result.usage} "
                f"valid={content is not None} errors={sorted({e.code for e in errors})} "
                f"warnings={sorted({w.code for w in warnings})}"
            )
            if content is not None:
                runs = [w for w in content.workouts if w.is_run]
                print(
                    f"Plan: {len(content.weeks)} weeks, {len(runs)} runs, "
                    f"{sum(w.distance_m or 0 for w in runs) / 1000:.0f} km"
                )
                return
            for error in errors[:8]:
                print(f"  {error.code}: {error.message[:220]}")
            messages = repair_messages(initial, [e.message for e in errors])
    pytest.fail("The real model did not produce a valid plan within the repair attempts")
