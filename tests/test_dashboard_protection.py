"""Use only the isolated pytest database, local test server and synthetic jobs."""

import hashlib

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.application.reviewed import BATCH_SIZE, claim, queue_action, queue_snapshot
from src.storage.auth import (
    authenticate_user,
    create_session,
    create_user,
    validate_session,
)
from src.storage.db import get_db_connection, save_scraped_job
from src.web.protection import Budgets
from src.web.server import create_app


def test_token_refill_and_memory_bound(monkeypatch):
    now = 10
    monkeypatch.setattr("src.web.protection.time.monotonic", lambda: now)
    budget = Budgets(max_keys=2)
    assert budget.take("one", 4, 60, 4) == 0
    assert budget.take("one", 4, 60) == 15
    now += 14.5
    assert budget.take("one", 4, 60) == 1
    now += 0.5
    assert budget.take("one", 4, 60) == 0
    assert budget.take("two", 1, 10) == 0
    assert budget.take("three", 1, 10) == 0
    assert len(budget.entries) == 2


@pytest.mark.asyncio
async def test_sign_in_defaults_and_headers(monkeypatch):
    monkeypatch.delenv("AUTOBOT_STRICT_AUTH", raising=False)
    monkeypatch.delenv("AUTOBOT_REMOTE_REGISTRATION", raising=False)
    async with TestClient(TestServer(create_app())) as client:
        assert (await client.get("/api/jobs")).status == 401
        assert (await client.get("/api/auth/me?token=test")).status == 401
        res = await client.get("/api/status")
        assert await res.json() == {"status": "idle", "authenticated": False}
        remote = {"Host": "example.org"}
        assert (
            await client.post("/api/auth/register", json={}, headers=remote)
        ).status == 403
        for headers in (
            {"Sec-Fetch-Site": "cross-site"},
            {"Origin": "https://example.org"},
        ):
            refused = await client.post("/api/auth/login", headers=headers)
            assert refused.status == 403
            assert "no-store" in refused.headers["Cache-Control"]
            assert (
                "frame-ancestors 'none'" in refused.headers["Content-Security-Policy"]
            )
        page = await client.get("/")
        assert "sha256-" in page.headers["Content-Security-Policy"]
        assert (
            "unsafe-inline"
            not in page.headers["Content-Security-Policy"]
            .split("script-src")[1]
            .split(";")[0]
        )
        monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
        assert (await client.get("/api/auth/me")).status == 200
        for headers in (
            remote,
            {"X-Forwarded-For": "127.0.0.1"},
            {"Authorization": "Basic invalid"},
        ):
            assert (await client.get("/api/auth/me", headers=headers)).status == 401
        monkeypatch.delenv("AUTOBOT_WEBHOOK_SECRET", raising=False)
        assert (
            await client.post("/api/discovery/webhooks/changedetection", json={})
        ).status == 401


@pytest.mark.asyncio
async def test_auth_aliases_and_catalog_budget():
    async with TestClient(TestServer(create_app())) as client:
        for i in range(10):
            path = "/api/auth/login" if i % 2 else "/api/v1/auth/register"
            assert (await client.post(path, json=[])).status == 400
        res = await client.post(
            "/api/auth/login", headers={"X-Forwarded-For": "10.10.1.2"}, json=[]
        )
        assert res.status == 429 and int(res.headers["Retry-After"]) > 0
        headers = {
            "Authorization": "Bearer " + create_session(1, "default@autobot.local")
        }
        for query in (
            "limit=-1",
            "limit=201",
            "limit=1&limit=2",
            "offset=-2",
            "limit=0",
        ):
            assert (
                await client.get("/api/jobs?" + query, headers=headers)
            ).status == 400
        for _ in range(7):
            assert (
                await client.get("/api/jobs?limit=200", headers=headers)
            ).status == 200
        res = await client.get("/api/v1/applications/jobs?limit=200", headers=headers)
        assert res.status == 429 and res.headers["Retry-After"]
        alias = await client.get(
            "/api/v1/applications/portals?limit=200", headers=headers
        )
        assert alias.status == 429
        assert (await client.get("/api/auth/me", headers=headers)).status == 200
        status = await (await client.get("/api/status", headers=headers)).json()
        assert {"qdrant_url", "resume_path", "session_saved"}.isdisjoint(status)


