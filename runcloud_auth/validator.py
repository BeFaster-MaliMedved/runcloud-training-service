"""Access-token validation: signature, issuer, audience, time claims, tenant and scopes."""

from __future__ import annotations

from dataclasses import dataclass

import jwt

from runcloud_auth.errors import InsufficientScope, InvalidToken
from runcloud_auth.keys import SigningKeyProvider
from runcloud_auth.principal import Principal

ALLOWED_ALGORITHMS = ("RS256",)


@dataclass(frozen=True)
class TokenValidatorSettings:
    tenant_id: str
    audiences: tuple[str, ...]
    """Accepted `aud` values. For v2.0 access tokens this is the API's client ID."""
    required_scopes: frozenset[str]
    """Delegated scopes (short names, as they appear in `scp`) that every request needs."""
    clock_skew_seconds: int = 60


class TokenValidator:
    def __init__(self, settings: TokenValidatorSettings, key_provider: SigningKeyProvider) -> None:
        self._settings = settings
        self._keys = key_provider

    def validate(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.DecodeError as exc:
            raise InvalidToken("Token is malformed.") from exc

        if header.get("alg") not in ALLOWED_ALGORITHMS:
            raise InvalidToken("Token uses an unsupported signing algorithm.")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise InvalidToken("Token has no key identifier.")

        key = self._keys.get_key(kid)
        issuer = self._keys.metadata().issuer.replace("{tenantid}", self._settings.tenant_id)
        claims = self._decode(token, key.key, issuer)
        return self._principal_from(claims)

    def _decode(self, token: str, key: object, issuer: str) -> dict[str, object]:
        try:
            return jwt.decode(
                token,
                key=key,  # type: ignore[arg-type]
                algorithms=list(ALLOWED_ALGORITHMS),
                audience=list(self._settings.audiences),
                issuer=issuer,
                leeway=self._settings.clock_skew_seconds,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise InvalidToken("Token has expired.") from exc
        except jwt.ImmatureSignatureError as exc:
            raise InvalidToken("Token is not valid yet.") from exc
        except jwt.InvalidAudienceError as exc:
            raise InvalidToken("Token audience is not accepted.") from exc
        except jwt.InvalidIssuerError as exc:
            raise InvalidToken("Token issuer is not accepted.") from exc
        except jwt.InvalidSignatureError as exc:
            raise InvalidToken("Token signature is invalid.") from exc
        except jwt.MissingRequiredClaimError as exc:
            raise InvalidToken(f"Token is missing the '{exc.claim}' claim.") from exc
        except jwt.InvalidTokenError as exc:
            raise InvalidToken("Token is invalid.") from exc

    def _principal_from(self, claims: dict[str, object]) -> Principal:
        tenant_id = claims.get("tid")
        object_id = claims.get("oid")
        if tenant_id != self._settings.tenant_id:
            raise InvalidToken("Token was issued for a different tenant.")
        if not isinstance(object_id, str) or not object_id:
            raise InvalidToken("Token has no user object identifier.")
        # Reject app-only tokens: they carry roles instead of delegated scopes.
        if claims.get("idtyp", "user") != "user":
            raise InvalidToken("Only user (delegated) access tokens are accepted.")
        scope_claim = claims.get("scp")
        scopes = frozenset(scope_claim.split()) if isinstance(scope_claim, str) else frozenset()
        missing = self._settings.required_scopes - scopes
        if missing:
            raise InsufficientScope(f"Token lacks required scope: {' '.join(sorted(missing))}.")
        name = claims.get("name")
        email = claims.get("email")
        return Principal(
            tenant_id=tenant_id,
            object_id=object_id,
            scopes=scopes,
            name=name if isinstance(name, str) else None,
            email=email if isinstance(email, str) else None,
        )
