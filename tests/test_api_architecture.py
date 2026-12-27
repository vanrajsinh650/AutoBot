"""
Integration tests for AutoBot's separated API architecture:
  1. LinkedIn API (`/api/v1/linkedin/*`)
  2. Unified Free ATS API (`/api/v1/free-ats/*`)
  3. Paid & Key-Gated External APIs (`/api/v1/paid-apis/*`)
  4. Core Platform additions (`/api/v1/architecture`, batch matching, SMTP email receipts)
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
import pytest
import pytest_asyncio

from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.notifications.email_service import EmailConfig, EmailNotificationService
from src.storage.auth import create_session
from src.storage.db import get_db_connection, save_candidate_profile, save_scraped_job
from src.web.server import create_app


@pytest_asyncio.fixture
async def client():
    app = create_app()
    server = TestServer(app)
    c = TestClient(server)
    await c.start_server()
    yield c
    await c.close()


@pytest.fixture
def auth_headers():
    token = create_session(user_id=1, email="candidate@autobot.local")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_architecture_index_exposes_three_separated_apis(client: TestClient):
    resp = await client.get("/api/v1/architecture")
    assert resp.status == 200
    data = await resp.json()
    assert data["mode"] == "review_only"
    apis = data["job_source_apis"]
    assert set(apis.keys()) == {"linkedin", "free_ats", "paid_apis"}
    assert "POST /api/v1/linkedin/scrape-with-resume" in apis["linkedin"]["endpoints"]
    assert "POST /api/v1/free-ats/sync" in apis["free_ats"]["endpoints"]
    assert "GET /api/v1/paid-apis/usage" in apis["paid_apis"]["endpoints"]
    assert "matching" in data["platform_apis"]
    assert "notifications" in data["platform_apis"]


@pytest.mark.asyncio
async def test_linkedin_scrape_with_resume_and_filtered_jobs(client: TestClient, auth_headers):
    form = FormData()
    form.add_field(
        "file",
        (
            b"Jane Doe\nEmail: jane@example.com\n"
            b"Skills: Python, FastAPI, PostgreSQL, Docker, Playwright\n"
            b"Experience: Senior Backend Python Engineer (6 years)\n"
        ),
        filename="jane_resume.txt",
        content_type="text/plain",
    )
    form.add_field("min_score", "60")
    form.add_field("wait", "true")

    async def fake_run_linkedin_scrape(**kwargs):
        save_scraped_job(
            job_id="li-match-1",
            title="Senior Python FastAPI Engineer",
            company="Acme AI",
            location="Remote",
            description="Python FastAPI PostgreSQL Docker Playwright backend role",
            apply_url="https://www.linkedin.com/jobs/view/12345",
            source_name="LinkedIn",
        )
        save_scraped_job(
            job_id="gh-other-1",
            title="Greenhouse Non-LinkedIn Role",
            company="OtherCo",
            location="NYC",
            description="Python role",
            apply_url="https://boards.greenhouse.io/otherco/jobs/1",
            source_name="greenhouse",
        )
        return {
            "scraped_count": 1,
            "keywords": kwargs.get("keywords", []),
            "jobs": [
                {
                    "stable_id": "li-match-1",
                    "title": "Senior Python FastAPI Engineer",
                    "company": "Acme AI",
                    "match_score": 0.91,
                    "match_pct": 91,
                }
            ],
        }

    with patch("src.api.linkedin.routes.run_linkedin_scrape", side_effect=fake_run_linkedin_scrape):
        resp = await client.post("/api/v1/linkedin/scrape-with-resume", data=form, headers=auth_headers)
    assert resp.status == 200
    payload = await resp.json()
    assert payload["success"] is True
    assert payload["api"] == "linkedin"
    assert payload["min_score"] == pytest.approx(0.60)
    assert payload["resume"]["filename"] == "jane_resume.txt"
    assert payload["scraped_count"] == 1

    # /api/v1/linkedin/jobs must return ONLY LinkedIn-sourced jobs
    jobs_resp = await client.get("/api/v1/linkedin/jobs?min_score=0", headers=auth_headers)
    assert jobs_resp.status == 200
    jobs_data = await jobs_resp.json()
    assert jobs_data["api"] == "linkedin"
    returned_ids = {j["stable_id"] for j in jobs_data["jobs"]}
    assert "li-match-1" in returned_ids
    assert "gh-other-1" not in returned_ids


@pytest.mark.asyncio
async def test_free_ats_providers_jobs_and_bounded_sync(client: TestClient, auth_headers):
    save_candidate_profile(
        1,
        {
            "full_name": "Jane Doe",
            "technical_skills": ["Python", "FastAPI", "PostgreSQL", "Kubernetes"],
            "primary_skills": ["Python", "FastAPI", "PostgreSQL", "Kubernetes"],
            "experience_years": 5,
            "target_titles": ["Backend Python Engineer"],
        },
    )
    dedup = CanonicalDeduplicator()
    with get_db_connection() as conn:
        gh_res = dedup.upsert_canonical_job(
            conn,
            source_id="greenhouse:freeco",
            source_record_id="1",
            company_name="FreeCo",
            company_domain="freeco.example",
            title="Backend Python Engineer",
            location="Remote",
            country="US",
            job_url="https://boards.greenhouse.io/freeco/jobs/1",
            apply_url="https://boards.greenhouse.io/freeco/jobs/1",
            description="Build Python FastAPI PostgreSQL Kubernetes services.",
            ats_provider="greenhouse",
            ats_tenant="freeco",
            ats_job_id="1",
            application_status="FORM_VERIFIED",
        )
        wd_res = dedup.upsert_canonical_job(
            conn,
            source_id="workday:freeco",
            source_record_id="wd-1",
            company_name="FreeCo",
            company_domain="freeco.example",
            title="Workday Login Required Engineer",
            location="Remote",
            country="US",
            job_url="https://freeco.myworkdayjobs.com/en-US/Careers/job/1",
            apply_url="https://freeco.myworkdayjobs.com/en-US/Careers/job/1",
            description="Workday portal requiring account login.",
            ats_provider="workday",
            ats_tenant="freeco",
            ats_job_id="wd-1",
            application_status="AUTH_REQUIRED",
        )
        conn.commit()
    gh_id = gh_res["job_id"]
    wd_id = wd_res["job_id"]

    prov_resp = await client.get("/api/v1/free-ats/providers", headers=auth_headers)
    assert prov_resp.status == 200
    prov_data = await prov_resp.json()
    assert prov_data["api"] == "free_ats"
    assert prov_data["total_providers"] >= 50
    assert len(prov_data["providers"]) >= 50

    jobs_resp = await client.get(
        "/api/v1/free-ats/jobs?exclude_auth_required=true&min_score=10&freshness=all",
        headers=auth_headers,
    )
    assert jobs_resp.status == 200
    jobs_data = await jobs_resp.json()
    assert jobs_data["api"] == "free_ats"
    ids = {j["job_id"] for j in jobs_data["jobs"]}
    assert gh_id in ids
    assert wd_id not in ids

    with patch("src.api.free_ats.service.JobDiscoveryEngine.discover_jobs", return_value=[]):
        sync_resp = await client.post(
            "/api/v1/free-ats/sync",
            json={"max_boards": 3, "include_fast_feeds": False, "include_sweden": False},
            headers=auth_headers,
        )
    assert sync_resp.status == 200
    sync_data = await sync_resp.json()
    assert sync_data["success"] is True
    assert sync_data["api"] == "free_ats"
    assert sync_data["boards_polled"] <= 3


@pytest.mark.asyncio
async def test_paid_apis_providers_sync_and_usage(client: TestClient, auth_headers):
    prov_resp = await client.get("/api/v1/paid-apis/providers", headers=auth_headers)
    assert prov_resp.status == 200
    prov_data = await prov_resp.json()
    assert prov_data["api"] == "paid_apis"
    assert len(prov_data["providers"]) >= 15

    # Without API keys configured, connectors skip cleanly without spending credits
    sync_resp = await client.post(
        "/api/v1/paid-apis/sync",
        json={"providers": ["headcount_labs", "usajobs"], "limit": 5},
        headers=auth_headers,
    )
    assert sync_resp.status == 200
    sync_data = await sync_resp.json()
    assert sync_data["api"] == "paid_apis"
    assert sync_data["providers_checked"] == 2
    assert all(r["status"] == "skipped_credentials" for r in sync_data["results"])

    usage_resp = await client.get("/api/v1/paid-apis/usage", headers=auth_headers)
    assert usage_resp.status == 200
    usage_data = await usage_resp.json()
    assert usage_data["api"] == "paid_apis"
    assert "total_spent_usd" in usage_data

    paid_jobs_resp = await client.get("/api/v1/paid-apis/jobs", headers=auth_headers)
    assert paid_jobs_resp.status == 200
    paid_jobs_data = await paid_jobs_resp.json()
    assert paid_jobs_data["api"] == "paid_apis"
    assert isinstance(paid_jobs_data["jobs"], list)


@pytest.mark.asyncio
async def test_batch_matching_and_email_notifications(client: TestClient, auth_headers):
    save_candidate_profile(
        1,
        {
            "full_name": "Jane Doe",
            "email": "jane@example.com",
            "technical_skills": ["Python", "SQL", "FastAPI"],
            "primary_skills": ["Python", "SQL", "FastAPI"],
            "experience_years": 4,
            "target_titles": ["Backend Engineer"],
        },
    )
    save_scraped_job(
        job_id="batch-job-1",
        title="Backend Engineer (Python/FastAPI)",
        company="BetaCorp",
        location="Remote",
        description="Python FastAPI SQL distributed systems.",
        apply_url="https://jobs.lever.co/betacorp/1",
        source_name="lever",
    )

    match_resp = await client.post(
        "/api/v1/matching/batch-evaluate",
        json={"min_score": 10, "source": "jobs", "limit": 20},
        headers=auth_headers,
    )
    assert match_resp.status == 200
    match_data = await match_resp.json()
    assert match_data["success"] is True
    assert match_data["evaluated_count"] >= 1
    assert any(j["stable_id"] == "batch-job-1" for j in match_data["jobs"])

    email_status_resp = await client.get("/api/v1/notifications/email-status", headers=auth_headers)
    assert email_status_resp.status == 200
    email_status = await email_status_resp.json()
    assert "enabled" in email_status
    assert "configured" in email_status

    cfg = EmailConfig(
        enabled=True,
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="mailer@example.com",
        smtp_password="secret",
        use_tls=True,
        from_address="noreply@autobot.local",
    )
    svc = EmailNotificationService(config=cfg)
    smtp_mock = MagicMock()
    smtp_ctx = MagicMock()
    smtp_ctx.__enter__.return_value = smtp_mock
    smtp_ctx.__exit__.return_value = False
    with patch("src.notifications.email_service.smtplib.SMTP", return_value=smtp_ctx):
        sent = svc.send_application_confirmation(
            to_email="jane@example.com",
            job_title="Backend Engineer",
            company="BetaCorp",
            apply_url="https://jobs.lever.co/betacorp/1",
            submitted_at="2026-12-24T12:00:00Z",
            submitted_fields={"email": "jane@example.com", "full_name": "Jane Doe"},
        )
    assert sent["sent"] is True
    assert sent["recipient"] == "jane@example.com"
    smtp_mock.starttls.assert_called_once()
    smtp_mock.login.assert_called_once_with("mailer@example.com", "secret")
    smtp_mock.send_message.assert_called_once()
