"""
Full PostgreSQL production database adapter & dialect translation for AutoBot.

Provides:
- PostgresCompatConnection / CompatCursor / CompatRow wrapping psycopg v3 so
  application engine queries written with SQLite conventions run cleanly on
  PostgreSQL while preserving native PostgreSQL concurrency (`FOR UPDATE SKIP LOCKED`).
- run_postgres_migrations(conn): idempotent DDL creating all real production
  application engine tables in PostgreSQL (not just staging draft tables).
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Sequence

# Primary/unique conflict targets used when rewriting SQLite `INSERT OR REPLACE`
UPSERT_CONFLICTS: dict[str, tuple[str, ...]] = {
    "users": ("email",),
    "candidate_profiles": ("user_id",),
    "profile_facts": ("user_id", "fact_key"),
    "job_preferences": ("user_id",),
    "dispatch_policy": ("user_id",),
    "dispatch_keys": ("user_id", "identity"),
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
    "jobs",
    "applications",
    "application_events",
    "application_queue",
    "attempt_events",
    "companies",
    "ats_boards",
    "learned_qa_rules",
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
        r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)\s*;?\s*$",
        sql,
        re.IGNORECASE | re.DOTALL,
    )
    if not m:
        return re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "INSERT INTO", sql, flags=re.IGNORECASE)
    table = m.group(1).lower()
    cols = [c.strip() for c in m.group(2).split(",")]
    vals = m.group(3).strip()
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

    if re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", out, re.IGNORECASE):
        out = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", out, flags=re.IGNORECASE)
        if "ON CONFLICT" not in out.upper():
            out = out.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    elif re.search(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", out, re.IGNORECASE):
        out = _rewrite_insert_or_replace(out)

    out = re.sub(r"\bunixepoch\s*\(\s*\)", "EXTRACT(EPOCH FROM NOW())::BIGINT", out, flags=re.IGNORECASE)
    out = re.sub(
        r"\bjulianday\s*\(\s*'now'\s*\)",
        "(EXTRACT(EPOCH FROM NOW()) / 86400.0 + 2440587.5)",
        out,
        flags=re.IGNORECASE,
    )
    out = re.sub(
        r"\bjulianday\s*\(\s*([^)]+?)\s*\)",
        r"(EXTRACT(EPOCH FROM NULLIF(TRIM(CAST(\1 AS TEXT)),'')::timestamptz) / 86400.0 + 2440587.5)",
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


class PostgresCompatConnection:
    """Context-managed psycopg connection translating SQLite dialect idioms cleanly."""

    is_postgres = True

    def __init__(self, raw_conn: Any):
        self._conn = raw_conn

    def __enter__(self) -> "PostgresCompatConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()

    def close(self) -> None:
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
            # psycopg opens a transaction automatically when autocommit=False; avoid warning on duplicate BEGIN
            return _CompatCursor()

        cur = self._conn.execute(translated, tuple(params) if params else None)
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


def open_postgres_connection(dsn: str | None = None) -> PostgresCompatConnection:
    import psycopg  # type: ignore

    target_dsn = (dsn or os.getenv("DATABASE_URL") or os.getenv("AUTOBOT_PG_DSN") or "").strip()
    if not target_dsn:
        from src.storage.staging import get_pg_dsn

        target_dsn = get_pg_dsn()
    raw = psycopg.connect(target_dsn, autocommit=False, row_factory=psycopg.rows.dict_row)
    return PostgresCompatConnection(raw)


def run_postgres_migrations(conn: PostgresCompatConnection) -> None:
    """Create and migrate all core AutoBot production tables in PostgreSQL."""
    raw = conn._conn
    raw.execute(
        """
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
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candidate_profiles (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            full_name TEXT DEFAULT '',
            first_name TEXT NOT NULL DEFAULT '',
            middle_name TEXT NOT NULL DEFAULT '',
            last_name TEXT NOT NULL DEFAULT '',
            email TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            country_calling_code TEXT NOT NULL DEFAULT '',
            location TEXT DEFAULT '',
            country TEXT DEFAULT '',
            headline TEXT DEFAULT '',
            summary TEXT DEFAULT '',
            technical_skills TEXT DEFAULT '[]',
            primary_skills TEXT DEFAULT '[]',
            secondary_skills TEXT DEFAULT '[]',
            experience TEXT DEFAULT '[]',
            projects TEXT DEFAULT '[]',
            education TEXT DEFAULT '[]',
            certifications TEXT DEFAULT '[]',
            achievements TEXT DEFAULT '[]',
            contact_info TEXT DEFAULT '{}',
            linkedin_url TEXT DEFAULT '',
            portfolio_url TEXT DEFAULT '',
            github_url TEXT DEFAULT '',
            personal_website TEXT NOT NULL DEFAULT '',
            explicit_years_experience TEXT NOT NULL DEFAULT '',
            spoken_languages TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS resume_versions (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            version_name TEXT NOT NULL,
            file_path TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            parsed_data TEXT NOT NULL DEFAULT '{}',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            object_key TEXT NOT NULL DEFAULT ''
        );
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
        CREATE TABLE IF NOT EXISTS resume_evidence (
            id BIGSERIAL PRIMARY KEY,
            resume_version_id BIGINT NOT NULL REFERENCES resume_versions(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            section TEXT NOT NULL,
            content TEXT NOT NULL,
            metadata TEXT DEFAULT '{}',
            created_at TEXT NOT NULL
        );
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
            screening_answers TEXT DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS companies (
            id BIGSERIAL PRIMARY KEY,
            canonical_name TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT '',
            industry TEXT NOT NULL DEFAULT '',
            hq_country TEXT NOT NULL DEFAULT '',
            company_size TEXT NOT NULL DEFAULT '',
            career_page_url TEXT NOT NULL DEFAULT '',
            ats_provider TEXT NOT NULL DEFAULT '',
            last_synced_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS ats_boards (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT REFERENCES companies(id),
            provider TEXT NOT NULL,
            tenant_key TEXT NOT NULL,
            board_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            last_verified_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS canonical_jobs (
            job_id TEXT PRIMARY KEY,
            company_id BIGINT REFERENCES companies(id),
            board_id BIGINT REFERENCES ats_boards(id),
            requisition_id TEXT DEFAULT '',
            title TEXT NOT NULL,
            ats_provider TEXT NOT NULL DEFAULT '',
            ats_tenant TEXT NOT NULL DEFAULT '',
            ats_job_id TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL DEFAULT '',
            workplace_type TEXT NOT NULL DEFAULT '',
            apply_url TEXT NOT NULL DEFAULT '',
            application_status TEXT NOT NULL DEFAULT '',
            job_status TEXT NOT NULL DEFAULT 'OPEN',
            posted_at TEXT NOT NULL DEFAULT '',
            expires_at TEXT NOT NULL DEFAULT '',
            discovered_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            publication_source TEXT NOT NULL DEFAULT '',
            publication_precision TEXT NOT NULL DEFAULT '',
            legacy_job_id BIGINT
        );
        CREATE TABLE IF NOT EXISTS job_aliases (
            job_id TEXT NOT NULL,
            alias_url TEXT NOT NULL
        );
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
            inspection_ms BIGINT,
            attempt_ms BIGINT,
            UNIQUE(user_id, job_key),
            UNIQUE(user_id, target)
        );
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
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            question_pattern TEXT NOT NULL,
            source_company TEXT DEFAULT '',
            field_type TEXT DEFAULT 'text',
            options_json TEXT DEFAULT '[]',
            user_answer TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );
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
        CREATE TABLE IF NOT EXISTS jobs (
            id BIGSERIAL PRIMARY KEY,
            stable_id TEXT UNIQUE NOT NULL,
            source_id BIGINT,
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
            owner_user_id BIGINT REFERENCES users(id) ON DELETE CASCADE,
            workplace_type TEXT DEFAULT 'on-site',
            status TEXT DEFAULT 'active',
            compensation_min DOUBLE PRECISION,
            compensation_max DOUBLE PRECISION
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
