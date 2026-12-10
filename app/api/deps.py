"""Request-scoped dependencies."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core.config import Settings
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


DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings_dep)]
Clients = Annotated[ServiceClients, Depends(get_clients)]
CorrelationId = Annotated[str, Depends(correlation_id)]
UserKey = Annotated[str, Depends(user_key)]
BearerToken = Annotated[str, Depends(bearer_token)]
