"""RunCloud access-token validation for Microsoft Entra External ID.

Canonical source: runcloud-infrastructure/auth. Services contain a synchronized copy
(scripts/sync-auth.sh); do not edit the copies.
"""

from runcloud_auth.errors import (
    AuthError,
    IdentityProviderUnavailable,
    InsufficientScope,
    InvalidToken,
)
from runcloud_auth.keys import OidcMetadata, SigningKeyProvider
from runcloud_auth.principal import Principal
from runcloud_auth.validator import TokenValidator, TokenValidatorSettings

__all__ = [
    "AuthError",
    "IdentityProviderUnavailable",
    "InsufficientScope",
    "InvalidToken",
    "OidcMetadata",
    "Principal",
    "SigningKeyProvider",
    "TokenValidator",
    "TokenValidatorSettings",
]
