"""FastAPI integration: a dependency that yields the verified Principal or raises 401/403/503."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from runcloud_auth.errors import AuthError, IdentityProviderUnavailable
from runcloud_auth.principal import Principal
from runcloud_auth.validator import TokenValidator

_bearer = HTTPBearer(auto_error=False, description="Microsoft Entra External ID access token")


def _challenge(error: AuthError) -> dict[str, str]:
    if isinstance(error, IdentityProviderUnavailable):
        return {"Retry-After": "30"}
    description = str(error).replace('"', "'")
    return {
        "WWW-Authenticate": f'Bearer error="{error.error_code}", error_description="{description}"'
    }


def get_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    """Validate the bearer token. The application must set app.state.token_validator."""
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required: send a bearer access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    validator: TokenValidator = request.app.state.token_validator
    try:
        return validator.validate(credentials.credentials)
    except AuthError as error:
        raise HTTPException(
            status_code=error.status_code, detail=str(error), headers=_challenge(error)
        ) from None


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]
