"""Production PostgreSQL integration, concurrency, security, and SQLite->PG migration tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.application import dispatch, reviewed
from src.matching.pipeline import claim_search, process_search, ranked_portals, store_resume
from src.storage import auth
from src.storage.db import get_db_connection, init_db, save_job_preferences
from src.storage.object_store import LocalObjectStore
from src.storage.pg_compat import (
    REQUIRED_PRODUCTION_TABLES,
    close_postgres_pools,
    open_postgres_connection,
    run_postgres_migrations,
    translate_sqlite_sql,
    validate_postgres_schema,
)
from src.storage.sqlite_to_pg import migrate_sqlite_to_postgres, verify_sqlite_vs_postgres
from src.utils.security import delete_user_account_and_data
from src.web.server import create_app


def test_offline_pg_dialect_and_security_hardening(tmp_path, monkeypatch):
    # SQLite-only idioms translate accurately to PostgreSQL
    sql_matches, _ = translate_sqlite_sql(
        "INSERT OR REPLACE INTO job_matches VALUES(?,?,?,?,?,?,?)"
    )
    assert "ON CONFLICT(user_id, job_key) DO UPDATE SET" in sql_matches

    sql_sched, _ = translate_sqlite_sql(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?"
    )
    assert "information_schema.tables" in sql_sched

    sql_valid, _ = translate_sqlite_sql("SELECT count(*) FROM application_queue WHERE json_valid(form)")
    assert "autobot_json_valid" in sql_valid

    # Fail-closed extension signing secret when strict auth / production active without PYTEST bypass
    from src.api.platform.extension import _signing_secret

    monkeypatch.delenv("AUTOBOT_EXTENSION_SECRET", raising=False)
    monkeypatch.delenv("AUTOBOT_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("AUTOBOT_ENV", "production")
    with pytest.raises(RuntimeError):
        _signing_secret()


@pytest.mark.asyncio
async def test_readiness_hides_global_ops_details_from_anonymous_callers(monkeypatch):
    init_db()
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_SERVICE_TOKEN", "fixture-edge")
    monkeypatch.setenv("AUTOBOT_OPS_TOKEN", "ops-secret-token-xyz")
    app = create_app()
    async with TestClient(TestServer(app)) as client:
        r_pub = await client.get("/api/v1/system/ready", headers={"X-AutoBot-Service-Token": "fixture-edge"})
        assert r_pub.status == 200
        d_pub = await r_pub.json()
        assert "queue" not in d_pub["checks"]
        assert "workers" not in d_pub["checks"]["worker"]

        r_ops = await client.get(
            "/api/v1/system/ready",
            headers={"X-AutoBot-Ops-Token": "ops-secret-token-xyz"},
        )
        assert r_ops.status == 200
        d_ops = await r_ops.json()
        assert "queue" in d_ops["checks"]
        assert "workers" in d_ops["checks"]["worker"]


def _get_live_pg_dsn() -> str:
    dsn = (os.getenv("DATABASE_URL") or os.getenv("AUTOBOT_PG_DSN") or "").strip()
    if not dsn:
        pytest.skip("Set DATABASE_URL or AUTOBOT_PG_DSN to run live PostgreSQL production tests.")
    host = (urlparse(dsn).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1") and os.getenv("AUTOBOT_PG_LIVE_ALLOW_REMOTE") != "1":
        pytest.skip("Refusing non-loopback PostgreSQL test target.")
    return dsn


@pytest.fixture
def live_pg(tmp_path, monkeypatch):
    dsn = _get_live_pg_dsn()
    close_postgres_pools()
    monkeypatch.setenv("AUTOBOT_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("DATABASE_URL", dsn)
    monkeypatch.setenv("AUTOBOT_OBJECT_STORE_BACKEND", "local")
    monkeypatch.setenv("AUTOBOT_OBJECT_DIR", str(tmp_path / "pg_objects"))
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_LIVE_SEND", "1")
    monkeypatch.setenv("AUTOBOT_EXTENSION_SECRET", "live-pg-test-secret-key")
    monkeypatch.setattr("src.storage.db._db_initialized", set())

    conn = open_postgres_connection(dsn, pooled=False)
    try:
        raw = conn._conn
        raw.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        raw.commit()
        run_postgres_migrations(conn)
    finally:
        conn.close()
    yield dsn
    close_postgres_pools()


def test_live_pg_schema_and_sqlite_migration(live_pg, tmp_path, monkeypatch):
    # 1. Verify all 55 tables exist in live PostgreSQL
    with open_postgres_connection(live_pg) as pg:
        schema = validate_postgres_schema(pg)
        assert schema["ok"] is True, schema
        assert schema["table_count"] >= len(REQUIRED_PRODUCTION_TABLES)

    # 2. Populate an isolated SQLite DB cleanly and migrate it to live PostgreSQL
    sq_path = str(tmp_path / "source.db")
    monkeypatch.setenv("AUTOBOT_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("AUTOBOT_DB_PATH", sq_path)
    monkeypatch.setattr("src.storage.db._db_initialized", set())
    init_db(sq_path)
    ok, uid, _ = auth.create_user("mig@example.org", "StrongPass!123", db_path=sq_path)
    assert ok and uid
    with get_db_connection(sq_path) as sq:
        sq.execute(
            "INSERT INTO companies(id, canonical_name, normalized_name, created_at, updated_at) VALUES('c1','Acme','acme','now','now')"
        )
        sq.execute(
            """INSERT INTO canonical_jobs(job_id, company_id, ats_provider, ats_tenant, ats_job_id, title,
               apply_url, application_status, job_status, posted_at, publication_precision, discovered_at, updated_at)
               VALUES('j1','c1','lever','acme','abc','Software Engineer','https://jobs.lever.co/acme/abc/apply',
                      'FORM_VERIFIED','OPEN','2026-12-30T10:00:00Z','instant','2026-12-30T10:00:00Z','2026-12-30T10:00:00Z')"""
        )
        sq.execute(
            """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, answers, updated, reason)
               VALUES(?, 'c:j1', 'g1', 1, 'https://jobs.lever.co/acme/abc/apply', 'uncertain', '{}', 1000, 'uncertain')""",
            (uid,),
        )
        sq.commit()

    monkeypatch.setenv("AUTOBOT_STORAGE_BACKEND", "postgres")
    report = migrate_sqlite_to_postgres(sq_path, live_pg)
    assert report["verification"]["ok"] is True
    assert report["verification"]["uncertain_locks"] == {"sqlite": 1, "postgres": 1}
    assert verify_sqlite_vs_postgres(sq_path, live_pg)["ok"] is True
    with open_postgres_connection(live_pg) as pg:
        pg.execute("UPDATE application_queue SET job_key='c:other' WHERE state='uncertain'")
    assert not verify_sqlite_vs_postgres(sq_path, live_pg)["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("daily_cap", [1, 150])
async def test_live_pg_end_to_end_matching_fairness_concurrency_and_erasure(live_pg, tmp_path, monkeypatch, daily_cap):
    # Ensure JobDiscoveryEngine does not touch external network during test
    async def noop_discover(_engine):
        return []

    monkeypatch.setattr("src.matching.pipeline.JobDiscoveryEngine.discover_jobs", noop_discover)

    init_db()
    ok1, u1, _ = auth.create_user("cand1@example.org", "PassWord!111")
    ok2, u2, _ = auth.create_user("cand2@example.org", "PassWord!222")
    assert ok1 and ok2 and u1 != u2

    # Verify session roundtrip on PostgreSQL
    tok1 = auth.create_session(u1, "cand1@example.org")
    assert auth.validate_session(tok1)["user_id"] == u1

    cv1 = tmp_path / "cand1.txt"
    cv1.write_text("Priya Patel\npriya@example.org | +91 9812345678 | Bengaluru, India\nSKILLS\nPython, SQL, FastAPI\n")
    cv2 = tmp_path / "cand2.txt"
    cv2.write_text("Rohan Shah\nrohan@example.org | +91 9898765432 | Pune, India\nSKILLS\nPython, Docker, Linux\n")

    res1 = store_resume(u1, cv1, "cand1.txt", discover=False)
    res2 = store_resume(u2, cv2, "cand2.txt", discover=False)
    save_job_preferences(u1, {"min_fit_threshold": 0})
    save_job_preferences(u2, {"min_fit_threshold": 0})

    with get_db_connection() as conn:
        for idx in range(3):
            jid = f"pg_job_{idx}"
            posting_id = f"{idx:08x}-1111-2222-3333-444444444444"
            url = f"https://jobs.lever.co/pgco{idx}/{posting_id}/apply"
            conn.execute(
                """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,ats_job_id,description,apply_url,
                   application_status,job_status,posted_at,publication_precision,discovered_at,updated_at)
                   VALUES(?, 'Software Engineer', 'lever', ?, ?, 'Python FastAPI SQL', ?, 'FORM_VERIFIED', 'OPEN',
                          '2026-12-30T11:00:00Z', 'instant', '2026-12-30T11:00:00Z', '2026-12-30T11:00:00Z')""",
                (jid, f"pgco{idx}", posting_id, url),
            )

    # Run real PostgreSQL pipeline scoring (`seq_id` keyset paging + GREATEST + ranked_portals)
    await process_search(claim_search())
    await process_search(claim_search())

    with get_db_connection() as conn:
        p1 = ranked_portals(conn, u1, 0.0, None, None, None, 20, 0)
        p2 = ranked_portals(conn, u2, 0.0, None, None, None, 20, 0)
        assert p1["grand_total"] == 3 and p2["grand_total"] == 3

    # Put candidate 1 into waiting_email_code and prove candidate 2 can STILL claim sender lane!
    mode1 = reviewed.set_application_mode(u1, mode="automatic", daily_limit=2, authorize=True, onboarding_completed=1, scope={"resume_version": res1["version"]})
    mode2 = reviewed.set_application_mode(u2, mode="automatic", daily_limit=2, authorize=True, onboarding_completed=1, scope={"resume_version": res2["version"]})
    assert len(reviewed.auto_enqueue_eligible(u1, max_batch=2)) >= 1
    assert len(reviewed.auto_enqueue_eligible(u2, max_batch=2)) == 2

    with get_db_connection() as conn:
        conn.execute("UPDATE dispatch_policy SET cap=? WHERE user_id=?", (daily_cap, u2))
        for i in range(daily_cap - 1):
            conn.execute(
                """INSERT INTO application_queue(user_id,job_key,generation,version,target,state,
                   answers,updated,sent_at) VALUES(?,?,'fixture',1,?,'uncertain','{}',unixepoch(),unixepoch())""",
                (u2, f"c:previous-{i}", f"https://fixture.invalid/{i}"),
            )
        u1_q = conn.execute("SELECT job_key FROM application_queue WHERE user_id=? ORDER BY id LIMIT 1", (u1,)).fetchone()["job_key"]
        conn.execute("UPDATE application_queue SET state='waiting_email_code' WHERE user_id=? AND job_key=?", (u1, u1_q))
        u2_rows = conn.execute("SELECT * FROM application_queue WHERE user_id=? AND state='queued' ORDER BY id ASC LIMIT 2", (u2,)).fetchall()
        j2 = reviewed.validate_current(conn, dict(u2_rows[0]))
        form2 = json.dumps({"fields": [{"name": "email", "type": "email", "label": "Email", "required": True, "value": "rohan@example.org"}], "review": "r2", "resume": j2["version_name"], "automatic": mode2["scope_revision"]})
        conn.execute(
            "UPDATE application_queue SET state='approved', form=?, answers=?, approval=?, expires=unixepoch()+3600, signature=? WHERE id=?",
            (form2, json.dumps(["rohan@example.org"]), "app_u2", dispatch.signature(j2, form2, json.dumps(["rohan@example.org"])), u2_rows[0]["id"]),
        )

    # Hold successful claims uncommitted so a second connection sees the old row states.
    with get_db_connection() as first, get_db_connection() as second:
        b = u2_rows[1]
        a = first.execute("SELECT * FROM application_queue WHERE id=?", (u2_rows[0]["id"],)).fetchone()
        assert reviewed._claim_row(first, a, "inspector")
        assert reviewed._claim_row(second, b, "inspector") is None
        first.rollback()
        second.rollback()

    claimed_sender = reviewed.claim(lane="sender")
    assert claimed_sender is not None and claimed_sender["user_id"] == u2

    # Atomic concurrent reserve test: two tasks race for User 2's daily_limit=1 slot -> exactly 1 wins!
    with get_db_connection() as conn:
        j2_b = reviewed.validate_current(conn, dict(u2_rows[1]))
        form2_b = json.dumps({"fields": [{"name": "email", "type": "email", "label": "Email", "required": True, "value": "rohan@example.org"}], "review": "r2b", "resume": j2_b["version_name"], "automatic": mode2["scope_revision"]})
        conn.execute(
            "UPDATE application_queue SET state='sending', lease='l2b', updated=unixepoch(), form=?, answers=?, approval=?, expires=unixepoch()+3600, signature=? WHERE id=?",
            (form2_b, json.dumps(["rohan@example.org"]), "app_u2_b", dispatch.signature(j2_b, form2_b, json.dumps(["rohan@example.org"])), u2_rows[1]["id"]),
        )
        t_a = dict(claimed_sender)
        t_b = dict(conn.execute("SELECT * FROM application_queue WHERE id=?", (u2_rows[1]["id"],)).fetchone())
        reviewed.change(t_a, "sending")

    def _try_reserve(task_dict):
        try:
            dispatch.reserve(dict(task_dict))
            return "ok"
        except ValueError as exc:
            return str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(_try_reserve, [t_a, t_b]))
    assert outcomes.count("ok") == 1
    assert any("limit" in o.lower() for o in outcomes if o != "ok")

    # Verify full account deletion purges PostgreSQL records & object store files for u1 cleanly
    store = LocalObjectStore()
    with get_db_connection() as conn:
        obj_key = conn.execute("SELECT object_key FROM resume_versions WHERE user_id=?", (u1,)).fetchone()[0]
    assert store.exists(obj_key) is True
    assert delete_user_account_and_data(u1) is True
    assert store.exists(obj_key) is False
    assert auth.validate_session(tok1) is None
    with get_db_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users WHERE id=?", (u1,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM candidate_profiles WHERE user_id=?", (u1,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM application_queue WHERE user_id=?", (u1,)).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_pg_assisted_receipt_round_trip(live_pg, tmp_path, monkeypatch):
    from tests.test_reviewed_pipeline import seed, URL

    init_db()
    ok, uid, _ = auth.create_user("fixture@example.org", "StrongPass!123")
    assert ok and uid == 1
    await seed(tmp_path, monkeypatch)
    reviewed.set_application_mode(uid, daily_limit=1)
    headers = {"Authorization": "Bearer " + auth.create_session(uid, "fixture@example.org")}
    async with TestClient(TestServer(create_app())) as client:
        prepared = await client.post("/api/v1/extension/prepare", headers=headers, json={
            "url": URL, "fields": [{"type": "email", "name": "contact", "label": "Email", "required": True}],
        })
        assert prepared.status == 200, await prepared.text()
        plan = await prepared.json()
        with get_db_connection() as db:
            assert dispatch.pending_assisted(db, uid) == 1
        payload = {
            "attempt_token": plan["attempt_token"], "outcome": "confirmed",
            "receipt": "Application submitted! · fixture receipt",
            "current_url": URL.removesuffix("/apply") + "/thanks",
            "validation_passed": True, "destination_verified": True,
        }
        synced = await client.post("/api/v1/extension/sync", headers=headers, json=payload)
        assert synced.status == 200, await synced.text()
        replay = await client.post("/api/v1/extension/sync", headers=headers, json=payload)
        assert (await replay.json())["duplicate_ignored"]
        with get_db_connection() as db:
            assert dispatch.pending_assisted(db, uid) == 0
            assert dispatch.totals(db, uid, dispatch.policy(db, uid)) == (1, 1)
