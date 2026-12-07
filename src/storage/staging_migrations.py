"""
Versioned staging schema migrations for AutoBot v2.

Follows the same pattern as src/storage/migrations.py: a schema_migrations
tracking table plus idempotent, numbered migration steps. These migrations
create the staging-only tables used by the durable draft queue vertical slice:

  v1  staging_candidate_facts   — candidate verified facts (never guesses)
  v2  staging_job_matches       — synthetic job matches per candidate
  v3  draft_requests            — durable draft request payloads
  v4  draft_queue               — durable queue with idempotency + leases
  v5  draft_results             — completed draft content (read-back)

All DDL is dialect-aware: SQLite uses INTEGER PRIMARY KEY AUTOINCREMENT and
INSERT OR IGNORE; Postgres uses BIGSERIAL and ON CONFLICT DO NOTHING.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, List, Tuple

from src.storage.staging import is_pg_connection, placeholder
from src.utils.logger import logger


def _auto_pk(conn: Any) -> str:
    return "BIGSERIAL PRIMARY KEY" if is_pg_connection(conn) else "INTEGER PRIMARY KEY AUTOINCREMENT"


def _now() -> str:
    return datetime.now().isoformat()


# ── Migration steps ────────────────────────────────────────────────────────

def _m1_candidate_facts(conn: Any) -> None:
    pk = _auto_pk(conn)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS staging_candidate_facts (
            id           {pk},
            user_id      INTEGER NOT NULL,
            fact_key     TEXT NOT NULL,
            fact_value   TEXT NOT NULL DEFAULT '',
            verified     INTEGER NOT NULL DEFAULT 0,
            source       TEXT NOT NULL DEFAULT '',
            created_at   TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            UNIQUE(user_id, fact_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staging_facts_user ON staging_candidate_facts(user_id)")


def _m2_job_matches(conn: Any) -> None:
    pk = _auto_pk(conn)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS staging_job_matches (
            id              {pk},
            user_id         INTEGER NOT NULL,
            job_stable_id   TEXT NOT NULL,
            title           TEXT NOT NULL DEFAULT '',
            company         TEXT NOT NULL DEFAULT '',
            description     TEXT NOT NULL DEFAULT '',
            match_score     REAL NOT NULL DEFAULT 0.0,
            profile_version TEXT NOT NULL DEFAULT '1',
            created_at      TEXT NOT NULL,
            UNIQUE(user_id, job_stable_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staging_matches_user ON staging_job_matches(user_id)")


def _m3_draft_requests(conn: Any) -> None:
    pk = _auto_pk(conn)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS draft_requests (
            id               {pk},
            idempotency_key  TEXT NOT NULL UNIQUE,
            user_id          INTEGER NOT NULL,
            job_stable_id    TEXT NOT NULL,
            draft_type       TEXT NOT NULL DEFAULT 'cover_letter',
            profile_version  TEXT NOT NULL DEFAULT '1',
            request_payload  TEXT NOT NULL DEFAULT '{{}}',
            created_at       TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_draft_requests_user ON draft_requests(user_id)")


def _m4_draft_queue(conn: Any) -> None:
    pk = _auto_pk(conn)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS draft_queue (
            id               {pk},
            request_id       INTEGER NOT NULL,
            idempotency_key  TEXT NOT NULL UNIQUE,
            user_id          INTEGER NOT NULL,
            job_stable_id    TEXT NOT NULL,
            draft_type       TEXT NOT NULL DEFAULT 'cover_letter',
            profile_version  TEXT NOT NULL DEFAULT '1',
            status           TEXT NOT NULL DEFAULT 'queued',
            lease_owner      TEXT NOT NULL DEFAULT '',
            lease_expires_at TEXT,
            attempts         INTEGER NOT NULL DEFAULT 0,
            max_attempts     INTEGER NOT NULL DEFAULT 3,
            last_error       TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL,
            completed_at     TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_draft_queue_status ON draft_queue(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_draft_queue_user ON draft_queue(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_draft_queue_lease ON draft_queue(lease_expires_at)")


def _m5_draft_results(conn: Any) -> None:
    pk = _auto_pk(conn)
    conn.execute(f"""
        CREATE TABLE IF NOT EXISTS draft_results (
            id             {pk},
            queue_id       INTEGER NOT NULL UNIQUE,
            user_id        INTEGER NOT NULL,
            job_stable_id  TEXT NOT NULL,
            draft_type     TEXT NOT NULL DEFAULT 'cover_letter',
            content        TEXT NOT NULL DEFAULT '{{}}',
            created_at     TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_draft_results_user ON draft_results(user_id)")


MIGRATIONS: List[Tuple[int, str, Callable[[Any], None]]] = [
    (1, "staging_candidate_facts", _m1_candidate_facts),
    (2, "staging_job_matches", _m2_job_matches),
    (3, "draft_requests", _m3_draft_requests),
    (4, "draft_queue", _m4_draft_queue),
    (5, "draft_results", _m5_draft_results),
]


def run_staging_migrations(conn: Any) -> None:
    """Run all staging migrations idempotently against the given connection."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS staging_schema_migrations (
            version     INTEGER PRIMARY KEY,
            applied_at  TEXT NOT NULL,
            description TEXT NOT NULL
        )
    """)
    conn.commit()

    ph = placeholder(conn)
    applied = {
        row["version"] if isinstance(row, dict) else row[0]
        for row in conn.execute("SELECT version FROM staging_schema_migrations").fetchall()
    }

    for version, description, fn in MIGRATIONS:
        if version in applied:
            continue
        fn(conn)
        conn.execute(
            f"INSERT INTO staging_schema_migrations (version, applied_at, description) VALUES ({ph}, {ph}, {ph})",
            (version, _now(), description),
        )
        conn.commit()
        logger.info(f"Applied staging migration v{version}: {description}")