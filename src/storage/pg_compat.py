"""
Full PostgreSQL production database adapter, dialect translation, connection pooling,
complete 55-table/58-index schema migrations, and validation for AutoBot.
"""

from __future__ import annotations

import os
import queue
import re
import threading
import time
from typing import Any, Callable, Iterable, Sequence, TypeVar

T = TypeVar("T")

# Primary/unique conflict targets used when rewriting SQLite `INSERT OR REPLACE`
UPSERT_CONFLICTS: dict[str, tuple[str, ...]] = {
    "users": ("email",),
    "user_sessions": ("token",),
    "candidate_profiles": ("user_id",),
    "profile_facts": ("user_id", "fact_key"),
    "job_preferences": ("user_id",),
    "dispatch_policy": ("user_id",),
    "dispatch_keys": ("user_id", "identity"),
    "dispatch_attempts": ("attempt",),
    "review_memory": ("user_id", "scope"),
    "review_memory_rules": ("user_id", "scope"),
    "worker_heartbeats": ("worker_id",),
    "origin_cooldown": ("origin",),
    "schema_migrations": ("version",),
    "canonical_jobs": ("job_id",),
    "job_matches": ("user_id", "job_key"),
    "search_runs": ("user_id",),
    "application_queue": ("user_id", "job_key"),
    "applications": ("user_id", "job_id"),
    "api_credentials_meta": ("provider_id",),
    "ingestion_checkpoints": ("source_id",),
    "scheduler_leases": ("resource_key",),
    "source_registry": ("source_id",),
    "source_usage": ("source_id", "period_ym"),
    "job_sources": ("source_type", "board_token_or_slug"),
    "learned_qa_rules": ("user_id", "normalized_question"),
    "pending_form_questions": ("user_id", "job_id", "normalized_question"),
    "resume_match_cache": ("user_id", "job_key", "resume_hash", "content_hash"),
    "crawl_tasks": ("task_type", "target_key"),
    "canonical_job_sources": ("source_id", "source_record_id"),
    "job_aliases": ("normalized_url",),
    "job_identities": ("identity_namespace", "identity_value"),
    "board_aliases": ("alias_url",),
    "company_aliases": ("alias_name", "alias_domain"),
    "companies": ("normalized_name", "primary_domain"),
    "ats_boards": ("provider", "tenant_key", "career_site_key"),
    "application_forms": ("job_id", "normalized_form_url"),
    "discovery_candidates": ("source_id", "source_record_id"),
    "alert_notifications": ("alert_id", "canonical_job_id"),
    "sync_runs": ("sync_run_id",),
    "jobs": ("stable_id",),
    "job_alerts": ("id",),
}

# Ordered columns for column-list-free INSERT OR REPLACE INTO <tbl> VALUES(...)
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "job_matches": ("user_id", "job_key", "generation", "revision", "score", "eligibility", "provider"),
    "origin_cooldown": ("origin", "until_ts"),
    "dispatch_keys": ("user_id", "identity", "attempt"),
    "review_memory": ("user_id", "scope", "answer", "updated", "label", "options"),
    "schema_migrations": ("version", "applied_at", "description"),
}

# Tables with auto-generated integer `id` PKs where plain INSERT populates cur.lastrowid
TABLES_WITH_SERIAL_ID = {
    "users",
    "sessions",
    "candidate_profiles",
    "profile_facts",
    "resume_versions",
    "resume_evidence",
    "job_preferences",
    "job_sources",
    "job_requirements",
    "jobs",
    "applications",
    "application_events",
    "application_forms",
    "application_packs",
    "application_queue",
    "attempt_events",
    "audit_logs",
    "board_aliases",
    "canonical_job_sources",
    "company_aliases",
    "crawl_tasks",
    "discovery_candidates",
    "job_aliases",
    "job_identities",
    "job_merge_history",
    "learned_qa_rules",
    "match_evaluations",
    "pending_form_questions",
    "source_usage",
    "sync_runs",
    "verification_history",
    "groq_usage_logs",
    "browser_usage_logs",
    "alert_notifications",
}


class CompatRow:
    """Row supporting both dict-key access (`row['col']`) and index access (`row[0]`), like sqlite3.Row."""

    def __init__(self, data: dict[str, Any]):
        self._data = dict(data)
        self._keys = list(self._data.keys())
        self._vals = list(self._data.values())

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._vals[key]
        return self._data[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def keys(self) -> list[str]:
        return list(self._keys)

    def items(self):
        return self._data.items()

    def values(self):
        return self._data.values()

    def __iter__(self):
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __repr__(self) -> str:
        return f"CompatRow({self._data!r})"


def is_integrity_error(exc: BaseException) -> bool:
    """True for SQLite or PostgreSQL unique/FK/NOT NULL constraint violations."""
    name = type(exc).__name__
    pgcode = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or ""
    return (
        "IntegrityError" in name
        or "UniqueViolation" in name
        or "ForeignKeyViolation" in name
        or str(pgcode).startswith("23")
    )


def is_transient_db_error(exc: BaseException) -> bool:
    """True for lock contention, serialization conflicts, deadlocks, or pool drops."""
    msg = str(exc).lower()
    name = type(exc).__name__
    pgcode = str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "")
    return (
        "locked" in msg
        or "deadlock" in msg
        or "serialization" in msg
        or "timeout" in msg
        or pgcode in ("40001", "40P01", "55P03", "57014")
        or any(k in name for k in ("Deadlock", "Serialization", "LockNotAvailable", "OperationalError"))
    )


def run_pg_with_retry(fn: Callable[[], T], *, attempts: int = 4, base_delay: float = 0.05) -> T:
    """Bounded retry helper for transient PostgreSQL serialization/deadlock errors."""
    last_exc: BaseException | None = None
    for idx in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if idx == attempts - 1 or not is_transient_db_error(exc):
                raise
            time.sleep(base_delay * (2**idx))
    assert last_exc is not None
    raise last_exc


def acquire_user_tx_lock(conn: Any, user_id: int) -> None:
    """Acquire a transaction-scoped PostgreSQL advisory lock serializing per-user reservations."""
    if getattr(conn, "is_postgres", False):
        conn.execute("SELECT pg_advisory_xact_lock(?)", (int(user_id),))


