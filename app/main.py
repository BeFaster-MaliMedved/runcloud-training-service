"""FastAPI application factory for the RunCloud Training Plan Service.

Run with: uvicorn --factory app.main:create_app
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.api.routes import auth, health, root
from app.api.schemas import ErrorResponse
from app.core.config import SERVICE_TITLE, SERVICE_VERSION, Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestIdMiddleware
from app.core.security import create_token_validator
from app.db.session import create_db_engine


def create_app(
    settings: Settings | None = None, *, auth_transport: httpx.BaseTransport | None = None
) -> FastAPI:
    """`auth_transport` lets tests serve OIDC metadata/JWKS without network access."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    auth_http = httpx.Client(timeout=settings.auth_http_timeout_seconds, transport=auth_transport)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(settings)
        app.state.engine = engine
        try:
            yield
        finally:
            engine.dispose()
            auth_http.close()

    app = FastAPI(
        title=f"RunCloud {SERVICE_TITLE}",
        version=SERVICE_VERSION,
        description=(
            "Race goals, AI-generated training plans, workout calendar, plan "
            "versions (event sourcing and CQRS) and validation of proposed changes."
        ),
        lifespan=lifespan,
        responses={500: {"model": ErrorResponse}},
    )
    app.state.settings = settings
    app.state.token_validator = create_token_validator(settings, auth_http)

    app.add_middleware(RequestIdMiddleware)
    register_exception_handlers(app)
    app.include_router(root.router)
    app.include_router(health.router)
    app.include_router(auth.router)
    return app
