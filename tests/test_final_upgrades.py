"""Regression tests for final production upgrades: PG dialect, journal reconciliation,
<form>-less SPA forms, provider matrix, resume intelligence, configurable scoring, and UI controls."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from src.application import dispatch, providers, reviewed, worker
from src.ingestion.models import DocumentChunk, SectionType
from src.ingestion.structured_resume import parse_structured_profile
from src.matching.scorer import DeterministicFitScorer, JobRequirementsExtracted
from src.storage.db import get_db_connection, init_db
from src.storage.pg_compat import translate_sqlite_sql
from src.web.server import create_app
from tests.test_reviewed_pipeline import seed


def test_pg_compat_unixepoch_with_column_arg():
    sql, _ = translate_sqlite_sql(
        "SELECT count(*) FROM canonical_jobs c WHERE unixepoch(c.first_seen_at) >= unixepoch() - 3600"
    )
    assert "autobot_try_ts(CAST(c.first_seen_at AS TEXT))" in sql
    assert "EXTRACT(EPOCH FROM NOW())::BIGINT" in sql


def test_reconcile_journals_repairs_attempt_mismatch_and_preserves_uncertain():
    init_db()
    with get_db_connection() as db:
        db.execute(
            "INSERT OR IGNORE INTO users(id, email, password_hash, created_at, updated_at, is_active) VALUES(1, 'u1@ex.org', 'x', 'now', 'now', 1)"
        )
        db.execute(
            """INSERT INTO dispatch_attempts(attempt, user_id, job_key, snapshot, sent_at, confirmed_at, proof_hash)
               VALUES('journal-att-1', 1, 'c:j1', '{}', 1000, 1001, 'hash1')"""
        )
        db.execute(
            """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, answers, attempt, receipt, sent_at, updated)
               VALUES(1, 'c:j1', 'g1', 1, 'https://job-boards.greenhouse.io/co/jobs/1', 'submitted', '{}', 'stale-att', 'Thank you · /co/jobs/1/confirmation', 1000, 1001),
                     (1, 'c:j2', 'g1', 1, 'https://job-boards.greenhouse.io/co/jobs/2', 'uncertain', '{}', '', '', NULL, 1001)"""
        )
        res = dispatch.reconcile_journals(db, user_id=1)
        assert res["reconciled_queue_attempts"] == 1
        row1 = db.execute("SELECT attempt, receipt FROM application_queue WHERE user_id=1 AND job_key='c:j1'").fetchone()
        row2 = db.execute("SELECT state, attempt FROM application_queue WHERE user_id=1 AND job_key='c:j2'").fetchone()
        assert row1["attempt"] == "journal-att-1" and "Thank you" in row1["receipt"]
        assert row2["state"] == "uncertain" and row2["attempt"] == ""


def test_extended_provider_capability_matrix():
    matrix = {row["provider"]: row for row in providers.capability_matrix()}
    for required_provider in (
        "greenhouse", "lever", "ashby", "smartrecruiters", "personio", "pinpoint",
        "workable", "teamtailor", "bamboohr", "jazzhr", "recruitee", "freshteam",
        "zoho_recruit", "workday", "oracle_recruiting", "sap_successfactors",
        "taleo", "adp_recruiting", "ukg", "dayforce",
    ):
        assert required_provider in matrix
    assert matrix["workable"]["form_inspection_supported"] is True
    assert matrix["workable"]["form_filling_supported"] is True
    assert matrix["workable"]["submission_supported"] is False
    assert matrix["oracle_recruiting"]["classification"] == "discovery_only"
    assert matrix["greenhouse"]["classification"] == "full_verified"


def test_resume_professional_skills_confidence_and_configurable_scorer():
    chunks = [
        DocumentChunk(
            chunk_id="0",
            content="Riya Patel\nriya@example.org | +91 9822211100 | Pune, India\nhttps://github.com/riyapatel",
            section=SectionType.CONTACT,
            source="resume",
        ),
        DocumentChunk(
            chunk_id="1",
            content="Python, FastAPI, PostgreSQL, Agile, System Design, Code Review, Leadership",
            section=SectionType.SKILLS,
            source="resume",
        ),
    ]
    prof = parse_structured_profile(chunks, use_groq=False)
    assert "Agile" in prof["professional_skills"]
    assert "System Design" in prof["professional_skills"]
    assert all(isinstance(f.get("confidence"), float) and 0 < f["confidence"] <= 1.0 for f in prof["facts"])

    reqs = JobRequirementsExtracted(
        required_skills=["Python", "FastAPI"],
        preferred_skills=["PostgreSQL"],
        responsibilities=["Design REST APIs"],
        min_years_experience=1.0,
    )
    breakdown = DeterministicFitScorer.calculate_score(
        prof,
        {
            "target_roles": ["Backend Engineer"],
            "experience_level": "entry",
            "work_arrangement": "remote",
            "target_locations": ["Pune"],
            "industry_preferences": ["Fintech"],
            "employment_types": ["full-time"],
            "scoring_weights": {
                "required_skills": 0.30,
                "responsibilities": 0.20,
                "target_role": 0.15,
                "experience_edu": 0.10,
                "preferred_skills": 0.05,
                "seniority": 0.05,
                "location": 0.05,
                "industry": 0.05,
                "employment_type": 0.05,
            },
        },
        "Junior Backend Engineer",
        reqs,
        job_metadata={"location": "Pune, India", "industry": "Fintech", "employment_type": "full-time"},
    )
    assert breakdown.extra_scores["seniority"] == 100.0
    assert breakdown.extra_scores["location"] == 100.0
    assert breakdown.extra_scores["industry"] == 100.0
    assert breakdown.extra_scores["employment_type"] == 100.0
    assert breakdown.overall_score > 70.0


@pytest.mark.asyncio
async def test_formless_ashby_spa_and_benign_iframe_inspection(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    with get_db_connection() as db:
        job = reviewed.target(db, 1, "c:x")

    ashby_job = {
        **job,
        "ats_provider": "ashby",
        "ats_tenant": "acme",
        "ats_job_id": "00000000-1111-2222-3333-444444444444",
        "apply_url": "https://jobs.ashbyhq.com/acme/00000000-1111-2222-3333-444444444444/application",
    }
    ashby_dom = """
    <main>
      <div>
        <label>Name<input name="_systemfield_name" type="text" required></label>
        <label>Email<input name="email" type="email" required></label>
        <label>Resume<input name="resume" type="file" required></label>
        <label>Why Acme?<textarea name="why" required></textarea></label>
        <div>
          <label class="_required_f7cvd" for="yn-field">Willing to relocate?</label>
          <div class="ashby-application-form-input-yesno">
            <button type="button" data-option="yes" aria-pressed="false" onclick="const c=this.parentElement.querySelector('input');c.checked=true;this.setAttribute('aria-pressed','true');">Yes</button>
            <button type="button" data-option="no" aria-pressed="false">No</button>
            <input type="checkbox" name="yn-field" tabindex="-1" style="display:none">
          </div>
        </div>
        <textarea name="g-recaptcha-response" class="g-recaptcha-response" style="display:none"></textarea>
        <iframe src="https://content.googleapis.com/static/proxy.html" style="display:none"></iframe>
        <button type="button">Submit Application</button>
      </div>
    </main>
    """
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        page = await browser.new_page()
        await page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=ashby_dom))
        await page.goto(ashby_job["apply_url"])
        fields, _, _ = await worker.inspect(page, ashby_job)
        assert [f["type"] for f in fields] == ["text", "email", "file", "textarea", "checkbox"]
        assert fields[0]["value"] == "Ada Student"
        assert fields[1]["value"] == "ada@example.org"
        assert fields[4]["label"] == "Willing to relocate?"
        assert fields[4]["required"] is True
        assert fields[4]["ashby_yesno"] is True
        await browser.close()


def test_eligibility_title_country_override_for_generic_remote():
    from src.discovery.models import EmploymentType, NormalizedJob
    from src.matching.eligibility import EligibilityEngine, EligibilityStatus

    job = NormalizedJob(
        canonical_id="p1",
        stable_id="p1",
        source_name="greenhouse",
        source_type="greenhouse",
        description="Remote AI trainer",
        title="Accountants - AI Training - Austin, US",
        company="Prolific",
        location="Remote",
        country="",
        employment_type=EmploymentType.FULL_TIME,
        is_remote=True,
        apply_url="https://job-boards.eu.greenhouse.io/prolific/jobs/1",
        job_url="https://job-boards.eu.greenhouse.io/prolific/jobs/1",
    )
    st, fails, _ = EligibilityEngine.evaluate(job, {"eligible_countries": ["India"]})
    assert st == EligibilityStatus.INELIGIBLE
    assert any("United States" in f for f in fails)


def test_s3_resume_upload_validation_and_captcha_reason():
    import hashlib
    from src.application import dispatch

    content = b"%PDF-1.4\nhello"
    digest = hashlib.sha256(content).hexdigest()
    boundary = "----TestBoundary123"
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="key"\r\n\r\nuploads/123\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="resume.pdf"\r\n\r\n'
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    assert worker.matches_s3_resume_upload(f"multipart/form-data; boundary={boundary}", body, digest) is True
    assert worker.matches_s3_resume_upload(f"multipart/form-data; boundary={boundary}", body, "deadbeef") is False
    bad_body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="extra_leak"\r\n\r\nsecret\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="resume.pdf"\r\n\r\n'
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    assert worker.matches_s3_resume_upload(f"multipart/form-data; boundary={boundary}", bad_body, digest) is False
    assert (
        dispatch.reason(
            "manual",
            "Interactive human verification required (www.recaptcha.net prevented unattended submit).",
        )
        == "captcha"
    )


@pytest.mark.asyncio
async def test_dashboard_threshold_presets_and_mobile_layout(monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
    monkeypatch.setenv("AUTOBOT_LOCAL_REVIEWED", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_DISABLE_SCHEDULER", "1")
    init_db()

    async with TestServer(create_app()) as srv:
        url = str(srv.make_url("/"))
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            for vp in ({"width": 1280, "height": 800}, {"width": 390, "height": 844}):
                ctx = await browser.new_context(viewport=vp)
                page = await ctx.new_page()
                errs = []
                page.on("pageerror", lambda e: errs.append(str(e)))
                await page.goto(url, wait_until="networkidle")
                overflow = await page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
                assert overflow is False
                assert not errs
                if vp["width"] == 1280:
                    await page.locator('#eng-threshold-presets button[data-val="75"]').click()
                    await page.wait_for_timeout(200)
                    assert await page.locator("#eng-threshold-input").input_value() == "75"
                    await page.fill("#eng-daily-limit", "120")
                    await page.click("#btn-eng-apply-limit")
                    await page.wait_for_timeout(200)
                await ctx.close()
            await browser.close()