def _escape_percent_with_params(sql: str) -> str:
    """Escape literal '%' (such as LIKE '%foo%') when binding params in psycopg v3."""
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_sq and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_sq = not in_sq
        elif ch == "%":
            if not in_sq and i + 1 < n and sql[i + 1] == "s":
                out.append("%s")
                i += 2
                continue
            if i + 1 < n and sql[i + 1] == "%":
                out.append("%%")
                i += 2
                continue
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _replace_qmarks(sql: str) -> str:
    """Convert SQLite `?` bind placeholders outside single-quoted literals to psycopg `%s`."""
    out: list[str] = []
    in_sq = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_sq and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_sq = not in_sq
        elif ch == "?" and not in_sq:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _rewrite_insert_or_replace(sql: str) -> str:
    m = re.match(
        r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(([^)]+)\))?\s*VALUES\s*\((.+)\)\s*;?\s*$",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "INSERT INTO", sql, flags=re.IGNORECASE)
    table = m.group(1).lower()
    raw_cols = m.group(2)
    cols = [c.strip() for c in raw_cols.split(",")] if raw_cols else list(TABLE_COLUMNS.get(table, ()))
    vals = m.group(3).strip()
    if not cols:
        return re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "INSERT INTO", sql, flags=re.IGNORECASE)
    conflict_cols = UPSERT_CONFLICTS.get(table)
    if not conflict_cols:
        return f"INSERT INTO {table}({', '.join(cols)}) VALUES({vals}) ON CONFLICT DO NOTHING"
    update_cols = [c for c in cols if c not in conflict_cols]
    conflict_clause = ", ".join(conflict_cols)
    if update_cols:
        sets = ", ".join(f"{c}=EXCLUDED.{c}" for c in update_cols)
        return (
            f"INSERT INTO {table}({', '.join(cols)}) VALUES({vals}) "
            f"ON CONFLICT({conflict_clause}) DO UPDATE SET {sets}"
        )
    return f"INSERT INTO {table}({', '.join(cols)}) VALUES({vals}) ON CONFLICT({conflict_clause}) DO NOTHING"


def translate_sqlite_sql(sql: str) -> tuple[str, bool]:
    """Translate common SQLite SQL idioms to PostgreSQL SQL cleanly."""
    stripped = sql.strip()
    upper = stripped.upper()

    if upper.startswith("PRAGMA "):
        return "", False
    if upper in ("BEGIN", "BEGIN IMMEDIATE", "BEGIN DEFERRED", "BEGIN EXCLUSIVE"):
        return "BEGIN", False

    out = _replace_qmarks(sql)

    if re.search(r"\bSELECT\s+name\s+FROM\s+sqlite_master\b", out, re.IGNORECASE):
        out = re.sub(
            r"\bSELECT\s+name\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*%s",
            "SELECT table_name AS name FROM information_schema.tables WHERE table_schema='public' AND table_name=%s",
            out,
            flags=re.IGNORECASE,
        )

    if re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", out, re.IGNORECASE):
        out = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", out, flags=re.IGNORECASE)
        if "ON CONFLICT" not in out.upper():
            out = out.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    elif re.search(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", out, re.IGNORECASE):
        out = _rewrite_insert_or_replace(out)

    out = re.sub(r"\bunixepoch\s*\(\s*\)", "EXTRACT(EPOCH FROM NOW())::BIGINT", out, flags=re.IGNORECASE)
    out = re.sub(
        r"\bunixepoch\s*\(\s*([^)]+?)\s*\)",
        r"EXTRACT(EPOCH FROM autobot_try_ts(CAST(\1 AS TEXT)))::BIGINT",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bjulianday\s*\(\s*'now'\s*\)",
        "(EXTRACT(EPOCH FROM NOW()) / 86400.0 + 2440587.5)",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bjulianday\s*\(\s*([^)]+?)\s*\)",
        r"autobot_try_julianday(CAST(\1 AS TEXT))",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bjson_valid\s*\(\s*([^)]+?)\s*\)",
        r"(autobot_json_valid(CAST(\1 AS TEXT)) = 1)",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bdatetime\s*\(\s*'now'\s*,\s*'([+-]?\d+)\s+(seconds?|minutes?|hours?|days?)'\s*\)",
        r"to_char((NOW() AT TIME ZONE 'UTC' + INTERVAL '\1 \2'), 'YYYY-MM-DD HH24:MI:SS')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bdatetime\s*\(\s*([^,)]+?)\s*,\s*'unixepoch'\s*\)",
        r"to_char(to_timestamp(\1) AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bstrftime\s*\(\s*'%Y-%m-%d'\s*,\s*'now'\s*\)",
        "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bstrftime\s*\(\s*'%Y-%m'\s*,\s*'now'\s*\)",
        "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bstrftime\s*\(\s*'%Y-%m-%d'\s*,\s*([^)]+?)\s*\)",
        r"to_char(autobot_try_ts(CAST(\1 AS TEXT)) AT TIME ZONE 'UTC', 'YYYY-MM-DD')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bstrftime\s*\(\s*'%Y-%m'\s*,\s*([^)]+?)\s*\)",
        r"to_char(autobot_try_ts(CAST(\1 AS TEXT)) AT TIME ZONE 'UTC', 'YYYY-MM')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bdate\s*\(\s*'now'\s*\)", "(CURRENT_DATE)::TEXT", out, flags=re.IGNORECASE)
    out = re.sub(r"\binstr\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)", r"strpos(\1, \2)", out, flags=re.IGNORECASE)
    out = re.sub(
        r"\bjson_extract\s*\(\s*([^,]+?)\s*,\s*'\$\.([A-Za-z0-9_]+)'\s*\)",
        r"(NULLIF(\1,'')::jsonb ->> '\2')",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bsum\s*\(\s*state\s*=\s*'submitted'\s+and\s+receipt\s*!=\s*''\s*\)",
        "SUM(CASE WHEN state='submitted' AND receipt<>'' THEN 1 ELSE 0 END)",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\border\s+by\s+state\s*=\s*'approved'\s+desc",
        "ORDER BY (state='approved') DESC",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(r"\bmax\s*\(\s*search_runs\.discover\s*,\s*excluded\.discover\s*\)", "GREATEST(search_runs.discover, excluded.discover)", out, flags=re.IGNORECASE)
    out = re.sub(r"\bREGEXP\b", "~*", out, flags=re.IGNORECASE)
    out = re.sub(r"\bCOLLATE\s+NOCASE\b", "", out, flags=re.IGNORECASE)

    add_returning_id = False
    ins = re.match(r"^\s*INSERT\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\b", out, re.IGNORECASE)
    if ins and "RETURNING" not in out.upper():
        tbl = ins.group(1).lower()
        if tbl in TABLES_WITH_SERIAL_ID:
            out = out.rstrip().rstrip(";") + " RETURNING id"
            add_returning_id = True

    return out, add_returning_id


class _CompatCursor:
    def __init__(self, rows: list[CompatRow] | None = None, rowcount: int = 0, lastrowid: int | None = None):
        self._rows = rows or []
        self._pos = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid

    def fetchone(self) -> CompatRow | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[CompatRow]:
        rem = self._rows[self._pos :]
        self._pos = len(self._rows)
        return rem

    def __iter__(self):
        return iter(self._rows)


class _BoundedPgPool:
    """Thread-safe bounded connection pool for psycopg v3 with statement timeout."""

    def __init__(self, dsn: str, *, max_size: int = 20, statement_timeout_ms: int = 30000):
        self.dsn = dsn
        self.max_size = max(2, max_size)
        self.statement_timeout_ms = max(1000, statement_timeout_ms)
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=self.max_size)
        self._lock = threading.Lock()
        self._created = 0

    def _connect_new(self) -> Any:
        import psycopg  # type: ignore

        raw = psycopg.connect(
            self.dsn,
            autocommit=False,
            row_factory=psycopg.rows.dict_row,
            options=f"-c statement_timeout={self.statement_timeout_ms}",
        )
        return raw

    def acquire(self) -> Any:
        while True:
            try:
                raw = self._idle.get_nowait()
            except queue.Empty:
                raw = None
            if raw is None:
                break
            try:
                if not raw.closed and not raw.broken:
                    raw.rollback()
                    return raw
                raw.close()
            except Exception:
                try:
                    raw.close()
                except Exception:
                    pass
            with self._lock:
                self._created = max(0, self._created - 1)

        with self._lock:
            self._created += 1
        try:
            return self._connect_new()
        except Exception:
            with self._lock:
                self._created = max(0, self._created - 1)
            raise

    def release(self, raw: Any) -> None:
        if raw is None:
            return
        try:
            if raw.closed or raw.broken:
                raw.close()
                with self._lock:
                    self._created = max(0, self._created - 1)
                return
            raw.rollback()
            self._idle.put_nowait(raw)
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            with self._lock:
                self._created = max(0, self._created - 1)

    def close_all(self) -> None:
        while True:
            try:
                raw = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                raw.close()
            except Exception:
                pass
        with self._lock:
            self._created = 0


