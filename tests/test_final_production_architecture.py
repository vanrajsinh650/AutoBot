"""Comprehensive Phase 1-5 tests for production architecture, security, fairness, ATS matrix, and 150-app capacity benchmark."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.application import dispatch, providers, reviewed, validation, worker
from src.browser.backends.provider_factory import (
    RemoteReviewedBrowser,
    browser_usage_summary,
    estimate_browser_cost_usd,
    get_browser_backend,
)
from src.matching.pipeline import claim_search, process_search, store_resume
from src.storage.db import get_db_connection, init_db, save_job_preferences
from src.storage.object_store import LocalObjectStore, S3ObjectStore, materialize_object
from src.storage.pg_compat import CompatRow, PostgresCompatConnection, translate_sqlite_sql
from src.web.server import create_app


def test_cloudflare_worker_fails_closed_without_shared_admin():
    """worker.mjs must never fall back to owner@autobot.local or allow unconfigured protected routes."""
    script = """
import worker from './cloudflare/src/worker.mjs';
const r1 = await worker.fetch(new Request('https://app.example.com/api/auth/me'), {}, {});
const b1 = await r1.json();
const r2 = await worker.fetch(new Request('https://app.example.com/api/status'), {}, {});
const b2 = await r2.json();
const r3 = await worker.fetch(new Request('https://app.example.com/api/v1/architecture'), {}, {});
const b3 = await r3.json();
const r4 = await worker.fetch(
  new Request('https://app.example.com/api/auth/me'),
  { AUTOBOT_BACKEND_URL: 'http://insecure.example.com' },
  {}
);
const r5 = await worker.fetch(
  new Request('https://app.example.com/api/auth/me'),
  { AUTOBOT_BACKEND_URL: 'https://127.0.0.1:9' },
  {}
);
const b5 = await r5.json();
let forwardedOrigin;
globalThis.fetch = async (url, init) => {
  forwardedOrigin = init.headers.get("origin");
  return new Response(null, { status: 204 });
};
const origin = "chrome-extension://" + "a".repeat(32);
const preflight = await worker.fetch(new Request("https://app.example.com/api/v1/extension/jobs", {
  method: "OPTIONS", headers: { Origin: origin }
}), { AUTOBOT_BACKEND_URL: "https://api.example.com", AUTOBOT_EXTENSION_ORIGIN: origin }, {});
console.log(JSON.stringify({ preflight: preflight.status, forwardedOrigin, s1: r1.status, b1, s2: r2.status, b2, s3: r3.status, b3, s4: r4.status, s5: r5.status, b5 }));
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    data = json.loads(proc.stdout.strip())
    assert data["s1"] == 503 and data["b1"]["authenticated"] is False and data["b1"]["strict"] is True
    assert data["s2"] == 503 and data["b2"]["execution_backend_connected"] is False and data["b2"]["reviewed_apply"] is False
    assert data["s3"] == 503 and data["b3"]["chromium_available"] is False
    assert data["preflight"] == 204
    assert data["forwardedOrigin"] == "chrome-extension://" + "a" * 32
    assert data["s4"] == 502
    assert data["s5"] == 502 and data["b5"]["execution_backend_connected"] is False


