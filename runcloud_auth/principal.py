"""The authenticated caller, derived only from verified token claims."""

from __future__ import annotations

from dataclasses import dataclass

IDENTITY_PROVIDER = "entra-external-id"


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    """`tid` claim: the External ID tenant the user signed in to."""
    object_id: str
    """`oid` claim: the user's object ID, identical for every application in the tenant."""
    scopes: frozenset[str]
    name: str | None = None
    """Display name (mutable, display only, never used for authorization)."""
    email: str | None = None
    """Email address if the token carries one (mutable, never used as an identity key)."""

    @property
    def identity_provider(self) -> str:
        return IDENTITY_PROVIDER

    @property
    def user_key(self) -> str:
        """Stable composite identity: tenant ID + object ID."""
        return f"{self.tenant_id}:{self.object_id}"
