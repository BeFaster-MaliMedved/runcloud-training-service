"""HTTP response schemas shared by the API routes."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel


class ServiceInfo(BaseModel):
    service: str
    name: str
    version: str
    environment: str
    docs_url: str


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str | None = None
    details: Any = None


class ErrorResponse(BaseModel):
    error: ErrorBody


class AuthenticatedIdentity(BaseModel):
    user_key: str
    tenant_id: str
    object_id: str
    scopes: list[str]


AUTH_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Missing or invalid access token"},
    403: {"model": ErrorResponse, "description": "Access token lacks the required scope"},
    503: {"model": ErrorResponse, "description": "Identity provider temporarily unavailable"},
}
CONFLICT = {409: {"model": ErrorResponse, "description": "Conflict (see error.code)"}}
NOT_FOUND = {404: {"model": ErrorResponse, "description": "Not found or not yours"}}
INVALID = {422: {"model": ErrorResponse, "description": "Validation failed (see error.details)"}}
