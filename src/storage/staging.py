"""
Staging storage backend for AutoBot v2 (opt-in Postgres).

SQLite remains the default backend. Staging mode is enabled explicitly via
AUTOBOT_STORAGE_BACKEND=postgres (or AUTOBOT_PG_DSN) and is intended for the
local pilot staging environment only — never for production data.

This module provides:
- staging_enabled(): whether the Postgres staging backend is active
- get_pg_dsn(): DSN from AUTOBOT_PG_DSN or component env vars (no secrets in code)
- get_pg_connection(): psycopg (v3) connection, clear error when driver missing
- placeholder(conn): "?" for sqlite3, "%s" for psycopg
- init_staging_schema(conn): versioned staging migrations (idempotent)
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any

from src.utils.logger import logger


def staging_enabled() -> bool:
    """True only when the operator explicitly opts into the Postgres staging backend."""
    backend = os.environ.get("AUTOBOT_STORAGE_BACKEND", "").strip().lower()
    if backend == "postgres":
        return True
    if backend and backend != "sqlite":
        logger.warning(f"Unknown AUTOBOT_STORAGE_BACKEND '{backend}'; falling back to SQLite.")
        return False
    # A DSN alone is not enough — require the explicit backend flag so a stray
    # DSN in the environment can never silently redirect writes off SQLite.
    return False


def get_pg_dsn() -> str:
    """Build the Postgres DSN from environment variables (credentials come from env, never code)."""
    dsn = (os.environ.get("DATABASE_URL") or os.environ.get("AUTOBOT_PG_DSN") or "").strip()
    if dsn:
        return dsn
    host = os.environ.get("AUTOBOT_PG_HOST", "127.0.0.1")
    port = os.environ.get("AUTOBOT_PG_PORT", "55432")
    db = os.environ.get("AUTOBOT_PG_DB", "autobot_staging")
    user = os.environ.get("AUTOBOT_PG_USER", "autobot_staging")
    password = os.environ.get("AUTOBOT_PG_PASSWORD", "")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def get_pg_connection():
    """Open a Postgres connection via psycopg (v3). Raises a clear error when the driver is absent."""
    try:
        import psycopg  # type: ignore
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError(
            "Postgres staging backend requires the 'psycopg' driver. "
            "Install it with: pip install 'psycopg[binary]' (or add psycopg[binary] to requirements)."
        ) from exc
    return psycopg.connect(get_pg_dsn(), autocommit=False, row_factory=psycopg.rows.dict_row)


def is_pg_connection(conn: Any) -> bool:
    """True when conn is a psycopg connection (not sqlite3)."""
    return not isinstance(conn, sqlite3.Connection)


def placeholder(conn: Any) -> str:
    """SQL parameter placeholder for the connection's dialect."""
    return "%s" if is_pg_connection(conn) else "?"


def init_staging_schema(conn: Any) -> None:
    """Run versioned staging migrations idempotently against the given connection."""
    from src.storage.staging_migrations import run_staging_migrations

    run_staging_migrations(conn)