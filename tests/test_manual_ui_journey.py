"""Phase 7: Full 20-step manual UI journey in Chromium with synthetic candidate and mock employers."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from src.application import reviewed, worker
from src.matching.pipeline import claim_search, process_search
from src.storage.db import get_db_connection, save_job_preferences
from src.web.server import create_app

MOCK_URL_1 = "https://jobs.lever.co/synth1/11111111-1111-1111-1111-111111111111/apply"
MOCK_URL_2 = "https://jobs.lever.co/synth2/22222222-2222-2222-2222-222222222222/apply"

SYNTHETIC_RESUME = """
Maya Deshmukh
maya.deshmukh@example.org | +91 9822001122 | Pune, Maharashtra, India
https://linkedin.com/in/mayadeshmukh | https://github.com/mayadeshmukh

EDUCATION
Pune Institute of Engineering
B.Tech in Computer Science | CGPA: 8.7/10 | 2021 - 2025

SKILLS
Python, FastAPI, PostgreSQL, SQL, Docker
Languages: English, Hindi
""".strip()


@pytest.mark.asyncio
async def test_20_step_manual_browser_journey(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
    monkeypatch.setenv("AUTOBOT_LOCAL_REVIEWED", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    monkeypatch.setenv("AUTOBOT_LIVE_SEND", "1")
    monkeypatch.setenv("AUTOBOT_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("AUTOBOT_HEADFUL", "0")
    monkeypatch.setattr("src.application.worker.send_receipt", lambda *_: None)

    async def fake_discover(_engine):
        return []

    monkeypatch.setattr("src.matching.pipeline.JobDiscoveryEngine.discover_jobs", fake_discover)

    resume_file = tmp_path / "maya_cv.txt"
    resume_file.write_text(SYNTHETIC_RESUME)

    with get_db_connection() as db:
        db.execute(
            """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
               application_status,job_status,posted_at,publication_precision,discovered_at,updated_at)
               VALUES('m1','Backend Engineer','lever','synth1','Python FastAPI SQL',?,'FORM_VERIFIED','OPEN',datetime('now','-30 minutes'),'instant','today','t1'),
               ('m2','Software Engineer','lever','synth2','Python SQL',?,'FORM_VERIFIED','OPEN',datetime('now','-2 hours'),'instant','today','t1')""",
            (MOCK_URL_1, MOCK_URL_2),
        )

    save_job_preferences(1, {"min_fit_threshold": 0})
    app = create_app()
    async with TestServer(app) as server:
        base_url = str(server.make_url("/"))
        console_errors: list[str] = []
        failed_requests: list[str] = []

        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page(viewport={"width": 1280, "height": 900})
            page.on("pageerror", lambda err: console_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("response", lambda res: failed_requests.append(f"{res.status} {res.url}") if res.status >= 400 else None)

            # TEST 1: Open dashboard
            await page.goto(base_url, wait_until="networkidle")
            assert await page.locator("#account-dialog").is_visible() is False
            assert "0 / 150" in await page.locator("#eng-confirmed").inner_text()

            # TEST 2 & 3: Upload resume via onboarding & review extracted info
            await page.locator("#ob-resume-input").set_input_files(str(resume_file))
            await page.wait_for_function("() => document.querySelector('#ob-full-name')?.value.includes('Maya')")
            assert await page.locator("#ob-email").input_value() == "maya.deshmukh@example.org"
            assert await page.locator("#ob-phone").input_value() == "+91 9822001122"

            # TEST 4, 5, 6, 7: Complete onboarding, preferences, Automatic mode, daily limit 150
            await page.fill("#ob-roles", "Backend Engineer, Software Engineer")
            await page.select_option("#ob-arrangement", "any")
            await page.fill("#ob-salary", "14 LPA")
            await page.fill("#ob-notice", "Immediate")
            await page.select_option("#ob-auth", "Yes")
            await page.select_option("#ob-sponsor", "No")
            await page.select_option("#ob-mode", "automatic")
            await page.fill("#ob-daily-limit", "150")
            await page.check("#ob-authorize")
            await page.click("#btn-complete-onboarding")
            await page.wait_for_timeout(400)

            # Ensure matching runs for Maya's uploaded resume
            run = claim_search()
            if run:
                await process_search(run)

            # Seed Needs Your Attention (both a Remember-auto question and an Ask-every-time question)
            # using real inspected forms from mock employer fixtures
            form1 = """<form method="POST" enctype="multipart/form-data">
            <label>Full Name<input name="name" required type="text"></label>
            <label>Email<input name="email" required type="email"></label>
            <label>Resume<input name="cv" required type="file"></label>
            <button>Submit application</button></form>"""
            form2 = form1.replace(
                "<button>",
                '<label>Preferred work city<input name="pref_city" required type="text"></label>'
                '<label>Official notice period<input name="notice" required type="text"></label><button>',
            )

            posts: list[str] = []

            async def mock_employer(route):
                if route.request.method == "POST":
                    posts.append(route.request.url)
                    return await route.fulfill(
                        content_type="text/html",
                        body="<h1>Application submitted!</h1><p>Confirmation ID: UISTEP20</p>",
                    )
                body = form1 if "synth1" in route.request.url else form2
                return await route.fulfill(content_type="text/html", body=body)

            original_ctx = browser.new_context

            async def ctx_factory(**kw):
                c = await original_ctx(**kw)
                await c.route("**/*", mock_employer)
                return c

            monkeypatch.setattr(browser, "new_context", ctx_factory)

            # Queue & inspect both roles in Automatic mode
            queued = reviewed.auto_enqueue_eligible(1)
            assert len(queued) == 2
            t1 = reviewed.claim(lane="inspector")
            await worker.process_claim(browser, t1)
            t2 = reviewed.claim(lane="inspector")
            await worker.process_claim(browser, t2)

            # TEST 8, 9, 10: Open Opportunities / Review queue -> Needs Your Attention
            await page.click("#nav-apply-portals")
            await page.wait_for_selector("#attention-box:not([hidden])")
            cards = page.locator("#attention-items .attention-card")
            assert await cards.count() >= 1

            # Answer first question with Choice A ("Remember & answer automatically")
            first_card = cards.first
            await first_card.locator("input").fill("Pune, India")
            await first_card.get_by_role("button", name="Remember & answer automatically").click()
            await page.wait_for_timeout(300)

            # Answer remaining question with Choice B ("Ask me every time")
            if await cards.count() >= 1:
                rem_card = cards.first
                await rem_card.locator("input").fill("Immediate")
                await rem_card.get_by_role("button", name="Ask me every time").click()
                await page.wait_for_timeout(300)

            # TEST 11 & 12: Start/run worker on authorized automatic job -> observe progression
            assert await worker.work_once(browser)
            assert len(posts) >= 1

            # TEST 13 & 14: Pause and Resume engine from Overview
            await page.click("#nav-mission")
            await page.wait_for_load_state("networkidle")
            await page.click("#btn-engine-pause-toggle")
            await page.wait_for_timeout(250)
            assert "Resume" in await page.locator("#btn-engine-pause-toggle").inner_text()
            await page.click("#btn-engine-pause-toggle")
            await page.wait_for_timeout(250)
            assert "Pause" in await page.locator("#btn-engine-pause-toggle").inner_text()

            # TEST 15 & 16: Switch to Manual mode, review prepared form
            await page.click("#btn-engine-mode-toggle")
            await page.wait_for_timeout(250)
            assert "Switch to Automatic" in await page.locator("#btn-engine-mode-toggle").inner_text()
            await page.click("#nav-apply-portals")
            await page.wait_for_load_state("networkidle")

            # TEST 17: Return to Automatic mode via Settings
            await page.click("#nav-settings")
            await page.wait_for_load_state("networkidle")
            await page.select_option("#set-app-mode", "automatic")
            await page.check("#set-authorize-auto")
            await page.click("#btn-save-mode")
            await page.wait_for_timeout(300)

            # TEST 18 & 19: Refresh website & verify persisted settings & live progress
            await page.reload(wait_until="networkidle")
            assert "1 / 150" in await page.locator("#eng-confirmed").inner_text()
            assert "Automatic" in await page.locator("#engine-mode-summary").inner_text()

            # TEST 20: Verify application tracker & mobile viewport layout (375x812)
            await page.click("#nav-applications")
            await page.locator("#jobs-table-body").get_by_text("Backend Engineer").wait_for(timeout=8000)
            await page.set_viewport_size({"width": 375, "height": 812})
            await page.wait_for_timeout(150)
            overflow = await page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 2")
            assert not overflow

            assert not console_errors, f"Console errors: {console_errors}"
            assert not failed_requests, f"Failed requests: {failed_requests}"
            await browser.close()
