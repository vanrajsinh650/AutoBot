"""Offline queue acceptance test. Set AUTOBOT_TEST_FULL_DAY=1 for 150 synthetic forms."""

import os

import pytest
from playwright.async_api import async_playwright

from src.application.reviewed import BATCH_SIZE, queue_action, queue_snapshot
from src.application.worker import work_once
from src.storage.db import get_db_connection
from tests.test_reviewed_pipeline import FORM, seed


@pytest.mark.asyncio
async def test_authorized_batches_reach_verified_history(monkeypatch, tmp_path):
    count = 150 if os.getenv("AUTOBOT_TEST_FULL_DAY") == "1" else 2
    monkeypatch.setenv("AUTOBOT_HEADFUL", "0")
    monkeypatch.setattr("src.application.worker.send_receipt", lambda *_: None)
    urls = {
        f"https://jobs.lever.co/example/{n:032x}/apply"
        if n % 2
        else f"https://jobs.eu.lever.co/example/{n:032x}/apply": n
        for n in range(count)
    }
    with get_db_connection() as db:
        db.executemany(
            """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
            application_status,discovered_at,updated_at) VALUES(?,'Software Engineer','lever','example',
            'Python SQL',?,'FORM_VERIFIED','today','today')""",
            [(str(n), url) for url, n in urls.items()],
        )
    await seed(tmp_path, monkeypatch)
    for start in range(0, count, BATCH_SIZE):
        items = [
            {"key": f"c:{n}"} for n in range(start, min(start + BATCH_SIZE, count))
        ]
        previews = queue_action(1, {"action": "preview", "items": items})
        approved = [
            {"key": p["key"], "revision": p["revision"], "confirmed": True}
            for p in previews
        ]
        queue_action(1, {"action": "automatic", "items": approved})
    assert queue_snapshot(1)["progress"]["pending"] == count
    sent = []
    html = FORM.split("<label>City")[0] + "<button>Submit application</button></form>"

    async def intercept(route):
        req = route.request
        if req.url not in urls:
            return await route.abort()
        body = html
        if req.method == "POST":
            sent.append(urls[req.url])
            body = (
                f"<h1>Application submitted!</h1><p>Receipt ID: FIXTURE{sent[-1]}</p>"
            )
        await route.fulfill(content_type="text/html", body=body)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        original = browser.new_context

        async def context(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route("**/*", intercept)
            return ctx

        monkeypatch.setattr(browser, "new_context", context)
        for _ in range(count * 2):
            if not await work_once(browser, parallel_inspection=True):
                break
        await browser.close()
    summary = queue_snapshot(1)
    assert sorted(sent) == list(range(count)), summary["tasks"][:2]
    assert summary["progress"]["verified"] == count
    assert summary["progress"]["pending"] == 0
    assert len(summary["tasks"]) == min(100, count)
    with get_db_connection() as db:
        assert (
            db.execute(
                "SELECT count(DISTINCT job_id) FROM applications WHERE user_id=1 AND status='submitted'"
            ).fetchone()[0]
            == count
        )