_POOLS: dict[tuple[str, int], _BoundedPgPool] = {}
_POOLS_LOCK = threading.Lock()


def _get_pool(dsn: str) -> _BoundedPgPool:
    timeout_ms = int(os.getenv("AUTOBOT_PG_STATEMENT_TIMEOUT_MS", "30000"))
    key = (dsn, timeout_ms)
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            max_size = int(os.getenv("AUTOBOT_PG_POOL_SIZE", "20"))
            pool = _BoundedPgPool(dsn, max_size=max_size, statement_timeout_ms=timeout_ms)
            _POOLS[key] = pool
        return pool


def close_postgres_pools() -> None:
    """Close all idle pooled PostgreSQL connections (e.g. during shutdown/test teardown)."""
    with _POOLS_LOCK:
        for pool in _POOLS.values():
            pool.close_all()
        _POOLS.clear()


class PostgresCompatConnection:
    """Context-managed psycopg connection translating SQLite dialect idioms cleanly."""

    is_postgres = True

    def __init__(self, raw_conn: Any, pool: _BoundedPgPool | None = None):
        self._conn = raw_conn
        self._pool = pool
        self._closed = False

    def __enter__(self) -> "PostgresCompatConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            self._pool.release(self._conn)
        else:
            self._conn.close()

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _CompatCursor:
        translated, added_ret = translate_sqlite_sql(sql)
        if not translated:
            return _CompatCursor()
        if translated == "BEGIN":
            return _CompatCursor()

        if params:
            translated = _escape_percent_with_params(translated)
            cur = self._conn.execute(translated, tuple(params))
        else:
            cur = self._conn.execute(translated)
        lastrowid = None
        rows: list[CompatRow] = []
        if cur.description is not None:
            raw_rows = cur.fetchall()
            rows = [CompatRow(r if isinstance(r, dict) else dict(zip([d[0] for d in cur.description], r))) for r in raw_rows]
            if added_ret and rows:
                lastrowid = rows[0].get("id")
        return _CompatCursor(rows=rows, rowcount=cur.rowcount or 0, lastrowid=lastrowid)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> None:
        for params in seq_of_params:
            self.execute(sql, params)


def open_postgres_connection(dsn: str | None = None, *, pooled: bool = True) -> PostgresCompatConnection:
    import psycopg  # type: ignore

    target_dsn = (dsn or os.getenv("DATABASE_URL") or os.getenv("AUTOBOT_PG_DSN") or "").strip()
    if not target_dsn:
        from src.storage.staging import get_pg_dsn

        target_dsn = get_pg_dsn()
    if pooled:
        pool = _get_pool(target_dsn)
        return PostgresCompatConnection(pool.acquire(), pool=pool)
    timeout_ms = int(os.getenv("AUTOBOT_PG_STATEMENT_TIMEOUT_MS", "30000"))
    raw = psycopg.connect(
        target_dsn,
        autocommit=False,
        row_factory=psycopg.rows.dict_row,
        options=f"-c statement_timeout={timeout_ms}",
    )
    return PostgresCompatConnection(raw, pool=None)


REQUIRED_PRODUCTION_TABLES = (
    "users",
    "user_sessions",
    "candidate_profiles",
    "resume_versions",
    "profile_facts",
    "resume_evidence",
    "job_preferences",
    "companies",
    "company_aliases",
    "ats_boards",
    "board_aliases",
    "board_observations",
    "job_sources",
    "crawl_tasks",
    "scheduler_leases",
    "canonical_jobs",
    "canonical_job_sources",
    "job_aliases",
    "job_identities",
    "job_merge_history",
    "discovery_candidates",
    "verification_history",
    "application_forms",
    "jobs",
    "job_requirements",
    "match_evaluations",
    "application_packs",
    "application_events",
    "search_runs",
    "job_matches",
    "dispatch_policy",
    "application_queue",
    "dispatch_keys",
    "dispatch_attempts",
    "attempt_events",
    "origin_cooldown",
    "review_memory",
    "review_memory_rules",
    "learned_qa_rules",
    "pending_form_questions",
    "applications",
    "sessions",
    "audit_logs",
    "job_alerts",
    "alert_notifications",
    "source_registry",
    "source_usage",
    "api_credentials_meta",
    "ingestion_checkpoints",
    "sync_runs",
    "resume_match_cache",
    "groq_usage_logs",
    "browser_usage_logs",
    "worker_heartbeats",
    "schema_migrations",
)


