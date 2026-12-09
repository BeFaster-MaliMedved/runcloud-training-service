"""Health and readiness models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class LivenessReport(BaseModel):
    status: Literal["ok"] = "ok"
    service: str


class DependencyCheck(BaseModel):
    status: Literal["up", "down"]
    latency_ms: float
    error: str | None = None


class ReadinessReport(BaseModel):
    status: Literal["ok", "unavailable"]
    service: str
    checks: dict[str, DependencyCheck]
