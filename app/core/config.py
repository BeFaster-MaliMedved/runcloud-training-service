"""Service configuration, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, ValidationError, field_validator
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

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        if not value.startswith(DATABASE_URL_SCHEME):
            raise ValueError(
                f"must start with '{DATABASE_URL_SCHEME}', e.g. "
                f"{DATABASE_URL_SCHEME}training_app:<password>@localhost:5432/training_db"
            )
        return value


def load_settings(**overrides: object) -> Settings:
    """Build settings, turning validation errors into one actionable message."""
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            variable = "_".join(str(part) for part in error["loc"]).upper()
            problems.append(f"  - {variable}: {error['msg']}")
        raise ConfigurationError(
            f"{SERVICE_NAME}: invalid configuration\n"
            + "\n".join(problems)
            + "\nSet these environment variables or add them to a .env file (see .env.example)."
        ) from None


@lru_cache
def get_settings() -> Settings:
    return load_settings()
