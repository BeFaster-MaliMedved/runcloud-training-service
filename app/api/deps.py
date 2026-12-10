"""Request-scoped dependencies."""

from __future__ import annotations

import hmac
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import ServiceError
from app.core.security import CurrentPrincipal
from app.services.clients import ServiceClients


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_clients(request: Request) -> ServiceClients:
    return request.app.state.clients


def correlation_id(request: Request) -> str:
    """The request ID (from Kong or generated) becomes the correlation ID of resulting events."""
    return getattr(request.state, "request_id", None) or "unknown"


def user_key(principal: CurrentPrincipal) -> str:
    """The caller's identity, only ever from the verified token (never from a request body)."""
    return principal.user_key


def bearer_token(request: Request, _principal: CurrentPrincipal) -> str:
    """The caller's validated access token, relayed to the User and Activity services."""
    return request.headers["authorization"].split(" ", 1)[1].strip()


def require_coach_service(
    request: Request, x_internal_token: Annotated[str | None, Header()] = None
) -> None:
    """Service-to-service authentication of the AI Coach Service on /internal routes.

    Network location is not trusted: the shared secret must match. The user's own access token
    must be sent as well (validated like any request), so the user is never taken on trust.
    """
    expected = request.app.state.settings.internal_coach_token
    if expected is None:
        raise ServiceError(
            503, "Internal proposal endpoints are not configured.", code="not_configured"
        )
    if not x_internal_token or not hmac.compare_digest(
        x_internal_token.encode(), expected.get_secret_value().encode()
    ):
        raise ServiceError(401, "A valid internal service token is required.")


def require_progress_service(
    request: Request, x_internal_token: Annotated[str | None, Header()] = None
) -> None:
    """Service-to-service authentication of the Progress Service (its own secret).

    These endpoints are read-only and serve the Progress Service's analytics recovery for any
    user: that is an explicit service grant represented by this dedicated secret, not something a
    user id in the request could unlock.
    """
    expected = request.app.state.settings.internal_progress_token
    if expected is None:
        raise ServiceError(
            503, "Internal progress endpoints are not configured.", code="not_configured"
        )
    if not x_internal_token or not hmac.compare_digest(
        x_internal_token.encode(), expected.get_secret_value().encode()
    ):
        raise ServiceError(401, "A valid internal service token is required.")


DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings_dep)]
Clients = Annotated[ServiceClients, Depends(get_clients)]
CorrelationId = Annotated[str, Depends(correlation_id)]
UserKey = Annotated[str, Depends(user_key)]
BearerToken = Annotated[str, Depends(bearer_token)]
