"""Offline browser regressions for the dashboard's real HTML, CSS and JS."""

import json
import mimetypes
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio
from playwright.async_api import async_playwright, expect

STATIC = Path(__file__).resolve().parents[1] / "src/web/static"
JOB = {
    "id": 1, "stable_id": "test-job", "title": "Python Developer",
    "company": "Example", "platform": "Greenhouse", "match_score": 0.85,
    "description": "Build Python services", "location": "Remote",
}


@pytest_asyncio.fixture
async def dashboard():
    async with async_playwright() as pw:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Playwright Chromium is not installed")
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def serve(route):
            path = urlparse(route.request.url).path
            if path == "/" or path.startswith("/static/"):
                name = "index.html" if path == "/" else path.removeprefix("/static/")
                mime = {"html": "text/html", "css": "text/css", "js": "text/javascript"}
                await route.fulfill(body=(STATIC / name).read_bytes(),
                                    content_type=mime.get(name.rsplit(".", 1)[1], mimetypes.guess_type(name)[0] or "application/octet-stream"))
                return
            if path == "/api/events":
                await route.fulfill(body=": connected\n\n", content_type="text/event-stream")
                return
            responses = {
                "/api/status": {"status": "idle", "current_node": "idle",
                                "browser_health": {"is_admin": False}},
                "/api/apply-portals": {"jobs": [JOB], "grand_total": 1,
                                       "platforms": {"Greenhouse": 1}},
                "/api/discovery/jobs": {"jobs": [JOB]},
                "/api/jobs": {"jobs": [], "total": 0},
                "/api/application/prepare": {"id": 7, "user_approved": False},
                "/api/matching/evaluate": {"job_title": JOB["title"], "company": "Example",
                                           "overall_score": 85, "eligibility_status": "eligible"},
            }
            await route.fulfill(json=responses.get(path, {}))

        await page.route("http://dashboard.test/**", serve)
        await page.route("https://**", lambda route: route.abort())
        await page.goto("http://dashboard.test/")
        await expect(page.locator("#cand-name")).to_have_text("No profile yet")
        yield page, errors
        await browser.close()


@pytest.mark.asyncio
async def test_hidden_portal_actions_stay_hidden_until_available(dashboard):
    page, errors = dashboard
    await page.locator('[data-view="apply-portals"]').click()
    await expect(page.locator(".portal-card")).to_have_count(1)
    await expect(page.locator("#btn-delete-selected")).to_be_hidden()
    await expect(page.locator("#btn-clear-selection")).to_be_hidden()
    await page.locator(".btn-view-desc").click()
    await expect(page.locator("#job-modal-overlay")).to_be_visible()
    await expect(page.locator("#modal-linkedin-link")).to_be_hidden()
    await expect(page.locator("#modal-proof-btn")).to_be_hidden()
    await page.keyboard.press("Escape")
    await expect(page.locator("#job-modal-overlay")).to_be_hidden()
    assert not errors


@pytest.mark.asyncio
async def test_featured_job_details_and_platform_filter(dashboard):
    page, errors = dashboard
    await page.locator(".btn-featured-view").click()
    await expect(page.locator("#job-modal-overlay")).to_be_visible()
    await expect(page.locator("#modal-job-title")).to_have_text("Python Developer")
    await page.keyboard.press("Escape")
    await page.locator("#mission-featured .btn-filter-platform").click()
    await expect(page.locator("#view-apply-portals")).to_be_visible()
    await expect(page.locator("#portal-platform-select")).to_have_value("Greenhouse")
    assert not errors


