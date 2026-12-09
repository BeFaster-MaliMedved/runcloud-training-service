"""OpenID Connect metadata and JWKS retrieval with bounded caching.

* Metadata and keys are cached for `cache_ttl_seconds`.
* A token signed with an unknown `kid` triggers one refresh (signing-key rotation), at most once
  per `min_refresh_interval_seconds`, so forged `kid` values cannot hammer the identity provider.
* If the identity provider is unreachable, previously fetched keys stay usable for up to
  `max_stale_seconds`; without usable keys, IdentityProviderUnavailable is raised (HTTP 503).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from jwt import PyJWK
from jwt.exceptions import PyJWKError

from runcloud_auth.errors import IdentityProviderUnavailable, InvalidToken

logger = logging.getLogger(__name__)

SUPPORTED_KEY_TYPES = {"RSA"}
MAX_KEYS = 50


@dataclass(frozen=True)
class OidcMetadata:
    issuer: str
    jwks_uri: str


class SigningKeyProvider:
    def __init__(
        self,
        metadata_url: str,
        *,
        http_client: httpx.Client,
        cache_ttl_seconds: float = 3600,
        min_refresh_interval_seconds: float = 60,
        max_stale_seconds: float = 24 * 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._metadata_url = metadata_url
        self._http = http_client
        self._ttl = cache_ttl_seconds
        self._min_refresh_interval = min_refresh_interval_seconds
        self._max_stale = max_stale_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._metadata: OidcMetadata | None = None
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None
        self._last_forced_refresh: float | None = None

    def metadata(self) -> OidcMetadata:
        with self._lock:
            self._ensure_fresh()
            assert self._metadata is not None
            return self._metadata

    def get_key(self, kid: str) -> PyJWK:
        with self._lock:
            self._ensure_fresh()
            key = self._keys.get(kid)
            if key is None and self._may_force_refresh_now():
                logger.info("Unknown signing key id; refreshing JWKS (possible key rotation)")
                self._last_forced_refresh = self._clock()
                self._refresh_or_keep_stale()
                key = self._keys.get(kid)
        if key is None:
            raise InvalidToken("Token is signed with an unknown key.")
        return key

    # ------------------------------------------------------------------ internals (lock held)
    def _ensure_fresh(self) -> None:
        expired = self._fetched_at is None or self._clock() - self._fetched_at >= self._ttl
        if expired and self._may_refresh_now():
            self._refresh_or_keep_stale()
        too_old = self._fetched_at is None or self._clock() - self._fetched_at >= self._max_stale
        if self._metadata is None or too_old:
            raise IdentityProviderUnavailable("Identity provider metadata is unavailable.")

    def _may_refresh_now(self) -> bool:
        return (
            self._last_attempt is None
            or self._clock() - self._last_attempt >= self._min_refresh_interval
        )

    def _may_force_refresh_now(self) -> bool:
        """Unknown-kid refreshes are limited separately, so a rotation right after a scheduled
        fetch is still picked up, while forged kids cannot trigger more than one fetch per
        interval."""
        return (
            self._last_forced_refresh is None
            or self._clock() - self._last_forced_refresh >= self._min_refresh_interval
        )

    def _refresh_or_keep_stale(self) -> None:
        self._last_attempt = self._clock()
        try:
            metadata, keys = self._fetch()
        except (httpx.HTTPError, ValueError, KeyError, PyJWKError) as exc:
            if self._fetched_at is not None and self._clock() - self._fetched_at < self._max_stale:
                logger.warning(
                    "Identity provider refresh failed (%s); using cached signing keys",
                    exc.__class__.__name__,
                )
                return
            self._metadata, self._keys, self._fetched_at = None, {}, None
            logger.error("Identity provider unavailable: %s", exc.__class__.__name__)
            raise IdentityProviderUnavailable("Identity provider is unavailable.") from exc
        self._metadata, self._keys, self._fetched_at = metadata, keys, self._clock()

    def _fetch(self) -> tuple[OidcMetadata, dict[str, PyJWK]]:
        document = self._get_json(self._metadata_url)
        metadata = OidcMetadata(issuer=str(document["issuer"]), jwks_uri=str(document["jwks_uri"]))
        jwks = self._get_json(metadata.jwks_uri)
        keys: dict[str, PyJWK] = {}
        for jwk in jwks.get("keys", [])[:MAX_KEYS]:
            if jwk.get("kty") not in SUPPORTED_KEY_TYPES or jwk.get("use", "sig") != "sig":
                continue
            if "kid" in jwk:
                keys[str(jwk["kid"])] = PyJWK(jwk, algorithm="RS256")
        if not keys:
            raise ValueError("JWKS contains no usable signing keys")
        return metadata, keys

    def _get_json(self, url: str) -> dict[str, Any]:
        response = self._http.get(url)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected JSON document from {url}")
        return data
