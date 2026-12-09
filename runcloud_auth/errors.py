"""Authentication errors, each mapped to an HTTP status and an RFC 6750 error code."""

from __future__ import annotations


class AuthError(Exception):
    status_code = 401
    error_code = "invalid_token"


class InvalidToken(AuthError):
    """The token is missing, malformed, expired, or fails signature/claim validation."""


class InsufficientScope(AuthError):
    """The token is valid but lacks a required delegated scope."""

    status_code = 403
    error_code = "insufficient_scope"


class IdentityProviderUnavailable(AuthError):
    """Signing keys cannot be obtained (identity provider unreachable and no usable cache)."""

    status_code = 503
    error_code = "temporarily_unavailable"
