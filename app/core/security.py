"""Wires the shared runcloud_auth token validator into this service."""

from __future__ import annotations

import httpx

from app.core.config import Settings
from runcloud_auth import SigningKeyProvider, TokenValidator, TokenValidatorSettings
from runcloud_auth.fastapi import CurrentPrincipal, get_principal

__all__ = ["CurrentPrincipal", "create_token_validator", "get_principal"]


def create_token_validator(settings: Settings, http_client: httpx.Client) -> TokenValidator:
    key_provider = SigningKeyProvider(
        settings.auth_oidc_metadata_url,
        http_client=http_client,
        cache_ttl_seconds=settings.auth_jwks_cache_seconds,
    )
    return TokenValidator(
        TokenValidatorSettings(
            tenant_id=settings.auth_tenant_id,
            audiences=settings.auth_audiences,
            required_scopes=settings.auth_required_scope_set,
        ),
        key_provider,
    )
