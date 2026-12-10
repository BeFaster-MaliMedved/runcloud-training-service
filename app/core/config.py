"""Service configuration, loaded from environment variables (and an optional .env file)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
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

    # Other RunCloud services, called over the internal network (never through Kong). The
    # caller's own access token is relayed, so those services enforce the same user isolation.
    user_service_url: str = "http://user-service:8000"
    activity_service_url: str = "http://activity-service:8000"
    service_http_timeout_seconds: float = Field(default=5, gt=0, le=30)
    history_days: int = Field(default=30, ge=7, le=120)

    # Kafka: the worker publishes the outbox and consumes activity events.
    kafka_bootstrap_servers: str = "localhost:9094"
    kafka_training_plans_topic: str = "runcloud.training-plans"
    kafka_workouts_topic: str = "runcloud.workouts"
    kafka_activities_topic: str = "runcloud.activities"
    kafka_consumer_group: str = "training-service"
    consumer_max_attempts: int = Field(default=5, ge=1, le=50)

    # LLM provider. "mock" is deterministic and free; "openai_compatible" calls a documented
    # OpenAI-compatible chat completions API with JSON-schema structured output (Groq by default).
    llm_provider: Literal["mock", "openai_compatible"] = "mock"
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_model: str = "openai/gpt-oss-120b"
    llm_api_key: SecretStr | None = Field(default=None, description="Never commit it.")
    llm_timeout_seconds: float = Field(default=120, gt=0, le=600)
    llm_max_output_tokens: int = Field(default=12000, ge=1000, le=131072)
    llm_temperature: float = Field(default=0.2, ge=0, le=2)
    llm_reasoning_effort: Literal["", "low", "medium", "high"] = "low"
    llm_strict_schema: bool = True
    llm_max_concurrent: int = Field(default=2, ge=1, le=16)

    # Plan generation jobs.
    generation_max_attempts: int = Field(default=3, ge=1, le=10)
    generation_repair_attempts: int = Field(default=2, ge=0, le=5)
    generation_retry_base_seconds: int = Field(default=20, ge=1, le=3600)
    generation_lease_seconds: int = Field(default=600, ge=30, le=7200)
    generation_daily_limit: int = Field(default=10, ge=1, le=1000)
    generation_min_interval_seconds: int = Field(default=30, ge=0, le=3600)
    draft_max_age_hours: int = Field(default=72, ge=1, le=720)
    max_plan_weeks: int = Field(default=26, ge=4, le=52)

    # Validation limits (training constraints; see docs/development/plan-generation.md).
    max_weekly_increase_pct: float = Field(default=15, ge=0, le=100)
    max_weekly_increase_km: float = Field(default=6, ge=0, le=50)
    max_long_run_step_km: float = Field(default=3.5, ge=0.5, le=20)

    # Worker loop.
    # Shared secret of the AI Coach Service for /internal/v1 (proposal validation/application).
    # Unset: the internal endpoints answer 503. Kong never routes /internal paths.
    internal_coach_token: SecretStr | None = Field(
        default=None, min_length=32, description="Never commit it."
    )
    # Shared secret of the Progress Service for /internal/v1/progress (read-only plan snapshots
    # for analytics backfill and rebuild). Unset: those endpoints answer 503.
    internal_progress_token: SecretStr | None = Field(
        default=None, min_length=32, description="Never commit it."
    )

    worker_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    outbox_batch_size: int = Field(default=100, ge=1, le=1000)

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

    @model_validator(mode="after")
    def _check_llm(self) -> Settings:
        if self.llm_provider == "openai_compatible":
            if self.llm_api_key is None or not self.llm_api_key.get_secret_value().strip():
                raise ValueError("LLM_API_KEY is required when LLM_PROVIDER=openai_compatible")
            scheme = urlparse(self.llm_base_url).scheme
            if scheme != "https" and self.app_env != "test":
                raise ValueError("LLM_BASE_URL must use https (http only when APP_ENV=test)")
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
