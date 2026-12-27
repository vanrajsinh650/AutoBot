"""Exercise the dashboard against real routes and an isolated SQLite database."""

import pytest
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

from src.storage.db import get_candidate_profile, get_db_connection, save_scraped_job
from src.utils.config import get_config
from src.web.server import create_app
from tests import test_browser_ui_live as browser_checks


@pytest.mark.asyncio
@pytest.mark.parametrize("seed_jobs", [False, True], ids=["empty", "populated"])
async def test_dashboard_with_real_backend(seed_jobs, monkeypatch, tmp_path):
    monkeypatch.delenv("AUTOBOT_STRICT_AUTH", raising=False)
    monkeypatch.setenv("AUTOBOT_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("AUTOBOT_OFFLINE", "1")
    monkeypatch.setenv("AUTOBOT_STORAGE_BACKEND", "sqlite")
    config = get_config().model_copy(deep=True)
    config.profile.resume_path = str(tmp_path / "no-resume.pdf")
    monkeypatch.setattr("src.web.routes.get_config", lambda: config)
    monkeypatch.setattr(browser_checks, "ARTIFACTS_DIR", tmp_path / "screenshots")
    if seed_jobs:
        save_scraped_job(
            title="Python Developer", company="Example", location="Remote",
            description="Build Python services", source_name="Greenhouse",
            apply_url="https://boards.greenhouse.io/example/jobs/1234567",
            job_id="browser-integration-job", match_score=0.85,
        )
    async with TestServer(create_app()) as server:
        await browser_checks.run_live_browser_tests(str(server.make_url("/")),
                                                   expected_portals=int(seed_jobs))
        if seed_jobs:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                try:
                    page = await browser.new_page()
                    await page.route("https://**", lambda route: route.abort())
                    await page.goto(str(server.make_url("/")))
                    async with page.expect_response("**/api/candidate/preferences"):
                        await page.locator('[data-view="profile"]').click()
                    await page.locator("#cand-full-name").fill("Browser Test Candidate")
                    await page.locator("#cand-tech-skills").fill("Python, FastAPI")
                    async with page.expect_response(lambda r: r.request.method == "PUT") as pending:
                        await page.locator("#btn-save-cand-profile").click()
                    assert (await pending.value).ok
                    assert get_candidate_profile(1)["technical_skills"] == ["Python", "FastAPI"]

                    await page.locator('[data-view="discovery"]').click()
                    await page.locator(".btn-evaluate").first.click()
                    await expect(page.locator(".eval-title")).to_have_text("Python Developer at Example")
                    await page.locator("#btn-prepare-pack").click()
                    approval = page.locator("#pack-approval-check")
                    await expect(approval).to_be_visible()
                    async with page.expect_response("**/api/application/approve") as pending:
                        await approval.check()
                    assert (await pending.value).ok
                    with get_db_connection() as conn:
                        assert conn.execute("SELECT user_approved FROM application_packs").fetchone()[0] == 1
                    async with page.expect_download() as download:
                        await page.get_by_role("link", name="Download pack").click()
                    assert await (await download.value).failure() is None
                finally:
                    await browser.close()