def test_durable_revocation_and_legacy_password_upgrade():
    email = "legacy@example.org"
    _, uid, _ = create_user(email, "temporary-123")
    password = "legacy-secret"
    salt = b"x" * 16
    legacy = (
        salt.hex()
        + "$"
        + hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100000).hex()
    )
    with get_db_connection() as db:
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (legacy, uid))
    assert authenticate_user(email, password)[0]
    token = create_session(uid, email)
    assert validate_session(token)["user_id"] == uid
    with get_db_connection() as db:
        assert (
            db.execute("SELECT password_hash FROM users WHERE id=?", (uid,))
            .fetchone()[0]
            .startswith("600000$")
        )
        assert token not in db.execute("SELECT token FROM user_sessions").fetchone()[0]
        db.execute("UPDATE users SET is_active=0 WHERE id=?", (uid,))
    assert validate_session(token) is None
    with get_db_connection() as db:
        db.execute("UPDATE users SET is_active=1 WHERE id=?", (uid,))
        db.execute("DELETE FROM user_sessions")
    assert validate_session(token) is None


def test_queue_goal_across_history_and_host_isolation():
    with get_db_connection() as db:
        db.executemany(
            """INSERT INTO application_queue(user_id,job_key,generation,version,target,state,answers,updated,receipt,after_png)
               VALUES(1,?,'g',1,?,?,'{}',unixepoch()-?,?,?)""",
            [
                (
                    str(i),
                    "https://jobs.example.org/" + str(i),
                    "submitted",
                    0,
                    "receipt",
                    "proof.png",
                )
                for i in range(150)
            ]
            + [
                (
                    "old",
                    "https://jobs.example.org/old",
                    "submitted",
                    86400 * 2,
                    "receipt",
                    "proof.png",
                ),
                ("unknown", "https://jobs.example.org/u", "uncertain", 0, "", ""),
                ("unverified", "https://jobs.example.org/no", "submitted", 0, "", ""),
                ("first", "https://jobs.example.org/a", "queued", 0, "", ""),
                ("same", "https://jobs.example.org/b", "queued", 0, "", ""),
                ("other", "https://other.example.org/c", "queued", 0, "", ""),
            ],
        )
    data = queue_snapshot(1)
    assert len(data["tasks"]) == 100
    assert data["progress"] == {
        "verified": 150,
        "goal": 150,
        "review": 0,
        "pending": 3,
        "uncertain": 1,
    }
    assert queue_snapshot(2)["progress"]["verified"] == 0
    assert claim()["job_key"] == "first"
    assert claim(inspect_other_than="https://jobs.example.org/")["job_key"] == "other"
    assert claim(inspect_other_than="https://jobs.example.org/") is None
    assert claim()["job_key"] == "same"
    with pytest.raises(ValueError, match="25"):
        queue_action(1, {"action": "inspect", "items": [{}] * (BATCH_SIZE + 1)})


@pytest.mark.asyncio
async def test_portal_default_is_bounded_and_pageable():
    for n in range(51):
        save_scraped_job(
            title="Python Backend Developer",
            company=f"Example {n}",
            location="Remote",
            description="Python FastAPI",
            source_name="Greenhouse",
            job_id=f"job_{n}",
            apply_url=f"https://boards.greenhouse.io/example/jobs/{1000 + n}",
            match_score=0.82,
        )
    headers = {"Authorization": "Bearer " + create_session(1, "default@autobot.local")}
    async with TestClient(TestServer(create_app())) as client:
        path = "/api/apply-portals?limit=0&min_score=all"
        first = await (await client.get(path, headers=headers)).json()
        second = await (await client.get(path + "&offset=50", headers=headers)).json()
        assert len(first["jobs"]) == 50 and first["has_more"]
        assert len(second["jobs"]) == 1 and not second["has_more"]
        assert second["jobs"][0]["id"] not in {r["id"] for r in first["jobs"]}