@pytest.mark.asyncio
async def test_failed_pack_approval_restores_saved_state(dashboard):
    page, errors = dashboard
    await page.route("**/api/application/approve", lambda route: route.fulfill(
        status=500, body=json.dumps({"error": "Could not save approval"}),
        content_type="application/json"))
    await page.locator('[data-view="discovery"]').click()
    await page.locator(".btn-evaluate").first.click()
    await page.locator("#btn-prepare-pack").click()
    approval = page.locator("#pack-approval-check")
    await approval.check()
    await expect(page.locator(".toast-error")).to_contain_text("Could not save approval")
    await expect(approval).not_to_be_checked()
    await expect(approval).to_be_enabled()
    assert not errors


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger, overlay, first", [
    ("#btn-search-chrome", "#search-modal-overlay", "#search-modal-close-btn"),
    (".btn-featured-view", "#job-modal-overlay", "#modal-close-btn"),
])
async def test_modal_keeps_keyboard_focus_and_restores_trigger(dashboard, trigger, overlay, first):
    page, errors = dashboard
    await page.locator(trigger).click()
    await expect(page.locator(overlay)).to_be_visible()
    await page.locator(first).focus()
    await page.keyboard.press("Shift+Tab")
    assert await page.locator(overlay).evaluate("el => el.contains(document.activeElement)")
    await page.keyboard.press("Tab")
    await expect(page.locator(first)).to_be_focused()
    await page.keyboard.press("Escape")
    await expect(page.locator(overlay)).to_be_hidden()
    await expect(page.locator(trigger)).to_be_focused()
    assert not errors


@pytest.mark.asyncio
@pytest.mark.parametrize("experience", ["5", ""])
async def test_search_preserves_canonical_screening_answers(dashboard, experience):
    page, errors = dashboard
    await page.route("**/api/config", lambda route: route.fulfill(json={"apply": {
        "answers": {"years_of_experience": experience, "sponsorship_required": "Yes"},
    }}))
    await page.locator("#btn-search-chrome").click()
    await expect(page.locator("#launch-years-exp")).to_have_value(experience)
    await expect(page.locator("#launch-sponsorship")).to_have_value("true")
    await page.fill("#search-modal-location", "Pune")
    async with page.expect_request("**/api/search/live") as pending:
        await page.locator("#search-modal-submit-btn").click()
    answers = (await pending.value).post_data_json["answers"]
    assert answers["years_of_experience"] == experience
    assert answers["sponsorship_required"] == "Yes"
    assert "years_experience" not in answers
    assert "visa_sponsorship" not in answers
    assert not errors


@pytest.mark.asyncio
async def test_nested_proof_closes_before_details_and_restores_focus(dashboard):
    page, errors = dashboard
    await page.route("**/api/apply-portals?*", lambda route: route.fulfill(json={
        "jobs": [{**JOB, "proof_screenshot": "test-proof.png"}], "grand_total": 1,
    }))
    await page.reload()
    await page.locator(".btn-featured-view").click()
    await page.locator("#modal-proof-btn").click()
    await expect(page.locator("#proof-modal-close-btn")).to_be_focused()
    await page.keyboard.press("Escape")
    await expect(page.locator("#proof-modal-overlay")).to_be_hidden()
    await expect(page.locator("#job-modal-overlay")).to_be_visible()
    await expect(page.locator("#modal-proof-btn")).to_be_focused()
    await page.keyboard.press("Escape")
    await expect(page.locator(".btn-featured-view")).to_be_focused()
    await page.locator('[data-view="discovery"]').click()
    await expect(page.locator("#view-discovery")).to_be_visible()
    assert not errors


@pytest.mark.asyncio
async def test_all_views_boot_without_script_errors(dashboard):
    page, errors = dashboard
    for width in (1440, 375):
        await page.set_viewport_size({"width": width, "height": 900})
        for view in ("mission", "discovery", "matching", "packs", "apply-portals",
                     "applications", "profile", "settings"):
            if width == 375 and await page.locator("#btn-menu").is_visible():
                await page.locator("#btn-menu").click()
            await page.locator(f'[data-view="{view}"]').click()
            await expect(page.locator(f"#view-{view}")).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert await page.locator("#view-scroll").evaluate(
                "el => el.scrollWidth <= el.clientWidth"
            ), (view, width)
            search_bounds = await page.locator("#btn-search-chrome").bounding_box()
            assert search_bounds["x"] + search_bounds["width"] <= width
            if artifact_dir := os.environ.get("AUTOBOT_UI_ARTIFACTS_DIR"):
                Path(artifact_dir).mkdir(parents=True, exist_ok=True)
                await page.screenshot(path=str(Path(artifact_dir) / f"{view}-{width}.png"),
                                      animations="disabled")
    assert not errors