def run_postgres_migrations(conn: PostgresCompatConnection) -> None:
    """Create and migrate all 55 AutoBot production tables, functions, and indexes in PostgreSQL."""
    raw = conn._conn
    raw.execute(
        """
        CREATE OR REPLACE FUNCTION autobot_try_ts(val TEXT) RETURNS TIMESTAMPTZ AS $$
        BEGIN
            IF val IS NULL OR BTRIM(val) = '' THEN
                RETURN NULL;
            END IF;
            RETURN BTRIM(val)::timestamptz;
        EXCEPTION WHEN OTHERS THEN
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql IMMUTABLE;

        CREATE OR REPLACE FUNCTION autobot_try_julianday(val TEXT) RETURNS DOUBLE PRECISION AS $$
        DECLARE
            ts TIMESTAMPTZ;
        BEGIN
            ts := autobot_try_ts(val);
            IF ts IS NULL THEN
                RETURN NULL;
            END IF;
            RETURN EXTRACT(EPOCH FROM ts) / 86400.0 + 2440587.5;
        END;
        $$ LANGUAGE plpgsql IMMUTABLE;

        CREATE OR REPLACE FUNCTION autobot_json_valid(val TEXT) RETURNS INTEGER AS $$
        BEGIN
            IF val IS NULL OR BTRIM(val) = '' THEN
                RETURN 0;
            END IF;
            PERFORM BTRIM(val)::jsonb;
            RETURN 1;
        EXCEPTION WHEN OTHERS THEN
            RETURN 0;
        END;
        $$ LANGUAGE plpgsql IMMUTABLE;

        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            description TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            is_admin INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS user_sessions (
            token TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            email TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS token TEXT;
        CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at ON user_sessions(expires_at);
        CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id);

        CREATE TABLE IF NOT EXISTS candidate_profiles (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            full_name TEXT NOT NULL DEFAULT '',
            email TEXT,
            phone TEXT,
            location TEXT,
            country TEXT,
            headline TEXT,
            summary TEXT,
            technical_skills TEXT DEFAULT '[]',
            primary_skills TEXT DEFAULT '[]',
            secondary_skills TEXT DEFAULT '[]',
            experience TEXT DEFAULT '[]',
            projects TEXT DEFAULT '[]',
            education TEXT DEFAULT '[]',
            certifications TEXT DEFAULT '[]',
            achievements TEXT DEFAULT '[]',
            contact_info TEXT DEFAULT '{}',
            linkedin_url TEXT,
            portfolio_url TEXT,
            github_url TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            first_name TEXT NOT NULL DEFAULT '',
            middle_name TEXT NOT NULL DEFAULT '',
            last_name TEXT NOT NULL DEFAULT '',
            country_calling_code TEXT NOT NULL DEFAULT '',
            personal_website TEXT NOT NULL DEFAULT '',
            explicit_years_experience TEXT NOT NULL DEFAULT '',
            spoken_languages TEXT NOT NULL DEFAULT '[]'
        );
        CREATE INDEX IF NOT EXISTS idx_candidate_profiles_user_id ON candidate_profiles(user_id);

        CREATE TABLE IF NOT EXISTS resume_versions (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            version_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            parsed_data TEXT DEFAULT '{}',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            object_key TEXT NOT NULL DEFAULT ''
        );
        ALTER TABLE resume_versions ADD COLUMN IF NOT EXISTS object_key TEXT NOT NULL DEFAULT '';
        CREATE INDEX IF NOT EXISTS idx_resume_versions_user_id ON resume_versions(user_id);

        CREATE TABLE IF NOT EXISTS profile_facts (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            fact_key TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            value_json TEXT NOT NULL DEFAULT '""',
            source TEXT NOT NULL DEFAULT 'resume',
            resume_version BIGINT,
            supporting_text TEXT NOT NULL DEFAULT '',
            verification_status TEXT NOT NULL DEFAULT 'extracted',
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, fact_key)
        );
        CREATE INDEX IF NOT EXISTS idx_profile_facts_user ON profile_facts(user_id, category);

        CREATE TABLE IF NOT EXISTS resume_evidence (
            id BIGSERIAL PRIMARY KEY,
            resume_version_id BIGINT NOT NULL REFERENCES resume_versions(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            section TEXT NOT NULL,
            content TEXT NOT NULL,
            metadata TEXT DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_resume_evidence_user ON resume_evidence(user_id, resume_version_id);

        CREATE TABLE IF NOT EXISTS job_preferences (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            employment_types TEXT DEFAULT '["full-time"]',
            target_roles TEXT DEFAULT '[]',
            primary_skills TEXT DEFAULT '[]',
            secondary_skills TEXT DEFAULT '[]',
            experience_level TEXT DEFAULT 'mid-senior',
            work_arrangement TEXT DEFAULT 'remote',
            target_locations TEXT DEFAULT '[]',
            eligible_countries TEXT DEFAULT '[]',
            min_salary DOUBLE PRECISION DEFAULT 0.0,
            min_fit_threshold DOUBLE PRECISION DEFAULT 60.0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            screening_answers TEXT DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_job_preferences_user_id ON job_preferences(user_id);

        CREATE TABLE IF NOT EXISTS companies (
            id TEXT PRIMARY KEY,
            canonical_name TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            primary_domain TEXT NOT NULL DEFAULT '',
            website_url TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            industry TEXT NOT NULL DEFAULT '',
            hq_country TEXT NOT NULL DEFAULT '',
            company_size TEXT NOT NULL DEFAULT '',
            career_page_url TEXT NOT NULL DEFAULT '',
            ats_provider TEXT NOT NULL DEFAULT '',
            last_synced_at TEXT NOT NULL DEFAULT '',
            UNIQUE(normalized_name, primary_domain)
        );
        CREATE INDEX IF NOT EXISTS idx_companies_domain ON companies(primary_domain);

        CREATE TABLE IF NOT EXISTS company_aliases (
            id BIGSERIAL PRIMARY KEY,
            company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            alias_name TEXT NOT NULL DEFAULT '',
            alias_domain TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(alias_name, alias_domain)
        );
        CREATE INDEX IF NOT EXISTS idx_company_alias_domain ON company_aliases(alias_domain);
        CREATE INDEX IF NOT EXISTS idx_company_alias_name ON company_aliases(alias_name);

        CREATE TABLE IF NOT EXISTS ats_boards (
            id TEXT PRIMARY KEY,
            company_id TEXT REFERENCES companies(id) ON DELETE SET NULL,
            provider TEXT NOT NULL,
            tenant_key TEXT NOT NULL,
            career_site_key TEXT NOT NULL DEFAULT 'default',
            board_url TEXT NOT NULL DEFAULT '',
            api_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            last_verified_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(provider, tenant_key, career_site_key)
        );
        CREATE INDEX IF NOT EXISTS idx_ats_boards_provider ON ats_boards(provider, tenant_key);

        CREATE TABLE IF NOT EXISTS board_aliases (
            id BIGSERIAL PRIMARY KEY,
            board_id TEXT NOT NULL REFERENCES ats_boards(id) ON DELETE CASCADE,
            alias_url TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS board_observations (
            provider TEXT NOT NULL,
            tenant TEXT NOT NULL,
            ts BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT,
            requests INTEGER NOT NULL,
            fetch_ms INTEGER NOT NULL,
            process_ms INTEGER NOT NULL,
            success INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_board_observed ON board_observations(ts);

        CREATE TABLE IF NOT EXISTS job_sources (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            board_token_or_slug TEXT NOT NULL,
            base_url TEXT,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            refresh_interval INTEGER DEFAULT 3600,
            status TEXT DEFAULT 'active',
            last_synced_at TEXT DEFAULT '',
            concurrency_limit INTEGER DEFAULT 2,
            failure_count INTEGER DEFAULT 0,
            last_error TEXT DEFAULT '',
            last_success_at TEXT DEFAULT '',
            last_failure_at TEXT DEFAULT '',
            next_sync_at TEXT DEFAULT '',
            last_sync_complete INTEGER DEFAULT 0,
            last_retrieved_count INTEGER DEFAULT 0,
            last_expired_count INTEGER DEFAULT 0,
            activity_tier TEXT NOT NULL DEFAULT 'normal',
            etag TEXT NOT NULL DEFAULT '',
            last_modified_hdr TEXT NOT NULL DEFAULT '',
            empty_streak INTEGER NOT NULL DEFAULT 0,
            jobs_added_last_run INTEGER NOT NULL DEFAULT 0,
            UNIQUE(source_type, board_token_or_slug)
        );
        CREATE INDEX IF NOT EXISTS idx_job_sources_status ON job_sources(status);
        CREATE INDEX IF NOT EXISTS idx_js_due ON job_sources(is_active, status, next_sync_at, activity_tier, failure_count);

        CREATE TABLE IF NOT EXISTS crawl_tasks (
            id BIGSERIAL PRIMARY KEY,
            task_type TEXT NOT NULL,
            target_key TEXT NOT NULL,
            target_url TEXT NOT NULL DEFAULT '',
            priority INTEGER NOT NULL DEFAULT 50,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_run_at TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(task_type, target_key)
        );

        CREATE TABLE IF NOT EXISTS scheduler_leases (
            resource_key TEXT PRIMARY KEY,
            owner_token TEXT NOT NULL,
            acquired_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            last_heartbeat_at TEXT NOT NULL,
            metadata TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_scheduler_leases_expires ON scheduler_leases(expires_at);

        CREATE TABLE IF NOT EXISTS canonical_jobs (
            job_id TEXT PRIMARY KEY,
            seq_id BIGSERIAL,
            company_id TEXT REFERENCES companies(id) ON DELETE SET NULL,
            board_id TEXT REFERENCES ats_boards(id) ON DELETE SET NULL,
            ats_provider TEXT NOT NULL DEFAULT 'custom_website',
            ats_tenant TEXT NOT NULL DEFAULT '',
            ats_job_id TEXT NOT NULL DEFAULT '',
            requisition_id TEXT DEFAULT '',
            title TEXT NOT NULL,
            location TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            workplace_type TEXT NOT NULL DEFAULT 'on-site',
            employment_type TEXT NOT NULL DEFAULT 'full-time',
            description TEXT NOT NULL DEFAULT '',
            description_status TEXT NOT NULL DEFAULT 'PENDING',
            job_url TEXT NOT NULL DEFAULT '',
            apply_url TEXT NOT NULL DEFAULT '',
            application_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
            job_status TEXT NOT NULL DEFAULT 'OPEN',
            source_count INTEGER NOT NULL DEFAULT 1,
            legacy_job_id BIGINT,
            discovered_at TEXT NOT NULL,
            verified_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            posted_at TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL DEFAULT '',
            last_seen_at TEXT NOT NULL DEFAULT '',
            last_verified_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            closed_at TEXT NOT NULL DEFAULT '',
            employer_location TEXT NOT NULL DEFAULT '',
            job_location TEXT NOT NULL DEFAULT '',
            visa_sponsorship TEXT NOT NULL DEFAULT 'unknown',
            relocation_assistance TEXT NOT NULL DEFAULT 'unknown',
            work_authorization TEXT NOT NULL DEFAULT '',
            remote_geo_restrictions TEXT NOT NULL DEFAULT '',
            international_eligible TEXT NOT NULL DEFAULT 'unknown',
            eligibility_evidence TEXT NOT NULL DEFAULT '',
            salary_text TEXT NOT NULL DEFAULT '',
            salary_currency TEXT NOT NULL DEFAULT '',
            language_code TEXT NOT NULL DEFAULT '',
            publication_source TEXT DEFAULT '',
            publication_precision TEXT DEFAULT ''
        );
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS seq_id BIGSERIAL;
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS employment_type TEXT NOT NULL DEFAULT 'full-time';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS description_status TEXT NOT NULL DEFAULT 'PENDING';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS job_url TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS source_count INTEGER NOT NULL DEFAULT 1;
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS verified_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS first_seen_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS last_seen_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS last_verified_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS closed_at TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS employer_location TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS job_location TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS visa_sponsorship TEXT NOT NULL DEFAULT 'unknown';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS relocation_assistance TEXT NOT NULL DEFAULT 'unknown';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS work_authorization TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS remote_geo_restrictions TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS international_eligible TEXT NOT NULL DEFAULT 'unknown';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS eligibility_evidence TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS salary_text TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS salary_currency TEXT NOT NULL DEFAULT '';
        ALTER TABLE canonical_jobs ADD COLUMN IF NOT EXISTS language_code TEXT NOT NULL DEFAULT '';
        CREATE INDEX IF NOT EXISTS idx_canonical_jobs_company ON canonical_jobs(company_id, title);
        CREATE INDEX IF NOT EXISTS idx_canonical_jobs_status ON canonical_jobs(application_status, job_status);
        CREATE INDEX IF NOT EXISTS idx_cj_board_posting ON canonical_jobs(ats_provider, ats_tenant, ats_job_id);
        CREATE INDEX IF NOT EXISTS idx_cj_company_status ON canonical_jobs(company_id, job_status);
        CREATE INDEX IF NOT EXISTS idx_cj_country ON canonical_jobs(country, visa_sponsorship, international_eligible);
        CREATE INDEX IF NOT EXISTS idx_cj_freshness ON canonical_jobs(job_status, application_status, posted_at DESC, first_seen_at DESC);
        CREATE INDEX IF NOT EXISTS idx_cj_last_seen ON canonical_jobs(last_seen_at);
        CREATE INDEX IF NOT EXISTS idx_cj_legacy ON canonical_jobs(legacy_job_id);
        CREATE INDEX IF NOT EXISTS idx_cj_provider ON canonical_jobs(ats_provider, job_status);
        CREATE INDEX IF NOT EXISTS idx_cj_title ON canonical_jobs(title);
        CREATE INDEX IF NOT EXISTS idx_cj_seq ON canonical_jobs(seq_id DESC);

        CREATE TABLE IF NOT EXISTS canonical_job_sources (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            source_id TEXT NOT NULL,
            source_record_id TEXT NOT NULL,
            raw_url TEXT NOT NULL DEFAULT '',
            observed_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(source_id, source_record_id)
        );
        CREATE INDEX IF NOT EXISTS idx_cjs_job ON canonical_job_sources(job_id);

        CREATE TABLE IF NOT EXISTS job_aliases (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            alias_url TEXT NOT NULL,
            normalized_url TEXT NOT NULL UNIQUE,
            url_kind TEXT NOT NULL DEFAULT 'posting',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_job_aliases_job ON job_aliases(job_id);

        CREATE TABLE IF NOT EXISTS job_identities (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            identity_namespace TEXT NOT NULL,
            identity_value TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(identity_namespace, identity_value)
        );
        CREATE INDEX IF NOT EXISTS idx_job_identities_job ON job_identities(job_id);

        CREATE TABLE IF NOT EXISTS job_merge_history (
            id BIGSERIAL PRIMARY KEY,
            source_job_id TEXT NOT NULL,
            target_job_id TEXT NOT NULL,
            merge_reason TEXT NOT NULL,
            similarity_score DOUBLE PRECISION NOT NULL DEFAULT 1.0,
            status TEXT NOT NULL DEFAULT 'merged',
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            reverted_at TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS discovery_candidates (
            id BIGSERIAL PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_record_id TEXT NOT NULL,
            company_name TEXT NOT NULL DEFAULT '',
            company_domain TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            raw_url TEXT NOT NULL DEFAULT '',
            apply_url_hint TEXT NOT NULL DEFAULT '',
            ats_provider_hint TEXT NOT NULL DEFAULT '',
            ats_job_id_hint TEXT NOT NULL DEFAULT '',
            requisition_id_hint TEXT NOT NULL DEFAULT '',
            signal_kind TEXT NOT NULL DEFAULT 'job_posting',
            status TEXT NOT NULL DEFAULT 'pending',
            canonical_job_id TEXT DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            UNIQUE(source_id, source_record_id)
        );
        CREATE INDEX IF NOT EXISTS idx_dc_status ON discovery_candidates(status);

        CREATE TABLE IF NOT EXISTS verification_history (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL,
            target_url TEXT NOT NULL,
            previous_status TEXT NOT NULL DEFAULT '',
            new_status TEXT NOT NULL,
            http_status INTEGER DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            checked_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS application_forms (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            form_url TEXT NOT NULL,
            normalized_form_url TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'custom_website',
            form_kind TEXT NOT NULL DEFAULT 'external',
            verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
            employer_verified INTEGER NOT NULL DEFAULT 0,
            job_id_verified INTEGER NOT NULL DEFAULT 0,
            evidence_json TEXT NOT NULL DEFAULT '{}',
            verified_at TEXT NOT NULL DEFAULT '',
            UNIQUE(job_id, normalized_form_url)
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id BIGSERIAL PRIMARY KEY,
            stable_id TEXT UNIQUE NOT NULL,
            source_id BIGINT REFERENCES job_sources(id),
            source_name TEXT NOT NULL,
            title TEXT NOT NULL,
            company TEXT NOT NULL,
            description TEXT NOT NULL,
            employment_type TEXT DEFAULT 'full-time',
            location TEXT DEFAULT '',
            country TEXT DEFAULT '',
            is_remote INTEGER DEFAULT 0,
            salary_info TEXT DEFAULT '',
            publication_date TEXT DEFAULT '',
            application_url TEXT DEFAULT '',
            raw_data TEXT DEFAULT '{}',
            fingerprint TEXT NOT NULL,
            created_at TEXT NOT NULL,
            workplace_type TEXT DEFAULT 'on-site',
            status TEXT DEFAULT 'active',
            compensation_min DOUBLE PRECISION,
            compensation_max DOUBLE PRECISION,
            currency TEXT DEFAULT 'USD',
            discovered_at TEXT DEFAULT '',
            source_updated_at TEXT DEFAULT '',
            last_verified_at TEXT DEFAULT '',
            owner_user_id BIGINT REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_company_title ON jobs(company, title);
        CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(fingerprint);
        CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_user_id);
        CREATE INDEX IF NOT EXISTS idx_jobs_stable_id ON jobs(stable_id);
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_workplace ON jobs(workplace_type);

        CREATE TABLE IF NOT EXISTS job_requirements (
            id BIGSERIAL PRIMARY KEY,
            job_id BIGINT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            req_type TEXT NOT NULL,
            text TEXT NOT NULL,
            weight DOUBLE PRECISION DEFAULT 1.0,
            is_mandatory INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_job_requirements_job_id ON job_requirements(job_id);

        CREATE TABLE IF NOT EXISTS match_evaluations (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id BIGINT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            resume_version_id BIGINT REFERENCES resume_versions(id),
            eligibility_status TEXT NOT NULL,
            overall_score DOUBLE PRECISION NOT NULL,
            required_skills_score DOUBLE PRECISION NOT NULL,
            responsibilities_score DOUBLE PRECISION NOT NULL,
            target_role_score DOUBLE PRECISION NOT NULL,
            experience_edu_score DOUBLE PRECISION NOT NULL,
            preferred_skills_score DOUBLE PRECISION NOT NULL,
            matched_requirements TEXT DEFAULT '[]',
            missing_requirements TEXT DEFAULT '[]',
            evidence_references TEXT DEFAULT '[]',
            mandatory_failures TEXT DEFAULT '[]',
            explanation TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_match_eval_user_job ON match_evaluations(user_id, job_id);

        CREATE TABLE IF NOT EXISTS application_packs (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id BIGINT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            resume_version_id BIGINT REFERENCES resume_versions(id),
            match_evaluation_id BIGINT REFERENCES match_evaluations(id),
            tailored_resume_summary TEXT DEFAULT '',
            tailored_experiences TEXT DEFAULT '[]',
            cover_letter TEXT DEFAULT '',
            question_drafts TEXT DEFAULT '[]',
            missing_info_checklist TEXT DEFAULT '[]',
            user_approved INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            job_match_explanation TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_application_packs_user_job ON application_packs(user_id, job_id);

        CREATE TABLE IF NOT EXISTS application_events (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id BIGINT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            pack_id BIGINT REFERENCES application_packs(id),
            event_type TEXT NOT NULL,
            status TEXT NOT NULL,
            user_confirmed INTEGER DEFAULT 0,
            proof_notes TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_app_events_user ON application_events(user_id, job_id);

        CREATE TABLE IF NOT EXISTS search_runs (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            version BIGINT REFERENCES resume_versions(id) ON DELETE CASCADE,
            generation TEXT NOT NULL,
            state TEXT NOT NULL,
            discover INTEGER NOT NULL,
            scored INTEGER DEFAULT 0,
            warning TEXT DEFAULT '',
            updated BIGINT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS job_matches (
            user_id BIGINT REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL,
            generation TEXT NOT NULL,
            revision TEXT NOT NULL,
            score DOUBLE PRECISION NOT NULL,
            eligibility TEXT NOT NULL,
            provider TEXT NOT NULL,
            PRIMARY KEY(user_id, job_key)
        );
        CREATE INDEX IF NOT EXISTS idx_match_rank ON job_matches(user_id, generation, score DESC, job_key);

        CREATE TABLE IF NOT EXISTS dispatch_policy (
            user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            zone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            goal INTEGER NOT NULL DEFAULT 150,
            cap INTEGER NOT NULL DEFAULT 0,
            paused INTEGER NOT NULL DEFAULT 0,
            fixture INTEGER NOT NULL DEFAULT 0,
            window_hours INTEGER,
            application_mode TEXT NOT NULL DEFAULT 'manual',
            auto_scope TEXT NOT NULL DEFAULT '{}',
            authorized_at BIGINT,
            scope_revision TEXT NOT NULL DEFAULT '',
            onboarding_completed INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS application_queue (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL,
            generation TEXT NOT NULL,
            version BIGINT NOT NULL,
            target TEXT NOT NULL,
            state TEXT NOT NULL,
            detail TEXT DEFAULT '',
            answers TEXT NOT NULL,
            form TEXT DEFAULT '',
            before_png TEXT DEFAULT '',
            after_png TEXT DEFAULT '',
            receipt TEXT DEFAULT '',
            updated BIGINT NOT NULL,
            inspection_ms BIGINT,
            attempt_ms BIGINT,
            lease TEXT DEFAULT '',
            attempt TEXT DEFAULT '',
            provider TEXT DEFAULT '',
            approval TEXT DEFAULT '',
            expires BIGINT DEFAULT 0,
            signature TEXT DEFAULT '',
            sent_at BIGINT,
            reason TEXT DEFAULT '',
            review_at BIGINT,
            review_ms BIGINT,
            checked_eligibility INTEGER DEFAULT 0,
            UNIQUE(user_id, job_key),
            UNIQUE(user_id, target)
        );
        CREATE INDEX IF NOT EXISTS idx_dispatch_day ON application_queue(user_id, sent_at);
        CREATE INDEX IF NOT EXISTS idx_queue_progress ON application_queue(user_id, state, updated);
        CREATE INDEX IF NOT EXISTS idx_queue_state ON application_queue(state, id);
        CREATE INDEX IF NOT EXISTS idx_review_sampling ON application_queue(user_id, provider, updated, state);

        CREATE TABLE IF NOT EXISTS dispatch_keys (
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            identity TEXT NOT NULL,
            attempt TEXT NOT NULL,
            PRIMARY KEY(user_id, identity)
        );

        CREATE TABLE IF NOT EXISTS dispatch_attempts (
            attempt TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            sent_at BIGINT NOT NULL,
            confirmed_at BIGINT,
            proof_hash TEXT,
            UNIQUE(user_id, job_key)
        );

        CREATE TABLE IF NOT EXISTS attempt_events (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL,
            attempt TEXT NOT NULL,
            provider TEXT NOT NULL,
            stage TEXT NOT NULL,
            reason TEXT NOT NULL,
            ts BIGINT NOT NULL DEFAULT EXTRACT(EPOCH FROM NOW())::BIGINT,
            elapsed_ms BIGINT,
            adapter TEXT NOT NULL,
            evidence TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_attempt_history ON attempt_events(user_id, attempt, id);

        CREATE TABLE IF NOT EXISTS origin_cooldown (
            origin TEXT PRIMARY KEY,
            until_ts BIGINT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS review_memory (
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            scope TEXT NOT NULL,
            answer TEXT NOT NULL,
            updated BIGINT NOT NULL,
            label TEXT DEFAULT '',
            options TEXT DEFAULT '',
            PRIMARY KEY(user_id, scope)
        );

        CREATE TABLE IF NOT EXISTS review_memory_rules (
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            scope TEXT NOT NULL,
            reuse_mode TEXT NOT NULL DEFAULT 'remember_auto',
            employer_context TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL DEFAULT '',
            units TEXT NOT NULL DEFAULT '',
            intent TEXT NOT NULL DEFAULT '',
            updated BIGINT NOT NULL,
            PRIMARY KEY(user_id, scope)
        );

        CREATE TABLE IF NOT EXISTS learned_qa_rules (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL DEFAULT 1,
            question_pattern TEXT NOT NULL,
            normalized_question TEXT NOT NULL,
            field_type TEXT DEFAULT 'text',
            options_json TEXT DEFAULT '[]',
            user_answer TEXT NOT NULL,
            instruction_note TEXT DEFAULT '',
            source_job_id TEXT DEFAULT '',
            source_company TEXT DEFAULT '',
            hit_count INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(user_id, normalized_question)
        );
        CREATE INDEX IF NOT EXISTS idx_learned_qa_user ON learned_qa_rules(user_id, is_active);

        CREATE TABLE IF NOT EXISTS pending_form_questions (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL DEFAULT 1,
            job_id TEXT NOT NULL,
            job_title TEXT DEFAULT '',
            company TEXT DEFAULT '',
            question_text TEXT NOT NULL,
            normalized_question TEXT NOT NULL,
            field_type TEXT DEFAULT 'text',
            options_json TEXT DEFAULT '[]',
            reason TEXT DEFAULT '',
            proof_screenshot TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            resolved_answer TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            resolved_at TEXT DEFAULT '',
            UNIQUE(user_id, job_id, normalized_question)
        );
        CREATE INDEX IF NOT EXISTS idx_pending_q_user_job ON pending_form_questions(user_id, job_id, status);

        CREATE TABLE IF NOT EXISTS applications (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL,
            job_title TEXT NOT NULL,
            company TEXT NOT NULL,
            location TEXT,
            apply_type TEXT NOT NULL,
            match_score DOUBLE PRECISION DEFAULT 0.0,
            status TEXT NOT NULL,
            url TEXT,
            applied_at TEXT NOT NULL,
            notes TEXT,
            user_id BIGINT DEFAULT 1,
            proof_screenshot TEXT DEFAULT '',
            failure_reason TEXT DEFAULT '',
            UNIQUE(user_id, job_id)
        );
        CREATE INDEX IF NOT EXISTS idx_applications_job_id ON applications(job_id);
        CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status);
        CREATE INDEX IF NOT EXISTS idx_applications_user_id ON applications(user_id);

        CREATE TABLE IF NOT EXISTS sessions (
            id BIGSERIAL PRIMARY KEY,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            total_applied INTEGER DEFAULT 0,
            total_skipped INTEGER DEFAULT 0,
            total_failed INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT REFERENCES users(id),
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT,
            details TEXT DEFAULT '{}',
            ip_address TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            prev_hash TEXT DEFAULT '',
            entry_hash TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_user ON audit_logs(user_id);

        CREATE TABLE IF NOT EXISTS job_alerts (
            id TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL DEFAULT 1,
            name TEXT NOT NULL DEFAULT '',
            keywords TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            ats_provider TEXT NOT NULL DEFAULT '',
            visa_sponsorship TEXT NOT NULL DEFAULT '',
            international_eligible TEXT NOT NULL DEFAULT '',
            workplace_type TEXT NOT NULL DEFAULT '',
            max_age_hours INTEGER NOT NULL DEFAULT 168,
            active INTEGER NOT NULL DEFAULT 1,
            last_checked_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS alert_notifications (
            id BIGSERIAL PRIMARY KEY,
            alert_id TEXT NOT NULL REFERENCES job_alerts(id) ON DELETE CASCADE,
            canonical_job_id TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            title TEXT NOT NULL DEFAULT '',
            company_name TEXT NOT NULL DEFAULT '',
            apply_url TEXT NOT NULL DEFAULT '',
            posted_at TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'unread',
            created_at TEXT NOT NULL,
            UNIQUE(alert_id, canonical_job_id)
        );
        CREATE INDEX IF NOT EXISTS idx_alert_notif_status ON alert_notifications(status, created_at DESC);

        CREATE TABLE IF NOT EXISTS source_registry (
            source_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            license TEXT NOT NULL DEFAULT '',
            commercial_allowed INTEGER NOT NULL DEFAULT 1,
            requires_credentials INTEGER NOT NULL DEFAULT 0,
            paid INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 0,
            frequency TEXT NOT NULL DEFAULT 'daily',
            availability TEXT NOT NULL DEFAULT 'available',
            config_json TEXT NOT NULL DEFAULT '{}',
            last_run_at TEXT NOT NULL DEFAULT '',
            last_status TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS source_usage (
            id BIGSERIAL PRIMARY KEY,
            source_id TEXT NOT NULL,
            period_ym TEXT NOT NULL,
            records_retrieved INTEGER NOT NULL DEFAULT 0,
            requests_made INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            quota_limit INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            UNIQUE(source_id, period_ym)
        );

        CREATE TABLE IF NOT EXISTS api_credentials_meta (
            provider_id TEXT PRIMARY KEY,
            env_var TEXT NOT NULL,
            signup_url TEXT NOT NULL DEFAULT '',
            docs_url TEXT NOT NULL DEFAULT '',
            free_tier_note TEXT NOT NULL DEFAULT '',
            configured INTEGER NOT NULL DEFAULT 0,
            key_hint TEXT NOT NULL DEFAULT '',
            last_test_at TEXT NOT NULL DEFAULT '',
            last_test_status TEXT NOT NULL DEFAULT '',
            last_test_message TEXT NOT NULL DEFAULT '',
            last_success_at TEXT NOT NULL DEFAULT '',
            unique_verified_jobs INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ingestion_checkpoints (
            source_id TEXT PRIMARY KEY,
            cursor_or_offset TEXT NOT NULL DEFAULT '',
            etag TEXT NOT NULL DEFAULT '',
            total_processed INTEGER NOT NULL DEFAULT 0,
            imported_count INTEGER NOT NULL DEFAULT 0,
            rejected_count INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0,
            verified_count INTEGER NOT NULL DEFAULT 0,
            unresolved_count INTEGER NOT NULL DEFAULT 0,
            stats_json TEXT NOT NULL DEFAULT '{}',
            last_status TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sync_runs (
            id BIGSERIAL PRIMARY KEY,
            sync_run_id TEXT UNIQUE NOT NULL,
            source_id BIGINT REFERENCES job_sources(id),
            source_name TEXT NOT NULL,
            source_type TEXT NOT NULL,
            board_slug TEXT NOT NULL,
            status TEXT NOT NULL,
            is_complete INTEGER DEFAULT 0,
            total_retrieved INTEGER DEFAULT 0,
            new_jobs INTEGER DEFAULT 0,
            updated_jobs INTEGER DEFAULT 0,
            duplicates_removed INTEGER DEFAULT 0,
            expired_jobs INTEGER DEFAULT 0,
            error_message TEXT DEFAULT '',
            started_at TEXT NOT NULL,
            completed_at TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_sync_runs_slug ON sync_runs(source_type, board_slug);
        CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON sync_runs(started_at);
        CREATE INDEX IF NOT EXISTS idx_sync_runs_status ON sync_runs(status);

        CREATE TABLE IF NOT EXISTS resume_match_cache (
            user_id BIGINT NOT NULL DEFAULT 1,
            job_key TEXT NOT NULL,
            resume_hash TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            aligned INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, job_key, resume_hash, content_hash)
        );

        CREATE TABLE IF NOT EXISTS groq_usage_logs (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT,
            task TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL DEFAULT 0,
            cached INTEGER NOT NULL DEFAULT 0,
            success INTEGER NOT NULL DEFAULT 1,
            estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            created_at BIGINT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS browser_usage_logs (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT,
            provider TEXT NOT NULL,
            action TEXT NOT NULL,
            session_id TEXT NOT NULL DEFAULT '',
            duration_ms INTEGER NOT NULL DEFAULT 0,
            success INTEGER NOT NULL DEFAULT 1,
            error_detail TEXT NOT NULL DEFAULT '',
            created_at BIGINT NOT NULL,
            estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0
        );

        CREATE TABLE IF NOT EXISTS worker_heartbeats (
            worker_id TEXT PRIMARY KEY,
            lane TEXT NOT NULL DEFAULT 'all',
            provider TEXT NOT NULL DEFAULT 'chromium',
            status TEXT NOT NULL DEFAULT 'running',
            active_claims INTEGER NOT NULL DEFAULT 0,
            last_seen_at BIGINT NOT NULL,
            detail TEXT NOT NULL DEFAULT ''
        );
        """
    )
    raw.commit()


def validate_postgres_schema(conn: PostgresCompatConnection) -> dict[str, Any]:
    """Validate that all 55 production tables and critical canonical columns exist in PostgreSQL."""
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
    ).fetchall()
    present_tables = {r["table_name"] for r in rows}
    missing_tables = [t for t in REQUIRED_PRODUCTION_TABLES if t not in present_tables]

    col_rows = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='canonical_jobs'"
    ).fetchall()
    cj_cols = {r["column_name"] for r in col_rows}
    required_cj_cols = (
        "job_id", "seq_id", "company_id", "board_id", "ats_provider", "ats_tenant", "ats_job_id",
        "employment_type", "workplace_type", "job_status", "application_status", "posted_at",
        "first_seen_at", "last_seen_at", "last_verified_at", "closed_at", "international_eligible",
        "visa_sponsorship", "work_authorization", "publication_precision", "publication_source",
    )
    missing_cj_cols = [c for c in required_cj_cols if c not in cj_cols]
    return {
        "ok": not missing_tables and not missing_cj_cols,
        "table_count": len(present_tables),
        "missing_tables": missing_tables,
        "missing_canonical_columns": missing_cj_cols,
    }
