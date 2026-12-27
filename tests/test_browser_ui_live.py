"""
Live browser UI verification for the Mission Control dashboard.

Requires a running AutoBot web server on http://127.0.0.1:8000.
Marked 'live_integration' and auto-skipped when the server is unreachable,
so it never breaks offline test collection or CI runs.
"""

import asyncio
import os
import socket
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.live_integration

DASHBOARD_URL = os.environ.get("AUTOBOT_DASHBOARD_URL", "http://127.0.0.1:8000")

# Screenshots go to a local artifacts dir; override with AUTOBOT_UI_ARTIFACTS_DIR.
if os.environ.get("AUTOBOT_UI_ARTIFACTS_DIR"):
    ARTIFACTS_DIR = Path(os.environ["AUTOBOT_UI_ARTIFACTS_DIR"])
else:
    ARTIFACTS_DIR = Path(tempfile.gettempdir()) / "autobot_ui_artifacts"


def _server_reachable(url: str) -> bool:
    """Return True if the dashboard TCP port accepts connections."""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


async def run_live_browser_tests(page_url: str = DASHBOARD_URL, expected_portals=None):
    """Read-only smoke check; supports empty databases and never opens employer sites."""
    from urllib.parse import urlparse

    from playwright.async_api import async_playwright, expect

    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium is not installed")
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1400, "height": 900})
            errors = []
            api_failures = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("response", lambda response: api_failures.append(
                f"{response.status} {response.url}"
            ) if "/api/" in response.url and response.status >= 400 else None)
            origin = urlparse(page_url).netloc

            async def local_only(route):
                if urlparse(route.request.url).netloc == origin:
                    await route.continue_()
                else:
                    await route.abort()

            await page.route("**/*", local_only)
            await page.goto(page_url, wait_until="domcontentloaded")
            await expect(page.locator("#sse-text")).to_have_text("Telemetry connected")
            await expect(page.locator("#watch-bot-checkbox, .btn-apply-single")).to_have_count(0)

            async with page.expect_response(lambda r: "/api/apply-portals?" in r.url and "limit=0" in r.url) as pending:
                await page.locator('[data-view="apply-portals"]').click()
            response = await pending.value
            assert response.ok, await response.text()
            portals = await response.json()
            jobs = portals["jobs"]
            if expected_portals is not None:
                assert len(jobs) == expected_portals
            await expect(page.locator(".portal-card")).to_have_count(len(jobs))
            await expect(page.locator("#stat-apply-total")).to_have_text(str(portals["grand_total"]))
            if jobs:
                await page.locator(".btn-view-desc").first.click()
                await expect(page.locator("#job-modal-overlay")).to_be_visible()
                await expect(page.locator("#modal-job-title")).to_have_text(jobs[0]["title"])
                await expect(page.locator("#modal-apply-link")).to_be_visible()
                if not jobs[0].get("linkedin_url") and "linkedin" not in str(jobs[0].get("platform", "")).lower():
                    await expect(page.locator("#modal-linkedin-link")).to_be_hidden()
                await page.locator("#modal-close-btn").click()
                await expect(page.locator("#job-modal-overlay")).to_be_hidden()
            else:
                await expect(page.locator("#portals-cards-grid")).to_contain_text("No portals match")
            await page.screenshot(path=str(ARTIFACTS_DIR / "browser_portals_overview.png"),
                                  animations="disabled")

            for view, endpoint in (
                ("discovery", "/api/discovery/jobs"),
                ("applications", "/api/jobs"),
                ("profile", "/api/candidate/preferences"),
                ("settings", "/api/learned-qa"),
            ):
                async with page.expect_response(lambda r, path=endpoint: urlparse(r.url).path == path) as pending:
                    await page.locator(f'[data-view="{view}"]').click()
                response = await pending.value
                assert response.ok, await response.text()
                await expect(page.locator(f"#view-{view}")).to_be_visible()
            for view in ("matching", "packs", "mission"):
                await page.locator(f'[data-view="{view}"]').click()
                await expect(page.locator(f"#view-{view}")).to_be_visible()
            assert not api_failures, api_failures
            assert not errors, errors
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_live_browser_ui():
    """Live UI verification; skipped automatically when the dashboard is down."""
    if not _server_reachable(DASHBOARD_URL):
        pytest.skip(f"AutoBot dashboard not reachable at {DASHBOARD_URL}; skipping live UI test.")
    await run_live_browser_tests()


if __name__ == "__main__":
    # Allow direct execution: python tests/test_browser_ui_live.py
    if not _server_reachable(DASHBOARD_URL):
        raise SystemExit(f"Dashboard not reachable at {DASHBOARD_URL}. Start it with: python main.py --ui")
    asyncio.run(run_live_browser_tests())
