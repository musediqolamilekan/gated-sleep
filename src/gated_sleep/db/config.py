"""Environment-driven configuration for PostgreSQL persistence."""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

SUPPORTED_URL_PREFIX = "postgresql+psycopg://"


class DatabaseConfigError(ValueError):
    """Raised when required database configuration is missing or invalid."""


def _validate_database_url(url: str, *, var_name: str) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise DatabaseConfigError(
            f"{var_name} must be set to a non-empty PostgreSQL URL."
        )
    if not cleaned.startswith(SUPPORTED_URL_PREFIX):
        raise DatabaseConfigError(
            f"{var_name} must use the synchronous psycopg 3 SQLAlchemy dialect "
            f"({SUPPORTED_URL_PREFIX!r})."
        )
    return cleaned


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    """Validated database settings loaded from environment variables.

    ``database_url`` is kept out of ``repr`` to reduce accidental credential
    exposure in logs or tracebacks.
    """

    database_url: str
    echo_sql: bool = False
    pool_pre_ping: bool = True

    def __repr__(self) -> str:
        return (
            f"DatabaseSettings(database_url='***', "
            f"echo_sql={self.echo_sql!r}, "
            f"pool_pre_ping={self.pool_pre_ping!r})"
        )


def load_database_settings(
    *,
    env_var: str = "DATABASE_URL",
    load_env_file: bool = True,
) -> DatabaseSettings:
    """Load database settings from the environment (and optionally ``.env``)."""
    if load_env_file:
        load_dotenv(override=False)

    raw_url = os.getenv(env_var)
    if raw_url is None:
        raise DatabaseConfigError(
            f"Missing required environment variable: {env_var}. "
            "See .env.example for the expected format."
        )

    database_url = _validate_database_url(raw_url, var_name=env_var)
    echo_sql = _parse_bool(os.getenv("DB_ECHO"), default=False)
    pool_pre_ping = _parse_bool(os.getenv("DB_POOL_PRE_PING"), default=True)

    return DatabaseSettings(
        database_url=database_url,
        echo_sql=echo_sql,
        pool_pre_ping=pool_pre_ping,
    )
