import json
from unittest.mock import MagicMock, patch

import pytest
from aiohttp.test_utils import make_mocked_request

from src.browser import freehire_ats_resolver as boards
from src.storage.db import get_db_connection, save_scraped_job
from src.web.routes import open_job_form_handler, resolve_apply_url_handler

SOURCE = "https://www.linkedin.com/jobs/view/1234567890"
FORM = "https://jobs.lever.co/acme/abc-123/apply"


def save(url, **options):
    save_scraped_job(
        "Python Developer",
        "Acme",
        "Pune",
        "Python development",
        url,
        job_id="linkedin_1234567890",
        match_score=0.8,
        **options,
    )


def request():
    return make_mocked_request("GET", "/", match_info={"id": "linkedin_1234567890"})


def test_rescrape_keeps_form():
    save(FORM)
    save(SOURCE)
    with get_db_connection() as conn:
        assert conn.execute("SELECT application_url FROM jobs").fetchone()[0] == FORM
        assert conn.execute("SELECT url FROM applications").fetchone()[0] == FORM


@pytest.mark.asyncio
async def test_unresolved_has_no_login_redirect(monkeypatch):
    save(SOURCE)
    monkeypatch.setattr(boards, "resolve_freehire_ats_url", lambda *a, **k: None)
    with patch(
        "src.browser.company_careers_resolver.resolve_company_direct_apply_url",
        return_value=SOURCE,
    ):
        result = json.loads((await resolve_apply_url_handler(request())).text)
        assert result["resolved"] is False and result["apply_url"] is None
        response = await open_job_form_handler(request())
        assert response.status == 404 and "Location" not in response.headers


@patch("urllib.request.urlopen")
def test_board_requires_unique_full_title_and_prefers_form(open_url):
    resp = MagicMock()
    open_url.return_value.__enter__.return_value = resp
    job = {"text": "Python Developer", "hostedUrl": FORM[:-6], "applyUrl": FORM}
    for other in ["Python Developer Lead", "Python Developer"]:
        resp.read.return_value = json.dumps(
            [dict(job, text=other, applyUrl=FORM + "-other"), job]
        ).encode()
        assert boards.lookup_lever_api("acme", "Python Developer") == (
            FORM if other.endswith("Lead") else None
        )


def test_guest_apply_button_and_recommended_easy_apply_card():
    from src.browser.linkedin_apply_extractor import extract_company_apply_url_from_html

    page = f'<aside>Easy Apply</aside><a data-tracking-control-name="public_jobs_apply-link-offsite" href="{FORM}">Apply</a>'
    assert extract_company_apply_url_from_html(page) == FORM


@pytest.mark.asyncio
async def test_resolved_board_link_is_saved_and_reused(monkeypatch):
    save(SOURCE)
    with patch.object(boards, "resolve_freehire_ats_url", return_value=FORM) as lookup:
        for _ in range(2):
            data = json.loads((await resolve_apply_url_handler(request())).text)
            assert data["apply_url"] == FORM and data["resolved"]
        assert lookup.call_count == 1


@patch("urllib.request.urlopen")
def test_same_title_in_two_cities(open_url):
    jobs = [
        {
            "text": "Python Developer",
            "categories": {"location": city},
            "applyUrl": FORM + city,
        }
        for city in ("Pune", "Mumbai")
    ]
    open_url.return_value.__enter__.return_value.read.return_value = json.dumps(
        jobs
    ).encode()
    assert (
        boards.lookup_lever_api("acme", "Python Developer", location="Pune, India")
        == FORM + "Pune"
    )
    assert boards.lookup_lever_api("acme", "Python Developer", location="Delhi") is None


@pytest.mark.asyncio
async def test_guest_chromium_public_apply():
    from playwright.async_api import async_playwright

    from src.browser.linkedin_apply_extractor import inspect_page_apply_nature

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            await context.route("**/*", lambda route: route.abort())
            page = await context.new_page()
            await page.set_content(
                '<main class="top-card-layout"><button class="top-card-layout__cta--primary" '
                'data-tracking-control-name="public_jobs_apply-link-offsite">Apply</button>'
                f'<a class="apply-button" href="{FORM}">Apply</a></main>'
            )
            assert await inspect_page_apply_nature(page) == (FORM, False)
            assert not await context.cookies()
        finally:
            await browser.close()
