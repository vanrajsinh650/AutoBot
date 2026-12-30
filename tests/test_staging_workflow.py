"""
End-to-end tests for the AutoBot v2 staging vertical slice.

These tests run fully offline. The Postgres staging backend is simulated by
pointing the staging connection factory at the isolated SQLite test database
(monkeypatched ``get_pg_connection``), so the REAL HTTP routes, the REAL auth
middleware (server-derived user context), the REAL durable draft queue
(idempotency, leases, bounded retries) and the REAL synthetic draft handler all
execute unchanged — without Docker, Postgres, browsers, employers, or LLM
providers.

The live-Postgres integration check (``docker compose --profile staging``) is
documented in docs/STAGING.md and remains unverified in environments without
Docker/Postgres available.
"""

import socket
import threading

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from src.application.staging_drafts import synthetic_draft_handler
from src.storage.auth import create_session, create_user
from src.storage.db import get_db_connection
from src.storage.staging import init_staging_schema
from src.storage.draft_queue import (
    enqueue_draft,
    get_draft_result,
    lease_next_draft,
    list_user_queue,
    run_draft_worker,
)
from src.web.server import create_app


# ── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def staging_backend(monkeypatch, isolated_test_database):
    """
    Simulate the Postgres staging backend offline.

    - AUTOBOT_STORAGE_BACKEND=postgres so the staging routes register.
    - AUTOBOT_STRICT_AUTH=1 so user context is server-derived (no local-admin
      fallback), which is what makes the two-candidate isolation test meaningful.
    - get_pg_connection returns a fresh SQLite connection to the isolated test
      DB, so the real staging startup hook, conn factory, and queue code run
      unchanged against a real (offline) database.
    """
    monkeypatch.setenv("AUTOBOT_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("AUTOBOT_PG_DSN", raising=False)
    monkeypatch.delenv("AUTOBOT_PG_HOST", raising=False)
    monkeypatch.delenv("AUTOBOT_PG_PRIMARY", raising=False)

    db_path = isolated_test_database  # str path provided by the autouse fixture

    # Apply the versioned staging migrations up front so tests that use the
    # queue directly (without starting the app) still have the tables. The app
    # startup hook re-runs them idempotently (version-tracked), so this is safe.
    conn = get_db_connection(db_path)
    try:
        init_staging_schema(conn)
        conn.commit()
    finally:
        conn.close()

    def fake_get_pg_connection():
        return get_db_connection(db_path)

    monkeypatch.setattr("src.storage.staging.get_pg_connection", fake_get_pg_connection)
    return db_path


@pytest.fixture
def conn_factory(staging_backend):
    """Fresh-connection factory for the durable draft worker (same DB as the app)."""
    return lambda: get_db_connection(staging_backend)


@pytest_asyncio.fixture
async def staging_client(staging_backend):
    """Live aiohttp test server with the staging backend active."""
    app = create_app()
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    yield client
    await client.close()


@pytest.fixture
def candidate_a(isolated_test_database):
    """Synthetic candidate A with a real server-side session."""
    ok, user_id, msg = create_user("candidate.a@staging.local", "staging-pass-1")
    assert ok, msg
    token = create_session(user_id, "candidate.a@staging.local")
    return {
        "user_id": user_id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


@pytest.fixture
def candidate_b(isolated_test_database):
    """Synthetic candidate B with a real server-side session."""
    ok, user_id, msg = create_user("candidate.b@staging.local", "staging-pass-2")
    assert ok, msg
    token = create_session(user_id, "candidate.b@staging.local")
    return {
        "user_id": user_id,
        "token": token,
        "headers": {"Authorization": f"Bearer {token}"},
    }


# ── Route registration & auth ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_staging_routes_absent_when_sqlite_default(isolated_test_database):
    """Without AUTOBOT_STORAGE_BACKEND=postgres the staging routes are not registered."""
    app = create_app()
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        headers = {"Authorization": "Bearer " + create_session(1, "default@autobot.local")}
        resp = await client.get("/api/staging/drafts", headers=headers)
        assert resp.status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_staging_enqueue_requires_auth(staging_client):
    """Strict auth: no session token => 401. User context is never taken from the body."""
    resp = await staging_client.post(
        "/api/staging/drafts",
        json={"job_stable_id": "job-1", "user_id": 999},
    )
    assert resp.status == 401


# ── End-to-end vertical slice ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_enqueue_read_back_end_to_end(staging_client, candidate_a, conn_factory):
    """enqueue -> durable worker -> read back: the full staging vertical slice."""
    resp = await staging_client.post(
        "/api/staging/drafts",
        json={
            "job_stable_id": "job-e2e-1",
            "draft_type": "cover_letter",
            "profile_version": "1",
            "payload": {
                "title": "Data Engineer",
                "company": "Synthetic Corp",
                "location": "Remote",
            },
        },
        headers=candidate_a["headers"],
    )
    assert resp.status == 201
    body = await resp.json()
    assert body["status"] == "queued"
    queue_id = body["queue_id"]

    # Run the durable worker (offline synthetic handler, never contacts employers).
    stats = run_draft_worker(
        conn_factory, "worker-e2e", synthetic_draft_handler, max_cycles=5
    )
    assert stats["processed"] == 1

    # Read back with the candidate's own session.
    resp = await staging_client.get(
        f"/api/staging/drafts/{queue_id}", headers=candidate_a["headers"]
    )
    assert resp.status == 200
    draft = await resp.json()
    assert draft["status"] == "completed"
    content = draft["content"]
    assert content["generated_by"] == "staging-synthetic-worker"
    assert content["review_required"] is True
    assert content["unknown_facts_blank"] is True
    assert "Synthetic staging draft" in content["body"]
    assert "Data Engineer" in content["body"]

    # The owner's list shows the completed item.
    resp = await staging_client.get("/api/staging/drafts", headers=candidate_a["headers"])
    assert resp.status == 200
    items = (await resp.json())["items"]
    assert any(
        i["queue_id"] == queue_id and i["status"] == "completed" for i in items
    )


@pytest.mark.asyncio
async def test_enqueue_is_idempotent(staging_client, candidate_a, conn_factory):
    """Same (user, job, profile version, draft type) => same row, never a duplicate."""
    payload = {
        "job_stable_id": "job-idem-1",
        "draft_type": "cover_letter",
        "profile_version": "1",
    }
    resp1 = await staging_client.post(
        "/api/staging/drafts", json=payload, headers=candidate_a["headers"]
    )
    assert resp1.status == 201
    first = await resp1.json()

    resp2 = await staging_client.post(
        "/api/staging/drafts", json=payload, headers=candidate_a["headers"]
    )
    assert resp2.status == 200
    second = await resp2.json()
    assert second["status"] == "duplicate"
    assert second["queue_id"] == first["queue_id"]
    assert second["idempotency_key"] == first["idempotency_key"]

    # Exactly one queue row exists for this user.
    conn = conn_factory()
    try:
        items = list_user_queue(conn, candidate_a["user_id"])
    finally:
        conn.close()
    assert len(items) == 1
    assert items[0]["queue_id"] == first["queue_id"]


@pytest.mark.asyncio
async def test_cross_user_isolation(staging_client, candidate_a, candidate_b, conn_factory):
    """Server-derived auth context: one candidate can never see or mutate another's queue."""
    resp = await staging_client.post(
        "/api/staging/drafts",
        json={"job_stable_id": "job-iso-1"},
        headers=candidate_a["headers"],
    )
    assert resp.status == 201
    a_queue_id = (await resp.json())["queue_id"]

    # B enqueues the SAME job: different user => different idempotency key => own row.
    resp = await staging_client.post(
        "/api/staging/drafts",
        json={"job_stable_id": "job-iso-1"},
        headers=candidate_b["headers"],
    )
    assert resp.status == 201
    b_queue_id = (await resp.json())["queue_id"]
    assert b_queue_id != a_queue_id

    # B's list never contains A's item.
    resp = await staging_client.get("/api/staging/drafts", headers=candidate_b["headers"])
    b_items = (await resp.json())["items"]
    assert all(i["queue_id"] != a_queue_id for i in b_items)
    assert any(i["queue_id"] == b_queue_id for i in b_items)

    # B reading A's draft by id => 404 (no oracle: not-found and not-yours are identical).
    resp = await staging_client.get(
        f"/api/staging/drafts/{a_queue_id}", headers=candidate_b["headers"]
    )
    assert resp.status == 404

    # A can still read their own.
    resp = await staging_client.get(
        f"/api/staging/drafts/{a_queue_id}", headers=candidate_a["headers"]
    )
    assert resp.status == 200


# ── Worker durability ───────────────────────────────────────────────────────


def test_worker_stop_and_recovery(conn_factory, staging_backend):
    """A crashed worker's leased item is reclaimed after its lease expires (restart-safe)."""
    conn = conn_factory()
    try:
        enqueue_draft(
            conn, user_id=1, job_stable_id="job-recover-1", request_payload={"title": "Recovery"}
        )
    finally:
        conn.close()

    # Worker A leases the item then "crashes" (never completes, lease left running).
    conn = conn_factory()
    try:
        item = lease_next_draft(conn, "worker-crashed", lease_seconds=1)
        assert item is not None
        assert item["status"] == "processing"
        assert item["lease_owner"] == "worker-crashed"
    finally:
        conn.close()

    # Simulate lease expiry deterministically (push lease_expires_at into the past).
    conn = conn_factory()
    try:
        conn.execute(
            "UPDATE draft_queue SET lease_expires_at = '2000-01-01T00:00:00' "
            "WHERE lease_owner = 'worker-crashed'"
        )
        conn.commit()
    finally:
        conn.close()

    # A fresh worker reclaims the expired item and completes it exactly once.
    stats = run_draft_worker(
        conn_factory, "worker-recovered", synthetic_draft_handler, max_cycles=3
    )
    assert stats["processed"] == 1

    conn = conn_factory()
    try:
        result = get_draft_result(conn, user_id=1, queue_id=item["id"])
        assert result is not None
        assert result["status"] == "completed"
        assert result["content"]["generated_by"] == "staging-synthetic-worker"
    finally:
        conn.close()


def test_two_workers_compete_one_draft_kill_one_lease_recovery(conn_factory, staging_backend):
    """
    Two workers compete for one draft. Worker A claims it, then is killed
    mid-processing (lease left held). Worker B contends while A's lease is
    active (gets nothing), then reclaims the expired lease and completes the
    draft exactly once — no duplicate drafts.

    SQLite cannot prove Postgres' FOR UPDATE SKIP LOCKED path; this test proves
    the lease/recovery contract both dialects rely on.
    """
    # One draft request in the queue.
    conn = conn_factory()
    try:
        enqueue_draft(
            conn,
            user_id=1,
            job_stable_id="job-contention-1",
            request_payload={"title": "Contended Role", "company": "RaceCorp"},
        )
    finally:
        conn.close()

    claimed = threading.Event()
    kill = threading.Event()
    crashed = threading.Event()

    class _SimulatedCrash(BaseException):
        """Escapes run_draft_worker's `except Exception` — simulates a process crash."""

    def crash_handler(item, conn):
        # The item is claimed; block until the test kills this worker.
        claimed.set()
        kill.wait(timeout=10)
        raise _SimulatedCrash("worker killed mid-processing")

    def worker_a_target():
        try:
            run_draft_worker(conn_factory, "worker-a", crash_handler, max_cycles=1)
        except _SimulatedCrash:
            crashed.set()

    # Worker A runs in a background thread and claims the only draft.
    thread_a = threading.Thread(target=worker_a_target, daemon=True)
    thread_a.start()
    assert claimed.wait(timeout=10), "worker A never claimed the draft"

    # Contention: while A holds an active lease, worker B cannot steal it.
    conn = conn_factory()
    try:
        stolen = lease_next_draft(conn, "worker-b", lease_seconds=1)
        assert stolen is None, "worker B must not steal worker A's active lease"
    finally:
        conn.close()

    # Kill worker A: its thread exits without completing or failing the item,
    # leaving status='processing' with the lease still held (a real crash).
    kill.set()
    assert crashed.wait(timeout=10), "worker A thread did not exit"
    thread_a.join(timeout=5)
    assert not thread_a.is_alive()

    # The crashed worker's lease is still held in the database.
    conn = conn_factory()
    try:
        row = conn.execute(
            "SELECT status, lease_owner FROM draft_queue WHERE job_stable_id = 'job-contention-1'"
        ).fetchone()
        assert row["status"] == "processing"
        assert row["lease_owner"] == "worker-a"
    finally:
        conn.close()

    # Simulate lease expiry deterministically (push lease_expires_at into the past).
    conn = conn_factory()
    try:
        conn.execute(
            "UPDATE draft_queue SET lease_expires_at = '2000-01-01T00:00:00' "
            "WHERE lease_owner = 'worker-a'"
        )
        conn.commit()
    finally:
        conn.close()

    # Worker B reclaims the expired lease and completes the draft exactly once.
    stats = run_draft_worker(
        conn_factory, "worker-b", synthetic_draft_handler, max_cycles=3
    )
    assert stats["processed"] == 1

    # No duplicate drafts: exactly one queue row, exactly one result.
    conn = conn_factory()
    try:
        items = list_user_queue(conn, 1)
        assert len(items) == 1, "contention/recovery must not duplicate the draft"
        item = items[0]
        assert item["status"] == "completed"
        assert item["attempts"] == 2  # one claim by A, one reclaim by B
        result = get_draft_result(conn, user_id=1, queue_id=item["queue_id"])
        assert result is not None
        assert result["status"] == "completed"
        assert result["content"]["generated_by"] == "staging-synthetic-worker"
        result_count = conn.execute("SELECT COUNT(*) FROM draft_results").fetchone()[0]
        assert result_count == 1
    finally:
        conn.close()


def test_failed_job_bounded_retries(conn_factory, staging_backend):
    """A persistently failing job retries up to max_attempts, then lands in a clear 'failed' state."""
    conn = conn_factory()
    try:
        enqueue_draft(conn, user_id=1, job_stable_id="job-fail-1")
    finally:
        conn.close()

    def always_fails(item, conn):
        raise RuntimeError("synthetic staging failure")

    stats = run_draft_worker(conn_factory, "worker-fail", always_fails, max_cycles=3)
    assert stats["failed"] == 3
    assert stats["processed"] == 0

    conn = conn_factory()
    try:
        items = list_user_queue(conn, 1)
        assert len(items) == 1  # retries reuse the same row — no duplicates
        item = items[0]
        assert item["status"] == "failed"
        assert item["attempts"] == 3
        assert item["max_attempts"] == 3
        assert "synthetic staging failure" in item["last_error"]

        # Failed state is readable and carries no draft content.
        result = get_draft_result(conn, user_id=1, queue_id=item["queue_id"])
        assert result is not None
        assert result["status"] == "failed"
        assert result["content"] is None
    finally:
        conn.close()


def test_staging_worker_never_contacts_employers(conn_factory, monkeypatch):
    """The staging worker path performs no network I/O (no employers, browsers, or LLMs)."""

    def _blocked(*args, **kwargs):
        raise AssertionError("staging worker attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)

    conn = conn_factory()
    try:
        result = enqueue_draft(
            conn,
            user_id=1,
            job_stable_id="job-offline-1",
            request_payload={"title": "Offline Role", "company": "NoCorp"},
        )
    finally:
        conn.close()

    stats = run_draft_worker(
        conn_factory, "worker-offline", synthetic_draft_handler, max_cycles=3
    )
    assert stats["processed"] == 1

    conn = conn_factory()
    try:
        draft = get_draft_result(conn, user_id=1, queue_id=result["queue_id"])
        assert draft["content"]["generated_by"] == "staging-synthetic-worker"
        assert draft["content"]["review_required"] is True
    finally:
        conn.close()


# ── Legacy safety & default flow ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_auto_apply_routes_blocked(staging_client, candidate_a):
    """Even with a valid session, legacy auto-apply endpoints stay disabled (409 REVIEW_ONLY)."""
    legacy_routes = [
        "/api/portals/apply",
        "/api/portals/apply-direct",
        "/api/application/direct-apply",
        "/api/run",
        "/api/application/submit-external",
    ]
    for route in legacy_routes:
        resp = await staging_client.post(route, json={}, headers=candidate_a["headers"])
        assert resp.status == 409, f"{route} returned {resp.status}"
        body = await resp.json()
        assert body["code"] == "REVIEW_ONLY"


@pytest.mark.asyncio
async def test_sqlite_flow_unchanged(isolated_test_database):
    """Default (SQLite) mode: the app serves normally and staging routes stay unregistered."""
    app = create_app()
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        resp = await client.get("/api/status")
        assert resp.status == 200
        headers = {"Authorization": "Bearer " + create_session(1, "default@autobot.local")}
        resp = await client.get("/api/staging/drafts", headers=headers)
        assert resp.status == 404
    finally:
        await client.close()