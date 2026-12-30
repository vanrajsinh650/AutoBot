"""
Reproducible SQLite-to-PostgreSQL migration and verification utility for AutoBot.

Usage:
    python -m src.storage.sqlite_to_pg --sqlite logs/autobot.db --pg "$DATABASE_URL"
    python -m src.storage.sqlite_to_pg --sqlite logs/autobot.db --pg "$DATABASE_URL" --verify-only
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from typing import Any

from dotenv import load_dotenv

from src.storage.pg_compat import (
    TABLES_WITH_SERIAL_ID,
    UPSERT_CONFLICTS,
    open_postgres_connection,
    run_postgres_migrations,
    validate_postgres_schema,
)

# Strict dependency order preserving every foreign key cleanly
MIGRATION_ORDER: tuple[str, ...] = (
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
    "job_sources",
    "crawl_tasks",
    "scheduler_leases",
    "canonical_jobs",
    "canonical_job_sources",
    "job_aliases",
    "job_identities",
    "job_merge_history",
    "application_forms",
    "discovery_candidates",
    "verification_history",
    "jobs",
    "job_requirements",
    "match_evaluations",
    "application_packs",
    "application_events",
    "search_runs",
    "job_matches",
    "dispatch_policy",
    "application_queue",
    "dispatch_attempts",
    "dispatch_keys",
    "attempt_events",
    "origin_cooldown",
    "review_memory",
    "review_memory_rules",
    "learned_qa_rules",
    "pending_form_questions",
    "applications",
    "job_alerts",
    "alert_notifications",
    "source_registry",
    "source_usage",
    "api_credentials_meta",
    "ingestion_checkpoints",
    "sync_runs",
    "board_observations",
    "resume_match_cache",
    "groq_usage_logs",
    "browser_usage_logs",
    "worker_heartbeats",
    "sessions",
    "audit_logs",
)


LEGACY_PARENT_FILTER: dict[str, str] = {
    "job_requirements": "WHERE job_id IN (SELECT id FROM jobs)",
    "match_evaluations": "WHERE job_id IN (SELECT id FROM jobs) AND (resume_version_id IS NULL OR resume_version_id IN (SELECT id FROM resume_versions))",
    "application_packs": "WHERE job_id IN (SELECT id FROM jobs) AND (resume_version_id IS NULL OR resume_version_id IN (SELECT id FROM resume_versions))",
    "application_events": "WHERE job_id IN (SELECT id FROM jobs)",
}


def _sqlite_columns(sq: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in sq.execute(f"PRAGMA table_info({table})").fetchall()]


def _pg_columns(pg_raw: Any, table: str) -> list[str]:
    rows = pg_raw.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s",
        (table,),
    ).fetchall()
    return [r["column_name"] if isinstance(r, dict) else r[0] for r in rows]


def _sync_sequences(pg_raw: Any) -> None:
    for table in sorted(TABLES_WITH_SERIAL_ID):
        pg_raw.execute(
            f"""
            SELECT setval(
                pg_get_serial_sequence('{table}', 'id'),
                GREATEST(COALESCE((SELECT MAX(id) FROM {table}), 1), 1),
                COALESCE((SELECT MAX(id) FROM {table}), 0) > 0
            )
            """
        )


def migrate_sqlite_to_postgres(
    sqlite_path: str,
    pg_dsn: str,
    *,
    batch_size: int = 1000,
    upsert: bool = False,
) -> dict[str, Any]:
    """Copy all production tables from SQLite to PostgreSQL idempotently, preserving IDs & locks."""
    sq = sqlite3.connect(sqlite_path)
    sq.row_factory = sqlite3.Row
    pg = open_postgres_connection(pg_dsn, pooled=False)
    copied: dict[str, int] = {}
    try:
        run_postgres_migrations(pg)
        schema_report = validate_postgres_schema(pg)
        if not schema_report["ok"]:
            raise RuntimeError(f"PostgreSQL schema validation failed: {schema_report}")

        raw = pg._conn
        raw.execute("SET statement_timeout = 0")
        raw.commit()
        present_sq = {
            r[0] for r in sq.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        for table in MIGRATION_ORDER:
            if table not in present_sq:
                continue
            sq_cols = _sqlite_columns(sq, table)
            pg_cols = set(_pg_columns(raw, table))
            cols = [c for c in sq_cols if c in pg_cols]
            if not cols:
                continue

            col_sql = ", ".join(cols)
            ph_sql = ", ".join(["%s"] * len(cols))
            conflict_cols = UPSERT_CONFLICTS.get(table)
            if upsert and conflict_cols and all(c in cols for c in conflict_cols):
                update_cols = [c for c in cols if c not in conflict_cols]
                conflict_sql = ", ".join(conflict_cols)
                if update_cols:
                    set_sql = ", ".join(f"{c}=EXCLUDED.{c}" for c in update_cols)
                    stmt = f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) ON CONFLICT ({conflict_sql}) DO UPDATE SET {set_sql}"
                else:
                    stmt = f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) ON CONFLICT ({conflict_sql}) DO NOTHING"
            else:
                stmt = f"INSERT INTO {table} ({col_sql}) VALUES ({ph_sql}) ON CONFLICT DO NOTHING"

            col_exprs = [
                (
                    "CASE WHEN user_id IS NOT NULL AND user_id NOT IN (SELECT id FROM users) THEN NULL ELSE user_id END AS user_id"
                    if table == "audit_logs" and c == "user_id"
                    else c
                )
                for c in cols
            ]
            where_clause = LEGACY_PARENT_FILTER.get(table, "")
            cur = sq.execute(f"SELECT {', '.join(col_exprs)} FROM {table} {where_clause}")
            total_table = 0
            pg_has_rows = raw.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
            with raw.cursor() as pg_cur:
                if not pg_has_rows and not upsert:
                    with pg_cur.copy(f"COPY {table} ({col_sql}) FROM STDIN") as copy:
                        while True:
                            batch = cur.fetchmany(batch_size)
                            if not batch:
                                break
                            for row in batch:
                                copy.write_row(tuple(row[c] for c in cols))
                            total_table += len(batch)
                else:
                    while True:
                        batch = cur.fetchmany(batch_size)
                        if not batch:
                            break
                        pg_cur.executemany(stmt, [tuple(row[c] for c in cols) for row in batch])
                        total_table += len(batch)
            raw.commit()
            copied[table] = total_table

        _sync_sequences(raw)
        raw.commit()
        verification = verify_sqlite_vs_postgres(sqlite_path, pg_dsn)
        return {"copied": copied, "schema": schema_report, "verification": verification}
    finally:
        sq.close()
        pg.close()


def verify_sqlite_vs_postgres(sqlite_path: str, pg_dsn: str) -> dict[str, Any]:
    """Compare row counts and key invariants across SQLite and PostgreSQL."""
    sq = sqlite3.connect(sqlite_path)
    pg = open_postgres_connection(pg_dsn, pooled=False)
    try:
        present_sq = {
            r[0] for r in sq.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        mismatches: dict[str, dict[str, int]] = {}
        counts: dict[str, dict[str, int]] = {}
        for table in MIGRATION_ORDER:
            if table not in present_sq:
                continue
            where_clause = LEGACY_PARENT_FILTER.get(table, "")
            sc = int(sq.execute(f"SELECT COUNT(*) FROM {table} {where_clause}").fetchone()[0])
            pc = int(pg.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            counts[table] = {"sqlite": sc, "postgres": pc}
            if pc != sc:
                mismatches[table] = {"sqlite": sc, "postgres": pc}

        uncertain_sq = int(
            sq.execute("SELECT COUNT(*) FROM application_queue WHERE state='uncertain'").fetchone()[0]
        ) if "application_queue" in present_sq else 0
        uncertain_pg = int(
            pg.execute("SELECT COUNT(*) FROM application_queue WHERE state='uncertain'").fetchone()[0]
        )
        apps_sq = int(
            sq.execute("SELECT COUNT(*) FROM applications WHERE status='submitted'").fetchone()[0]
        ) if "applications" in present_sq else 0
        apps_pg = int(
            pg.execute("SELECT COUNT(*) FROM applications WHERE status='submitted'").fetchone()[0]
        )
        # Equal totals can conceal a missing lock or a receipt on the wrong job.
        identity_checks = {}
        for label, table, columns, predicate in (
            ("uncertain", "application_queue", "user_id, job_key, target, attempt", "state='uncertain'"),
            ("submitted", "applications", "user_id, job_id, url, apply_type, notes", "status='submitted'"),
        ):
            query = f"SELECT {columns} FROM {table} WHERE {predicate}"
            source = set(sq.execute(query)) if table in present_sq else set()
            destination = {tuple(row) for row in pg.execute(query)}
            identity_checks[label] = source == destination
        return {
            "ok": not mismatches and all(identity_checks.values()) and uncertain_pg == uncertain_sq and apps_pg == apps_sq,
            "identity_parity": identity_checks,
            "mismatches": mismatches,
            "uncertain_locks": {"sqlite": uncertain_sq, "postgres": uncertain_pg},
            "submitted_applications": {"sqlite": apps_sq, "postgres": apps_pg},
            "tables_checked": len(counts),
        }
    finally:
        sq.close()
        pg.close()


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Migrate AutoBot SQLite database cleanly to PostgreSQL.")
    parser.add_argument("--sqlite", default=os.getenv("AUTOBOT_DB_PATH", "logs/autobot.db"))
    parser.add_argument("--pg", default=os.getenv("DATABASE_URL") or os.getenv("AUTOBOT_PG_DSN") or "")
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--upsert", action="store_true", help="Update conflicting rows instead of skipping.")
    parser.add_argument("--verify-only", action="store_true", help="Only verify counts and schema.")
    args = parser.parse_args()
    if not args.pg:
        raise SystemExit("Pass --pg or set DATABASE_URL / AUTOBOT_PG_DSN.")
    if args.verify_only:
        res = verify_sqlite_vs_postgres(args.sqlite, args.pg)
    else:
        res = migrate_sqlite_to_postgres(args.sqlite, args.pg, batch_size=args.batch_size, upsert=args.upsert)
    import json

    print(json.dumps(res, indent=2))
    if not (res["verification"]["ok"] if "verification" in res else res["ok"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
