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