@pytest.mark.asyncio
async def test_studio_reduced_motion_and_discovery_navigation(dashboard):
    page, errors = dashboard
    await page.clock.install()
    await page.emulate_media(reduced_motion="reduce")
    await page.reload()
    await page.locator('button[data-scene="2"]').click()
    await expect(page.locator("#world-caption")).to_have_text("An application with your name on it.")
    await page.clock.fast_forward(8000)
    await expect(page.locator("#studio-world")).to_have_attribute("data-scene", "2")
    await page.locator("#gps-discover").click()
    await expect(page.locator("#view-discovery")).to_be_visible()
    assert not errors


@pytest.mark.asyncio
async def test_studio_chapters_loop_automatically(dashboard):
    page, errors = dashboard
    await page.clock.install()
    await page.reload()
    await expect(page.locator("#motion-toggle, .pause-flight, .tour-trigger svg")).to_have_count(0)
    await expect(page.locator("#studio-world").get_by_role(
        "button", name=re.compile(r"\b(play|pause)\b", re.IGNORECASE),
    )).to_have_count(0)
    await expect(page.locator(".has-instrument canvas.flight")).to_be_visible()
    await expect(page.locator("#studio-world")).to_have_attribute("data-scene", "0")
    for step in ("1", "2", "0", "1"):
        await page.clock.fast_forward(6600)
        await expect(page.locator("#studio-world")).to_have_attribute("data-scene", step)
    await page.locator(".stops button").first.focus()
    await page.keyboard.press("Tab")
    await page.clock.fast_forward(6600)
    await expect(page.locator("#studio-world")).to_have_attribute("data-scene", "1")
    if artifact_dir := os.environ.get("AUTOBOT_UI_ARTIFACTS_DIR"):
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(Path(artifact_dir) / "workflow-evaluate.png"), animations="disabled")
        await page.locator('button[data-scene="2"]').click()
        await page.screenshot(path=str(Path(artifact_dir) / "workflow-prepare.png"), animations="disabled")
    assert not errors


@pytest.mark.asyncio
async def test_immersive_brand_world_and_all_view_headers(dashboard):
    page, errors = dashboard
    await expect(page.locator("#studio-canvas")).to_have_count(1)
    await expect(page.locator("#mascot-walk")).to_have_attribute(
        "src", "/static/assets/mascot/crafture-mascot-transparent.webp")
    await expect(page.locator("#world-stage-title")).to_contain_text("Discover")
    await page.locator('button[data-scene="1"]').click()
    await expect(page.locator("#world-stage-title")).to_contain_text("Evaluate")
    for view in ("discovery", "matching", "packs", "apply-portals",
                 "applications", "profile", "settings"):
        await page.locator(f'[data-view="{view}"]').click()
        await expect(page.locator(f"#view-{view} .workspace-intro .intro-mascot")).to_have_count(1)
    assert not errors


@pytest.mark.asyncio
async def test_empty_workflow_chapters_offer_a_next_step(dashboard):
    page, errors = dashboard
    await page.locator('[data-view="matching"]').click()
    await page.locator("#matching-start-discovery").click()
    await expect(page.locator("#view-discovery")).to_be_visible()
    await page.locator('[data-view="packs"]').click()
    await page.locator("#packs-start-discovery").click()
    await expect(page.locator("#view-discovery")).to_be_visible()
    assert not errors


