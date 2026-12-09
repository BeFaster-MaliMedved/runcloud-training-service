"""Database engine for this service's own PostgreSQL database."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine

from app.core.config import Settings


def create_db_engine(settings: Settings) -> Engine:
    """Create the engine lazily: no connection is opened until it is first used."""
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": settings.db_connect_timeout_seconds},
    )
