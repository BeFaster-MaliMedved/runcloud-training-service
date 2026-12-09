"""Service configuration, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVICE_NAME = "training-service"
SERVICE_TITLE = "Training Plan Service"
SERVICE_VERSION = "0.1.0"

DATABASE_URL_SCHEME = "postgresql+psycopg://"


class ConfigurationError(RuntimeError):
    """Raised at startup when required configuration is missing or invalid."""


class Settings(BaseSettings):
    """All runtime settings. Field names map to upper-case environment variables."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["local", "test", "dev", "prod"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: str = Field(
        description="SQLAlchemy URL of this service's own database (postgresql+psycopg://...).",
    )
    db_connect_timeout_seconds: int = Field(default=3, ge=1, le=30)

    # Microsoft Entra External ID access-token validation.
    auth_tenant_id: str = Field(description="Directory (tenant) ID of the External ID tenant.")
    auth_oidc_metadata_url: str = Field(description="Tenant OpenID Connect metadata URL.")
    auth_audience: str = Field(
        description="Accepted token audience(s), comma-separated: the API application (client) ID."
    )
    auth_required_scopes: str = Field(
        default="RunCloud.Access", description="Space-separated delegated scopes required."
    )
    auth_jwks_cache_seconds: int = Field(default=3600, ge=60, le=86400)
    auth_http_timeout_seconds: float = Field(default=5, gt=0, le=30)

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        if not value.startswith(DATABASE_URL_SCHEME):
            raise ValueError(
                f"must start with '{DATABASE_URL_SCHEME}', e.g. "
                f"{DATABASE_URL_SCHEME}training_app:<password>@localhost:5432/training_db"
            )
        return value

    @field_validator("auth_tenant_id")
    @classmethod
    def _check_tenant_id(cls, value: str) -> str:
        try:
            return str(UUID(value))
        except ValueError:
            raise ValueError("must be the tenant's directory ID (a GUID)") from None

    @field_validator("auth_audience", "auth_required_scopes")
    @classmethod
    def _check_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value

    @model_validator(mode="after")
    def _check_metadata_url(self) -> Settings:
        scheme = urlparse(self.auth_oidc_metadata_url).scheme
        if scheme != "https" and not (scheme == "http" and self.app_env == "test"):
            raise ValueError(
                "AUTH_OIDC_METADATA_URL must use https (http is accepted only when APP_ENV=test)"
            )
        return self

    @property
    def auth_audiences(self) -> tuple[str, ...]:
        return tuple(part.strip() for part in self.auth_audience.split(",") if part.strip())

    @property
    def auth_required_scope_set(self) -> frozenset[str]:
        return frozenset(self.auth_required_scopes.split())


def load_settings(**overrides: object) -> Settings:
    """Build settings, turning validation errors into one actionable message."""
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            variable = "_".join(str(part) for part in error["loc"]).upper() or "SETTINGS"
            problems.append(f"  - {variable}: {error['msg']}")
        raise ConfigurationError(
            f"{SERVICE_NAME}: invalid configuration\n"
            + "\n".join(problems)
            + "\nSet these environment variables or add them to a .env file (see .env.example)."
        ) from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()
