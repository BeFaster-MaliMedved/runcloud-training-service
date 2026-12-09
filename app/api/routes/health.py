"""Liveness and readiness probes."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status

from app.core.config import SERVICE_NAME
from app.domain.health import LivenessReport, ReadinessReport
from app.services.health import check_readiness

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", summary="Process liveness (no dependency checks)")
def liveness() -> LivenessReport:
    return LivenessReport(service=SERVICE_NAME)


@router.get(
    "/ready",
    summary="Readiness: verifies the dependencies needed to serve requests",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessReport}},
)
def readiness(request: Request, response: Response) -> ReadinessReport:
    report = check_readiness(request.app.state.engine)
    if report.status != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return report
