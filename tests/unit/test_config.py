from __future__ import annotations

import pytest

from app.core.config import ConfigurationError, load_settings

VALID_URL = "postgresql+psycopg://training_app:secret@db:5432/training_db"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("DATABASE_URL", "APP_ENV", "LOG_LEVEL", "DB_CONNECT_TIMEOUT_SECONDS"):
        monkeypatch.delenv(variable, raising=False)


def test_missing_database_url_is_reported_clearly() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None)

    message = str(excinfo.value)
    assert "DATABASE_URL" in message
    assert ".env.example" in message


def test_database_url_must_use_psycopg_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "mysql://user:pw@db/training_db")

    with pytest.raises(ConfigurationError, match="postgresql\\+psycopg://"):
        load_settings(_env_file=None)


def test_all_invalid_values_are_reported_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SECONDS", "0")

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None)

    assert "LOG_LEVEL" in str(excinfo.value)
    assert "DB_CONNECT_TIMEOUT_SECONDS" in str(excinfo.value)


def test_valid_configuration_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = load_settings(_env_file=None)

    assert settings.database_url == VALID_URL
    assert settings.log_level == "DEBUG"
    assert settings.app_env == "local"
