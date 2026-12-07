"""
Live Postgres integration tests for the AutoBot staging durable draft queue.

These run ONLY against a real Postgres server — the disposable container from
``docker compose --profile staging up -d``. They prove the Postgres-specific
concurrency paths that the offline SQLite-simulated suite cannot exercise
(see tests/test_staging_workflow.py, which notes SQLite cannot prove the
``FOR UPDATE SKIP LOCKED`` path):

  1. The connection is genuinely Postgres (``version()``), not SQLite.
  2. ``FOR UPDATE SKIP LOCKED``: two workers cannot both claim the same draft.
  3. Lease recovery: a second worker reclaims an expired lease and completes
     the draft exactly once — no duplicate queue row, no duplicate result.

If Postgres is unreachable (no Docker / container down / driver missing), every
test in this module skips cleanly so the offline suite stays green.

Safety:
  - These tests TRUNCATE the staging draft tables (draft_requests, draft_queue,
    draft_results) before each test. Run ONLY against the disposable local
    staging container — never a database with data you care about.
  - They refuse to run against a non-loopback host unless
    ``AUTOBOT_PG_LIVE_ALLOW_REMOTE=1`` is set, so they can never be pointed at
    a remote/production database by accident.

Usage:
    docker compose --profile staging up -d
    .venv/bin/python -m pytest tests/test_staging_live_postgres.py -v
"""

from __future__ import annotations

import threading
import uuid
from urllib.parse import urlparse

import pytest


# ── Helpers ──────────────────────────────────────────────────────────────────

def _pg_driver_available() -> bool:
    try:
        import psycopg  # noqa: F401
        return True
    except ImportError:
        return False


def _unique_job_id(prefix: str) -> str:
    return f"live-pg-{prefix}-{uuid.uuid4().hex[:12]}"


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def pg_factory():
    """
    Provide a fresh-connection factory for real Postgres, or skip the module.

    Skips when the psycopg driver is missing, the staging server is unreachable,
    or the target host is not loopback (unless explicitly allowed), so the
    offline suite stays green and the tests can never hit a remote database.
    """
    if not _pg_driver_available():
        pytest.skip(
            "psycopg driver not installed; live Postgres test needs "
            "`pip install 'psycopg[binary]'`"
        )

    from src.storage.staging import get_pg_connection, get_pg_dsn, init_staging_schema

    # Safety: refuse non-loopback targets unless explicitly overridden.
    import os
    host = (urlparse(get_pg_dsn()).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1") and \
            os.environ.get("AUTOBOT_PG_LIVE_ALLOW_REMOTE") != "1":
        pytest.skip(
            f"Refusing to run live Postgres tests against non-loopback host "
            f"'{host}'. Set AUTOBOT_PG_LIVE_ALLOW_REMOTE=1 to override."
        )

    try:
        probe = get_pg_connection()
    except Exception as exc:
        pytest.skip(
            f"Staging Postgres unreachable ({exc}). Start it with: "
            f"`docker compose --profile staging up -d`"
        )

    # Prove we are talking to Postgres, not SQLite, before anything else runs.
    version = probe.execute("SELECT version()").fetchone()["version"]
    assert "PostgreSQL" in version, f"expected PostgreSQL, got: {version}"
    probe.close()

    # Apply versioned migrations (idempotent) so the draft tables exist.
    conn = get_pg_connection()
    try:
        init_staging_schema(conn)
    finally:
        conn.close()

    yield get_pg_connection


@pytest.fixture(autouse=True)
def _clean_draft_tables(pg_factory):
    """Start each test from an empty, deterministic queue (disposable container)."""
    conn = pg_factory()
    try:
        conn.execute("DELETE FROM draft_results")
        conn.execute("DELETE FROM draft_queue")
        conn.execute("DELETE FROM draft_requests")
        conn.commit()
    finally:
        conn.close()
    yield


# ── 1. The connection is really Postgres ─────────────────────────────────────

def test_connection_is_postgres_not_sqlite(pg_factory):
    """The live test genuinely talks to Postgres, not SQLite."""
    from src.storage.staging import is_pg_connection, placeholder

    conn = pg_factory()
    try:
        assert is_pg_connection(conn) is True, "connection must not be sqlite3"
        assert placeholder(conn) == "%s", "Postgres uses %s placeholders"
        version = conn.execute("SELECT version()").fetchone()["version"]
        assert "PostgreSQL" in version
        # Postgres-only catalog: SQLite has no pg_type.
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM pg_type WHERE typname = 'bool'"
        ).fetchone()["n"]
        assert n >= 1
    finally:
        conn.close()


# ── 2. Two workers cannot both claim the same draft ──────────────────────────

