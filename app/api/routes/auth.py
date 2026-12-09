"""Authentication diagnostics: the caller's identity as verified by this service."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.schemas import AuthenticatedIdentity
from app.core.security import CurrentPrincipal

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.get(
    "/whoami",
    summary="Identity of the authenticated caller, derived from the verified access token",
)
def whoami(principal: CurrentPrincipal) -> AuthenticatedIdentity:
    return AuthenticatedIdentity(
        user_key=principal.user_key,
        tenant_id=principal.tenant_id,
        object_id=principal.object_id,
        scopes=sorted(principal.scopes),
    )