@pytest.mark.asyncio
async def test_walkthrough_and_waypoint_actions(dashboard):
    page, errors = dashboard
    await page.locator(".tour-trigger").click()
    await expect(page.locator("#tour-title")).to_have_text("Start with a role.")
    # A poster is expected when there is no usable WebGL context.
    if await page.locator(".instrument canvas").evaluate(
        """el => !matchMedia('(prefers-reduced-motion: reduce)').matches &&
            !navigator.connection?.saveData &&
            !!el.getContext('webgl2', {failIfMajorPerformanceCaveat: true})"""
    ):
        await expect(page.locator(".instrument.ready")).to_be_visible(timeout=25000)
    await page.locator("#next-step").click()
    await expect(page.locator("#tour-title")).to_have_text("Check the evidence.")
    await page.locator("#previous-step").click()
    await page.keyboard.press("Escape")
    await expect(page.locator(".tour-trigger")).to_be_focused()
    await page.locator('button[data-scene="1"]').click()
    await page.locator(".step-link").click()
    await expect(page.locator("#view-matching")).to_be_visible()
    await page.locator("#home-link").click()
    await page.locator(".tour-trigger").click()
    for _ in range(3):
        await page.locator("#next-step").click()
    await expect(page.locator("#view-discovery")).to_be_visible()
    assert not errors


@pytest.mark.asyncio
async def test_laptop_hero_motion_and_scroll_depth(dashboard):
    page, errors = dashboard
    await page.set_viewport_size({"width": 1366, "height": 768})
    canvas = page.locator(".has-instrument .flight")
    await expect(canvas).to_be_visible()
    steps = await page.locator(".basecamp").bounding_box()
    assert steps["y"] + steps["height"] <= 768
    first = await canvas.evaluate("c => c.toDataURL()")
    await page.wait_for_function(
        "first => document.querySelector('.flight').toDataURL() !== first",
        arg=first, polling=150, timeout=4000,
    )
    await page.locator("#view-scroll").evaluate("el => el.scrollTop = 200")
    await page.wait_for_function(
        "Number(document.querySelector('#studio-world').style.getPropertyValue('--travel')) > 0"
    )
    await page.emulate_media(reduced_motion="reduce")
    await page.wait_for_function(
        "document.querySelector('#studio-world').style.getPropertyValue('--travel') === '0'",
        timeout=4000,
    )
    frozen = await canvas.evaluate("c => c.toDataURL()")
    await page.wait_for_timeout(250)
    assert await canvas.evaluate("(c, frame) => c.toDataURL() === frame", frozen)
    await page.emulate_media(reduced_motion="no-preference")
    await page.wait_for_function(
        "Number(document.querySelector('#studio-world').style.getPropertyValue('--travel')) > 0",
        timeout=4000,
    )
    await page.wait_for_function(
        "frame => document.querySelector('.flight').toDataURL() !== frame",
        arg=frozen, polling=150, timeout=4000,
    )
    assert not errors


@pytest.mark.asyncio
async def test_discovery_safely_renders_employer_links_for_students(dashboard):
    page, errors = dashboard
    credentials = []
    page.on("request", lambda request: credentials.append(request.url)
            if "/api/discovery/credentials" in request.url else None)
    jobs = [
        {**JOB, "apply_url": 'https://example.org/" data-marker="extra'},
        {**JOB, "apply_url": "https://example.org/apply?a=1&b=2"},
    ]
    await page.route("**/api/auth/me", lambda route: route.fulfill(json={"is_admin": False}))
    await page.route("**/api/discovery/canonical-jobs?*", lambda route: route.fulfill(
        json={"jobs": jobs, "total": len(jobs), "stats": {}}))
    await page.reload()
    await page.locator('[data-view="discovery"]').click()
    links = page.locator("#canonical-live-feed a")
    await expect(links).to_have_count(2)
    await expect(links.first).to_have_attribute("href", "#")
    assert await links.first.get_attribute("data-marker") is None
    await expect(links.last).to_have_attribute("href", jobs[1]["apply_url"])
    await expect(page.locator("#btn-refresh-creds")).to_be_hidden()
    assert not credentials
    assert not errors