def test_object_store_local_and_s3_sigv4_and_materialization(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOBOT_OBJECT_STORE_BACKEND", "local")
    monkeypatch.setenv("AUTOBOT_OBJECT_DIR", str(tmp_path / "objs"))
    local = LocalObjectStore()
    payload = b"%PDF-1.4\ntest resume content\n"
    sha = hashlib.sha256(payload).hexdigest()
    key = local.put_bytes("resumes/1/test.pdf", payload, "application/pdf")
    assert local.exists(key) is True
    assert local.get_bytes(key) == payload

    with materialize_object(local_path=str(tmp_path / "missing.pdf"), object_key=key, expected_sha256=sha) as path:
        assert path.read_bytes() == payload
    assert not path.exists()  # temporary materialized file cleaned up after exit

    # Verify S3ObjectStore AWS SigV4 signing & PUT/GET/DELETE flow via mocked HTTP transport
    saved: dict[str, bytes] = {}

    class FakeResp:
        def __init__(self, status_code: int, content: bytes = b""):
            self.status_code = status_code
            self.content = content

    def fake_request(self, method, url, headers=None, content=None):
        assert "AWS4-HMAC-SHA256" in headers["Authorization"]
        assert "x-amz-content-sha256" in headers
        if method == "PUT":
            saved[url] = content
            return FakeResp(200)
        if method == "GET":
            return FakeResp(200, saved[url]) if url in saved else FakeResp(404)
        if method == "DELETE":
            saved.pop(url, None)
            return FakeResp(204)
        return FakeResp(200 if url in saved else 404)

    s3 = S3ObjectStore(
        endpoint="https://r2.example.cloudflarestorage.com",
        bucket="autobot-private",
        access_key="AKIA_TEST",
        secret_key="SECRET_TEST",
        region="auto",
    )
    with patch("httpx.Client.request", new=fake_request):
        s3.put_bytes("proofs/1/shot.png", b"PNGDATA", "image/png")
        assert s3.get_bytes("proofs/1/shot.png") == b"PNGDATA"
        assert s3.exists("proofs/1/shot.png") is True
        assert s3.delete("proofs/1/shot.png") is True


def test_postgres_dialect_translation_and_compat_row():
    row = CompatRow({"id": 42, "state": "submitted"})
    assert row["id"] == 42 and row[0] == 42 and row[1] == "submitted" and dict(row)["state"] == "submitted"

    sql1, ret1 = translate_sqlite_sql(
        "INSERT OR REPLACE INTO worker_heartbeats(worker_id, lane, last_seen_at) VALUES(?, ?, unixepoch())"
    )
    assert "ON CONFLICT(worker_id) DO UPDATE SET" in sql1
    assert "%s" in sql1 and "?" not in sql1 and "EXTRACT(EPOCH FROM NOW())::BIGINT" in sql1
    assert ret1 is False

    sql2, ret2 = translate_sqlite_sql(
        "INSERT INTO resume_versions(user_id, version_name, file_path, file_hash, parsed_data, created_at) VALUES(?,?,?,?,?,?)"
    )
    assert sql2.endswith("RETURNING id") and ret2 is True

    sql3, _ = translate_sqlite_sql(
        "SELECT sum(state='submitted' and receipt!='') FROM application_queue WHERE json_extract(form,'$.automatic') IS NOT NULL"
    )
    assert "CASE WHEN state='submitted' AND receipt<>'' THEN 1 ELSE 0 END" in sql3
    assert "::jsonb ->> 'automatic'" in sql3


@pytest.mark.asyncio
async def test_readiness_endpoint_and_server_host_port_binding(monkeypatch):
    init_db()
    app = create_app()
    async with TestClient(TestServer(app)) as client:
        r_ok = await client.get("/api/v1/system/ready")
        assert r_ok.status == 200
        d_ok = await r_ok.json()
        assert d_ok["ready"] is True and d_ok["checks"]["database"]["ok"] is True

        # Require worker heartbeat -> 503 until a live heartbeat exists
        monkeypatch.setenv("AUTOBOT_REQUIRE_WORKER_HEARTBEAT", "1")
        r_no_worker = await client.get("/api/v1/system/ready")
        assert r_no_worker.status == 503

        worker.write_worker_heartbeat("w-test-1", lane="all", provider="chromium", active_claims=0)
        r_with_worker = await client.get("/api/v1/system/ready")
        assert r_with_worker.status == 200 and (await r_with_worker.json())["checks"]["worker"]["alive"] is True
        worker.write_worker_heartbeat("w-test-1", lane="all", provider="chromium", active_claims=0, status="stopped")
        assert (await client.get("/readyz")).status == 503


@pytest.mark.asyncio
async def test_remote_browser_lifecycle_idle_free_and_usage_telemetry():
    """Remote provider sessions stay closed while idle, open per claimed task, and log duration & cost."""
    events: list[str] = []

    class FakeBackend:
        backend_name = "cloudflare"
        _user_id = 1
        _session_id = "cf-sess-1"

        async def start(self):
            events.append("start")

            class FakeCtx:
                async def route(self, *_a): pass
                async def route_web_socket(self, *_a): pass
                async def close(self): events.append("ctx_close")

            class FakeBrowser:
                async def new_context(self, **_kw): return FakeCtx()

            self.browser = FakeBrowser()

        async def close(self):
            events.append("backend_close")

    mgr = RemoteReviewedBrowser(lambda: FakeBackend(), "cloudflare")
    async with mgr.session_scope() as browser:
        assert browser.is_connected() is True
        assert events == []  # zero paid session opened while idle!
        ctx = await browser.new_context()
        assert events == ["start"]
        await ctx.close()
        assert events == ["start", "ctx_close", "backend_close"]

    summary = browser_usage_summary(1)
    assert summary["sessions"] >= 1
    assert estimate_browser_cost_usd("cloudflare", 3_600_000) == pytest.approx(0.09, rel=1e-3)


def test_pass_b_rejects_unexpected_destination_and_ats_matrix():
    """Pass B catches destination redirects rather than comparing page.url to itself."""
    bad = validation.pass_b_actual_browser_values(
        fields=[{"type": "text", "required": True}],
        answers=["Vanraj"],
        readback_values=["Vanraj"],
        validity_ok=[True],
        file_ok=True,
        current_url="https://evil.example.com/steal",
        expected_url="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111/apply",
    )
    assert bad.passed is False and "destination changed" in bad.errors[0].lower()

    good = validation.pass_b_actual_browser_values(
        fields=[{"type": "text", "required": True}],
        answers=["Vanraj"],
        readback_values=["Vanraj"],
        validity_ok=[True],
        file_ok=True,
        current_url="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111/apply#top",
        expected_url="https://jobs.lever.co/acme/11111111-1111-1111-1111-111111111111/apply",
    )
    assert good.passed is True

    matrix = {r["provider"]: r for r in providers.capability_matrix()}
    for p in ("greenhouse", "lever", "ashby", "smartrecruiters", "personio"):
        assert matrix[p]["submission_supported"] is True
        assert matrix[p]["employer_receipt_verified"] is True
    for p in ("workday", "bamboohr", "teamtailor", "workable"):
        assert matrix[p]["discovery_supported"] is True
        assert matrix[p]["submission_supported"] is False
        with pytest.raises(ValueError):
            providers.ADAPTERS[p].before_send()


def test_fair_per_user_scheduling_and_scope_enforcement(tmp_path, monkeypatch):
    """User A's backlog must not starve User B, and resume/scope changes must block automatic transmission."""
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    init_db()
    with get_db_connection() as conn:
        for uid, email in ((1, "u1@example.org"), (2, "u2@example.org")):
            conn.execute(
                "INSERT OR IGNORE INTO users(id, email, password_hash, created_at, updated_at, is_active) VALUES(?,?, 'x', 'now', 'now', 1)",
                (uid, email),
            )
            conn.execute(
                "INSERT OR REPLACE INTO dispatch_policy(user_id, goal, cap, paused, application_mode, authorized_at) VALUES(?, 150, 150, 0, 'automatic', unixepoch())",
                (uid,),
            )
        # Queue 3 items for User 1 followed by 2 items for User 2 across distinct hosts
        u1_urls = [
            "https://jobs.lever.co/a0/11111111-1111-1111-1111-111111111110/apply",
            "https://jobs.ashbyhq.com/a1/11111111-1111-1111-1111-111111111111/application",
            "https://boards.greenhouse.io/a2/jobs/10002",
        ]
        u2_urls = [
            "https://jobs.smartrecruiters.com/b0/22222220-role",
            "https://b1.jobs.personio.de/job/22222",
        ]
        for i, url in enumerate(u1_urls):
            conn.execute(
                """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, answers, provider, attempt, updated)
                   VALUES(1, ?, 'g1', 1, ?, 'queued', '{}', 'lever', ?, 100)""",
                (f"c:u1_{i}", url, f"a1_{i}"),
            )
        for i, url in enumerate(u2_urls):
            conn.execute(
                """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, answers, provider, attempt, updated)
                   VALUES(2, ?, 'g2', 1, ?, 'queued', '{}', 'lever', ?, 200)""",
                (f"c:u2_{i}", url, f"a2_{i}"),
            )

    c1 = reviewed.claim(lane="inspector")
    c2 = reviewed.claim(lane="inspector")
    c3 = reviewed.claim(lane="inspector")
    c4 = reviewed.claim(lane="inspector")
    assert [c1["user_id"], c2["user_id"], c3["user_id"], c4["user_id"]] == [1, 2, 1, 2]

    # Verify HTTP 200 / confirmation phrase check rejects redirect/200 without explicit provider phrase
    assert providers.ADAPTERS["greenhouse"].parse_receipt("Thank you for applying!") is True
    assert providers.ADAPTERS["greenhouse"].parse_receipt("Page loaded successfully") is False

    # Scope matching blocks pinned resume mismatch
    ok, _ = dispatch.scope_matches(
        {"application_mode": "automatic", "authorized_at": 1, "auto_scope": json.dumps({"resume_version": 2, "roles": ["Backend"]})},
        {"version": 3, "title": "Backend Engineer", "score": 90},
    )
    assert ok is False


def test_150_application_mock_capacity_benchmark(tmp_path, monkeypatch):
    """Benchmark 150 authorized applications queued, inspected, approved, reserved, and confirmed in PostgreSQL-compatible schema."""
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_LIVE_SEND", "1")

    resume = tmp_path / "bench_cv.txt"
    resume.write_text(
        "Aarav Mehta\naarav@example.org | +91 9811112222 | Bengaluru, India\nSKILLS\nPython, SQL, FastAPI\n"
    )
    res = store_resume(1, resume, "bench_cv.txt", discover=False)
    save_job_preferences(1, {"min_fit_threshold": 0})
    mode_conf = reviewed.set_application_mode(
        1,
        mode="automatic",
        daily_limit=150,
        authorize=True,
        onboarding_completed=1,
        scope={"resume_version": res["version"]},
    )

    with get_db_connection() as conn:
        conn.execute("UPDATE search_runs SET state='ready' WHERE user_id=1")
        gen = conn.execute("SELECT generation FROM search_runs WHERE user_id=1").fetchone()[0]
        for idx in range(150):
            jid = f"bench_{idx:03d}"
            uid_part = f"{idx:08x}-1111-1111-1111-111111111111"
            url = f"https://jobs.lever.co/benchco{idx}/{uid_part}/apply"
            conn.execute(
                """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,ats_job_id,description,apply_url,
                   application_status,job_status,posted_at,publication_precision,discovered_at,updated_at)
                   VALUES(?, 'Python Backend Engineer', 'lever', ?, ?, 'Python FastAPI', ?, 'FORM_VERIFIED', 'OPEN', datetime('now','-20 minutes'), 'instant', 'today', 't1')""",
                (jid, f"benchco{idx}", uid_part, url),
            )
            conn.execute(
                "INSERT INTO job_matches(user_id, job_key, generation, revision, score, eligibility, provider) VALUES(1, ?, ?, 't1', 92.0, 'eligible', 'lever')",
                (f"c:{jid}", gen),
            )

    t0 = time.monotonic()
    first = reviewed.replenish_all_automatic(max_per_user=25)
    total_enqueued = len(first.get(1, []))
    while True:
        batch = reviewed.auto_enqueue_eligible(1, max_batch=25)
        if not batch:
            break
        total_enqueued += len(batch)
    assert total_enqueued == 150

    confirmed = 0
    for idx in range(150):
        row = reviewed.claim(lane="inspector")
        if not row:
            break
        task = dict(row)
        job = reviewed.validate_current(get_db_connection(), task)
        form = json.dumps({
            "fields": [{"name": "email", "type": "email", "label": "Email", "required": True, "value": "aarav@example.org"}],
            "review": f"rev_{idx}",
            "resume": job["version_name"],
            "automatic": mode_conf["scope_revision"],
        })
        answers = json.dumps(["aarav@example.org"])
        reviewed.change(task, "approved", form=form, answers=answers)
        sender_task = dict(reviewed.claim(lane="sender"))
        reviewed.change(sender_task, "sending")
        dispatch.reserve(sender_task)
        reviewed.change(sender_task, "submitted", receipt=f"Application submitted! · REF-{idx:03d}")
        confirmed += 1

    elapsed = time.monotonic() - t0
    snap = reviewed.queue_snapshot(1)
    assert confirmed == 150
    assert snap["progress"]["verified"] == 150
    assert snap["limits"]["used"] == 150
    # 151st must be blocked by daily cap
    assert reviewed.auto_enqueue_eligible(1, max_batch=5) == []
    print(f"BENCHMARK_150: confirmed={confirmed}, elapsed_s={elapsed:.3f}")


@pytest.mark.asyncio
async def test_two_account_strict_auth_isolation_and_restart_persistence_ui(tmp_path, monkeypatch):
    """Test two independent accounts registering via strict-auth Chromium UI and persisting across server restart."""
    from playwright.async_api import async_playwright

    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_DISABLE_SCHEDULER", "1")
    init_db()

    r1 = tmp_path / "alice.txt"
    r1.write_text("Alice Verma\nalice.verma@example.org | +91 9810010011 | Mumbai, India\nSKILLS\nPython, PostgreSQL\n")

    app1 = create_app()
    async with TestServer(app1) as srv1:
        url1 = str(srv1.make_url("/"))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            ctx1 = await browser.new_context(viewport={"width": 1280, "height": 800})
            page1 = await ctx1.new_page()
            await page1.goto(url1, wait_until="networkidle")
            await page1.wait_for_selector("#account-dialog[open]")
            await page1.fill("#account-email", "alice@example.org")
            await page1.fill("#account-password", "StrongPass!123")
            await page1.locator("#account-form button[value='register']").click()
            await page1.wait_for_selector("#account-dialog", state="hidden")

            await page1.locator("#ob-resume-input").set_input_files(str(r1))
            await page1.wait_for_function("() => document.querySelector('#ob-full-name')?.value.includes('Alice')")
            await page1.select_option("#ob-mode", "automatic")
            await page1.fill("#ob-daily-limit", "150")
            await page1.check("#ob-authorize")
            await page1.click("#btn-complete-onboarding")
            await page1.wait_for_timeout(300)

            # Separate browser context -> Account 2 registers and sees 0 leaked facts from Alice
            ctx2 = await browser.new_context(viewport={"width": 1280, "height": 800})
            page2 = await ctx2.new_page()
            await page2.goto(url1, wait_until="networkidle")
            await page2.wait_for_selector("#account-dialog[open]")
            await page2.fill("#account-email", "bob@example.org")
            await page2.fill("#account-password", "StrongPass!456")
            await page2.locator("#account-form button[value='register']").click()
            await page2.wait_for_selector("#account-dialog", state="hidden")
            await page2.wait_for_function("() => !document.querySelector('#engine-mode-summary')?.textContent.includes('Loading')")
            assert "Alice" not in await page2.locator("#ob-full-name").input_value()
            assert await page2.locator("#ob-email").input_value() != "alice.verma@example.org"
            assert "Manual" in await page2.locator("#engine-mode-summary").inner_text()
            await ctx2.close()
            await ctx1.close()
            await browser.close()

    # Restart simulation: brand-new aiohttp app against same persistent database -> Alice retains settings
    app2 = create_app()
    async with TestServer(app2) as srv2:
        url2 = str(srv2.make_url("/"))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            await page.goto(url2, wait_until="networkidle")
            await page.wait_for_selector("#account-dialog[open]")
            await page.fill("#account-email", "alice@example.org")
            await page.fill("#account-password", "StrongPass!123")
            await page.locator("#account-form button[value='login']").click()
            await page.wait_for_selector("#account-dialog", state="hidden")
            await page.wait_for_function("() => !document.querySelector('#engine-mode-summary')?.textContent.includes('Loading')")
            assert "Automatic" in await page.locator("#engine-mode-summary").inner_text()
            await browser.close()
