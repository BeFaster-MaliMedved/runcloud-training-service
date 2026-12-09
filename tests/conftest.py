from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from runcloud_auth.testing import TestIdentityProvider

# Port 1 on localhost is closed: connections fail immediately, simulating a database outage.
UNREACHABLE_DATABASE_URL = "postgresql+psycopg://training_app:unused@127.0.0.1:1/training_db"

SettingsFactory = Callable[..., Settings]


@pytest.fixture
def idp() -> TestIdentityProvider:
    """Test-only identity provider: in-memory RSA keys, served through a mock HTTP transport."""
    return TestIdentityProvider()


@pytest.fixture
def make_settings(idp: TestIdentityProvider) -> SettingsFactory:
    def _make(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "database_url": UNREACHABLE_DATABASE_URL,
            "db_connect_timeout_seconds": 1,
            "app_env": "test",
            "auth_tenant_id": idp.tenant_id,
            "auth_oidc_metadata_url": idp.metadata_url,
            "auth_audience": idp.audience,
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)  # type: ignore[call-arg, arg-type]

    return _make


@pytest.fixture
def client(make_settings: SettingsFactory, idp: TestIdentityProvider) -> Iterator[TestClient]:
    app = create_app(make_settings(), auth_transport=idp.transport())
    with TestClient(app) as test_client:
        yield test_client
