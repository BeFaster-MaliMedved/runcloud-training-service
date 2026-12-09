"""Dependency checks used by the readiness endpoint."""

from __future__ import annotations

import logging
from time import perf_counter

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import SERVICE_NAME
from app.domain.health import DependencyCheck, ReadinessReport

logger = logging.getLogger(__name__)


def check_database(engine: Engine) -> DependencyCheck:
    started = perf_counter()
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        logger.warning("Database readiness check failed: %s", exc.__class__.__name__)
        return DependencyCheck(
            status="down",
            latency_ms=_elapsed_ms(started),
            error="database connection failed",
        )
    return DependencyCheck(status="up", latency_ms=_elapsed_ms(started))


def check_readiness(engine: Engine) -> ReadinessReport:
    checks = {"database": check_database(engine)}
    healthy = all(check.status == "up" for check in checks.values())
    return ReadinessReport(
        status="ok" if healthy else "unavailable", service=SERVICE_NAME, checks=checks
    )


def _elapsed_ms(started: float) -> float:
    return round((perf_counter() - started) * 1000, 2)
