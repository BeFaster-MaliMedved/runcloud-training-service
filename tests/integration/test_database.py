"""Database integration tests. Run against a real PostgreSQL by setting TEST_DATABASE_URL."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from alembic import command
from app.main import create_app
from runcloud_auth.testing import TestIdentityProvider
from tests.conftest import SettingsFactory

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    return url


@pytest.fixture(scope="module")
def alembic_config(database_url: str) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return config


@pytest.fixture(scope="module")
def migrated(alembic_config: Config) -> Iterator[None]:
    command.upgrade(alembic_config, "head")
    yield


def test_migrations_create_own_schema(database_url: str, migrated: None) -> None:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        name = connection.execute(text("SELECT service_name FROM schema_info")).scalar_one()
        database = connection.execute(text("SELECT current_database()")).scalar_one()
    engine.dispose()

    assert name == "training-service"
    assert database == database_url.rsplit("/", 1)[-1]


def test_migrations_are_reversible(
    database_url: str, alembic_config: Config, migrated: None
) -> None:
    engine = create_engine(database_url)
    command.downgrade(alembic_config, "base")
    assert "schema_info" not in inspect(engine).get_table_names()

    command.upgrade(alembic_config, "head")
    assert "schema_info" in inspect(engine).get_table_names()
    engine.dispose()


def test_readiness_succeeds_with_reachable_database(
    database_url: str, make_settings: SettingsFactory, idp: TestIdentityProvider
) -> None:
    app = create_app(make_settings(database_url=database_url), auth_transport=idp.transport())
    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json()["checks"]["database"]["status"] == "up"
