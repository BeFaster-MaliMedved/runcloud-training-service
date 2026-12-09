"""TEST-ONLY identity provider: RSA keys generated in memory, signed test tokens, mock endpoints.

Never configure a service to trust this outside automated tests. Services only accept a
non-HTTPS metadata URL when APP_ENV=test, and production configuration points at the real
Microsoft Entra External ID tenant, whose keys these are not.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

TEST_TENANT_ID = "11111111-2222-3333-4444-555555555555"
TEST_AUDIENCE = "66666666-7777-8888-9999-000000000000"
TEST_SCOPE = "RunCloud.Access"
TEST_METADATA_URL = "https://test-idp.invalid/.well-known/openid-configuration"


def _new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class TestIdentityProvider:
    """Issues signed tokens and serves OIDC metadata + JWKS (as an httpx transport or dicts)."""

    __test__ = False  # not a pytest test class

    def __init__(
        self,
        *,
        tenant_id: str = TEST_TENANT_ID,
        audience: str = TEST_AUDIENCE,
        metadata_url: str = TEST_METADATA_URL,
        base_url: str | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.audience = audience
        self.metadata_url = metadata_url
        self.base_url = (base_url or metadata_url.split("/.well-known/")[0]).rstrip("/")
        self.issuer = f"{self.base_url}/{tenant_id}/v2.0"
        self.jwks_uri = f"{self.base_url}/discovery/v2.0/keys"
        self._keys: dict[str, rsa.RSAPrivateKey] = {}
        self.active_kid = self.rotate_key()
        self.available = True
        self.requests: list[str] = []

    # ------------------------------------------------------------------ keys
    def rotate_key(self, *, retire_old: bool = False) -> str:
        kid = f"test-key-{uuid.uuid4().hex[:8]}"
        if retire_old:
            self._keys.clear()
        self._keys[kid] = _new_key()
        self.active_kid = kid
        return kid

    def metadata(self) -> dict[str, Any]:
        return {"issuer": self.issuer, "jwks_uri": self.jwks_uri}

    def jwks(self) -> dict[str, Any]:
        keys = []
        for kid, private_key in self._keys.items():
            jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
            jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
            keys.append(jwk)
        return {"keys": keys}

    # ------------------------------------------------------------------ tokens
    def issue_token(
        self,
        *,
        object_id: str | None = None,
        tenant_id: str | None = None,
        scopes: Iterable[str] = (TEST_SCOPE,),
        audience: str | None = None,
        issuer: str | None = None,
        expires_in: int = 3600,
        issued_at: int | None = None,
        not_before: int | None = None,
        kid: str | None = None,
        signing_key: rsa.RSAPrivateKey | None = None,
        algorithm: str = "RS256",
        extra_claims: dict[str, Any] | None = None,
        omit_claims: Iterable[str] = (),
    ) -> str:
        now = int(time.time()) if issued_at is None else issued_at
        claims: dict[str, Any] = {
            "iss": issuer or self.issuer,
            "aud": audience or self.audience,
            "iat": now,
            "nbf": not_before if not_before is not None else now,
            "exp": now + expires_in,
            "tid": tenant_id or self.tenant_id,
            "oid": object_id or str(uuid.uuid4()),
            "sub": uuid.uuid4().hex,
            "scp": " ".join(scopes),
            "ver": "2.0",
        }
        claims.update(extra_claims or {})
        for name in omit_claims:
            claims.pop(name, None)
        kid = kid or self.active_kid
        key = signing_key or self._keys[kid]
        return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})

    # ------------------------------------------------------------------ transport
    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if not self.available:
            return httpx.Response(503)
        if url == self.metadata_url:
            return httpx.Response(200, json=self.metadata())
        if url == self.jwks_uri:
            return httpx.Response(200, json=self.jwks())
        return httpx.Response(404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)


def generate_untrusted_key() -> rsa.RSAPrivateKey:
    """A key the provider does not publish: tokens signed with it must be rejected."""
    return _new_key()