def test_two_workers_cannot_claim_same_draft_skip_locked(pg_factory):
    """
    Deterministic proof of FOR UPDATE SKIP LOCKED.

    Worker A locks the only queued draft row and does NOT commit (holding the
    row lock). Worker B's lease attempt must skip the locked row and claim
    nothing — it can never take the draft out from under A.
    """
    from src.storage.draft_queue import enqueue_draft, lease_next_draft

    job_id = _unique_job_id("lock")
    conn = pg_factory()
    try:
        enqueue_draft(
            conn, user_id=1, job_stable_id=job_id,
            request_payload={"title": "Lock Test", "company": "RaceCorp"},
        )
    finally:
        conn.close()

    # Worker A locks the queued row and leaves the transaction open.
    conn_a = pg_factory()
    try:
        locked = conn_a.execute(
            "SELECT id FROM draft_queue "
            "WHERE status = 'queued' AND job_stable_id = %s FOR UPDATE",
            (job_id,),
        ).fetchone()
        assert locked is not None, "test row should be queued and lockable"

        # Worker B tries to lease while A holds the lock. SKIP LOCKED must skip it.
        conn_b = pg_factory()
        try:
            claimed = lease_next_draft(conn_b, "worker-b", lease_seconds=5)
            assert claimed is None, (
                "worker B claimed the draft worker A has locked — "
                "FOR UPDATE SKIP LOCKED failed"
            )
        finally:
            conn_b.close()
    finally:
        conn_a.rollback()  # release the lock
        conn_a.close()


def test_two_workers_race_exactly_one_claims(pg_factory):
    """
    Realistic race: two workers hit lease_next_draft simultaneously for the
    single queued draft. Exactly one may claim it; the other gets nothing.
    """
    from src.storage.draft_queue import enqueue_draft, lease_next_draft

    job_id = _unique_job_id("race")
    conn = pg_factory()
    try:
        enqueue_draft(
            conn, user_id=1, job_stable_id=job_id,
            request_payload={"title": "Race Test", "company": "RaceCorp"},
        )
    finally:
        conn.close()

    barrier = threading.Barrier(2)
    results = {}

    def racer(name):
        c = pg_factory()
        try:
            barrier.wait(timeout=10)
            results[name] = lease_next_draft(c, name, lease_seconds=5)
        finally:
            c.close()

    threads = [threading.Thread(target=racer, args=(f"worker-{i}",)) for i in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    claimed = {name: item for name, item in results.items() if item is not None}
    assert len(claimed) == 1, f"expected exactly one claimer, got {list(claimed)}"
    (_, item), = claimed.items()
    assert item["job_stable_id"] == job_id


# ── 3. Lease recovery without a duplicate ────────────────────────────────────

def test_second_worker_recovers_expired_lease_without_duplicate(pg_factory):
    """
    Worker A leases the draft then crashes (lease left held). After the lease
    expires, worker B reclaims it and completes the draft exactly once: one
    queue row, one result, two attempts (A's claim + B's reclaim).
    """
    from src.storage.draft_queue import (
        enqueue_draft,
        lease_next_draft,
        run_draft_worker,
        get_draft_result,
    )
    from src.application.staging_drafts import synthetic_draft_handler

    job_id = _unique_job_id("recover")
    conn = pg_factory()
    try:
        enqueue_draft(
            conn, user_id=1, job_stable_id=job_id,
            request_payload={"title": "Recovery", "company": "RetryCorp"},
        )
    finally:
        conn.close()

    # Worker A leases the draft, then "crashes" (never completes).
    conn_a = pg_factory()
    try:
        item = lease_next_draft(conn_a, "worker-a", lease_seconds=1)
        assert item is not None
        assert item["job_stable_id"] == job_id
        queue_id = int(item["id"])
        # Force the lease to expire deterministically (simulates the crash).
        conn_a.execute(
            "UPDATE draft_queue SET lease_expires_at = '2000-01-01T00:00:00' "
            "WHERE id = %s",
            (queue_id,),
        )
        conn_a.commit()
    finally:
        conn_a.close()

    # Worker B reclaims the expired lease and completes the draft.
    stats = run_draft_worker(
        pg_factory, "worker-b", synthetic_draft_handler, max_cycles=3
    )
    assert stats["processed"] == 1

    conn = pg_factory()
    try:
        row = conn.execute(
            "SELECT status, attempts FROM draft_queue WHERE job_stable_id = %s",
            (job_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] == "completed"
        assert row["attempts"] == 2, "one claim by A + one reclaim by B"

        # No duplicate: exactly one result row for this draft.
        result_count = conn.execute(
            "SELECT COUNT(*) AS n FROM draft_results WHERE job_stable_id = %s",
            (job_id,),
        ).fetchone()["n"]
        assert result_count == 1

        # Read-back returns the synthetic draft.
        result = get_draft_result(conn, user_id=1, queue_id=queue_id)
        assert result is not None
        assert result["status"] == "completed"
        assert result["content"]["generated_by"] == "staging-synthetic-worker"
    finally:
        conn.close()