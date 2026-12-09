from __future__ import annotations

import pytest

from app.core.config import ConfigurationError, load_settings

VALID_AUTH = {
    "AUTH_TENANT_ID": "11111111-2222-3333-4444-555555555555",
    "AUTH_OIDC_METADATA_URL": "https://example.ciamlogin.com/t/v2.0/.well-known/openid-configuration",
    "AUTH_AUDIENCE": "66666666-7777-8888-9999-000000000000",
}
VALID_URL = "postgresql+psycopg://training_app:secret@db:5432/training_db"


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("DATABASE_URL", "APP_ENV", "LOG_LEVEL", "DB_CONNECT_TIMEOUT_SECONDS"):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in VALID_AUTH.items():
        monkeypatch.setenv(variable, value)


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


def test_missing_auth_configuration_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    for variable in VALID_AUTH:
        monkeypatch.delenv(variable)

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings(_env_file=None)

    for variable in VALID_AUTH:
        assert variable in str(excinfo.value)


def test_tenant_id_must_be_a_guid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    monkeypatch.setenv("AUTH_TENANT_ID", "contoso.onmicrosoft.com")

    with pytest.raises(ConfigurationError, match="AUTH_TENANT_ID"):
        load_settings(_env_file=None)


@pytest.mark.parametrize(
    ("app_env", "accepted"), [("test", True), ("local", False), ("prod", False)]
)
def test_plain_http_metadata_is_only_allowed_in_tests(
    monkeypatch: pytest.MonkeyPatch, app_env: str, accepted: bool
) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv(
        "AUTH_OIDC_METADATA_URL", "http://test-idp:8080/.well-known/openid-configuration"
    )

    if accepted:
        assert load_settings(_env_file=None).app_env == "test"
    else:
        with pytest.raises(ConfigurationError, match="must use https"):
            load_settings(_env_file=None)


def test_audiences_and_scopes_are_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", VALID_URL)
    monkeypatch.setenv("AUTH_AUDIENCE", "aud-1, aud-2")
    monkeypatch.setenv("AUTH_REQUIRED_SCOPES", "RunCloud.Access Other.Scope")

    settings = load_settings(_env_file=None)

    assert settings.auth_audiences == ("aud-1", "aud-2")
    assert settings.auth_required_scope_set == {"RunCloud.Access", "Other.Scope"}
