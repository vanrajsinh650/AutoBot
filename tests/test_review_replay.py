"""Synthetic control shapes only. Never reconstruct the private applications."""

import json

import pytest
from playwright.async_api import async_playwright

from src.application import reviewed, worker
from src.storage.db import get_db_connection
from tests.test_reviewed_pipeline import seed


@pytest.mark.asyncio
async def test_local_read_only_replays(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    with get_db_connection() as db:
        job = reviewed.target(db, 1, "c:x")
    job["ats_provider"] = "greenhouse"
    city = '<label>Location (City)*<input id="candidate-location" role="combobox" required></label>'
    forms = {
        "A02": '<label>Proficiency<input name="rating" required></label><label>I acknowledge the privacy policy<input type="checkbox" name="agree" required></label>',
        "A03": city + '<label>Graduation year<input name="year" required></label>',
        "A15": city + '<label>Work authorization<input required name="permit"></label>',
        "A16": city + '<label>CGPA<input required name="grade"></label>',
        "A17": city,
    }
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        page = await browser.new_page()
        await page.route("**/*", lambda route: route.abort())

        def document(extra):
            return f'<form method="post"><label>Email<input type="email" name="mail" required></label><label>Resume<input name="cv" type="file" required></label>{extra}<button>Submit application</button></form>'

        for alias, extra in forms.items():
            await page.set_content(document(extra))
            fields, _, _ = await worker.inspect(page, job)
            assert not await page.locator("input").evaluate_all(
                "es=>es.some(e=>e.value && e.type!='checkbox')"
            )
            with get_db_connection() as db:
                db.execute(
                    """insert into application_queue(user_id,job_key,generation,version,target,state,answers,updated,form)
                    values(1,?,'g',1,?,'review','{}',1,?)""",
                    (
                        alias,
                        "https://example.invalid/" + alias,
                        json.dumps({"fields": fields, "review": alias}),
                    ),
                )
        snap = reviewed.queue_snapshot(1)
        assert snap["groups"][0]["count"] == 4
        group = snap["groups"][0]
        reviewed.queue_action(
            1,
            {
                "action": "reuse",
                "scope": group["scope"],
                "revision": group["revision"],
                "value": "Pune, India",
                "remember": True,
            },
        )
        assert (
            sum(
                any(f.get("value") == "Pune, India" for f in t["form"]["fields"])
                for t in reviewed.list_tasks(1)
            )
            == 4
        )
        assert not reviewed.list_tasks(2)
        assert (
            len(
                [
                    f
                    for t in reviewed.list_tasks(1)
                    for f in t["form"]["fields"]
                    if f.get("attestation") and not f["value"]
                ]
            )
            == 1
        )
        for alias, extra in {
            "A05": '<input disabled name="unknown">',
            "A09": "no form",
            "A10": '<input type="password">',
            "A11": '<input type="hidden" name="private">',
            "A12": '<label>Options<select name="list"><option>X</option><option>X</option></select></label>',
        }.items():
            await page.set_content(extra if alias == "A09" else document(extra))
            with pytest.raises(worker.Manual):
                await worker.inspect(page, job)
        for alias in ("A01", "A08", "A14"):
            await page.set_content(
                document("").replace(
                    "<form ", f'<form action="https://other.invalid/{alias}" '
                )
            )
            with pytest.raises(worker.Manual, match="destination"):
                await worker.inspect(page, job)
        for alias in ("A04", "A06", "A18"):
            await page.set_content(
                document(
                    f'<label>School<input role="combobox" name="{alias}" aria-autocomplete="list" aria-controls="schools"></label><div id="schools" role="listbox">Type to search</div>'
                )
            )
            fields, _, _ = await worker.inspect(page, job)
            assert fields[-1]["type"] == "search_single" and not fields[-1]["value"]
        await browser.close()


@pytest.mark.asyncio
async def test_crash_fence_rejects_stale_receipt(tmp_path, monkeypatch):
    from src.application import dispatch

    await seed(tmp_path, monkeypatch)
    reviewed.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    r = dict(reviewed.claim())
    reviewed.change(r, "review", form=json.dumps({"review": "test", "fields": []}))
    reviewed.queue_action(
        1,
        {
            "action": "approve",
            "items": [
                {"key": "c:x", "review": "test", "confirmed": True, "answers": []}
            ],
        },
    )
    r = dict(reviewed.claim(lane="sender"))
    reviewed.change(r, "sending")
    dispatch.reserve(r)
    with get_db_connection() as db:
        db.execute("update application_queue set updated=1")
    assert not reviewed.claim(lane="sender")
    assert reviewed.list_tasks(1)[0]["state"] == "uncertain"
    with pytest.raises(ValueError):
        reviewed.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    with pytest.raises(ValueError):
        reviewed.change(r, "submitted", receipt="stale")
    assert not reviewed.claim(lane="sender")


@pytest.mark.asyncio
async def test_native_checkbox_group_and_no_extra_payload(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    with get_db_connection() as db:
        job = reviewed.target(db, 1, "c:x")
    html = """<form method="post" enctype="multipart/form-data">
      <label>Email<input type="email" required name="email"></label>
      <label>Resume<input type="file" required name="resume"></label>
      <fieldset><legend>Skills</legend>
      <label>SQL<input type="checkbox" name="skills" value="sql"></label>
      <label>Python<input type="checkbox" name="skills" value="py"></label></fieldset>
      <p>Review privacy terms.</p><button>Submit application</button></form>"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        page = await browser.new_page()
        await page.route(
            "**/*", lambda route: route.fulfill(content_type="text/html", body=html)
        )
        await page.goto(job["apply_url"])
        fields, _, _ = await worker.inspect(page, job)
        assert len(fields) == 4 and fields[0]["notice"] == "Review privacy terms."
        assert fields[-1]["label"] == "Skills — Python"
        task = {
            "form": json.dumps({"fields": fields}),
            "answers": json.dumps(["ada@example.org", "cv.txt", "Yes", "Yes"]),
        }
        events = []
        orig_inspect = worker.inspect

        async def tracked_inspect(*args, **kwargs):
            events.append(("inspect", list(events)))
            return await orig_inspect(*args, **kwargs)

        monkeypatch.setattr(worker, "inspect", tracked_inspect)
        _, expected = await worker.fill_and_check(
            page, job, task, on_start_filling=lambda: events.append(("start_filling",))
        )
        # First inspect (read-only) must run BEFORE start_filling; re-inspect runs AFTER.
        assert events[0][0] == "inspect" and events[1][0] == "start_filling" and events[2][0] == "inspect"
        assert expected["skills"] == ["sql", "py"]
        assert worker._structural_fields(
            [{"label": "Phone", "constraints": [None, None, None, None, "255", None, None]}]
        ) == worker._structural_fields(
            [{"label": "Phone", "constraints": [None, None, None, None, "255", None, "off"]}]
        )
        body = (
            b'--b\r\nContent-Disposition: form-data; name="skills"\r\n\r\nsql\r\n'
            b'--b\r\nContent-Disposition: form-data; name="skills"\r\n\r\npy\r\n--b--\r\n'
        )
        assert worker.matches_payload(
            "multipart/form-data; boundary=b", body, {"skills": ["sql", "py"]}
        )
        assert not worker.matches_payload(
            "multipart/form-data; boundary=b", body, {"skills": ["sql"]}
        )
        await browser.close()


@pytest.mark.parametrize(
    ("provider", "url", "posting"),
    [
        ("teamtailor", "https://example.teamtailor.com/jobs/123-test", "123"),
        ("breezy", "https://example.breezy.hr/p/aaaaaaaaaaaa-foo", "aaaaaaaaaaaa"),
        ("jazzhr", "https://example.applytojob.com/apply/ABC123/Engineer", "ABC123"),
        ("recruitee", "https://example.recruitee.com/o/engineer/c/new", "engineer"),
    ],
)
def test_handoff_identity(provider, url, posting):
    from src.application.providers import ADAPTERS

    job = {
        "apply_url": reviewed.application_url(provider, url),
        "ats_tenant": "example",
        "ats_job_id": posting,
    }
    assert ADAPTERS[provider].identify(job)
    assert not ADAPTERS[provider].identify({**job, "ats_job_id": "different"})
    with pytest.raises(ValueError):
        ADAPTERS[provider].before_send()


@pytest.mark.asyncio
async def test_catalog_counts_are_on_demand(tmp_path, monkeypatch):
    from src.application.capacity import supply

    await seed(tmp_path, monkeypatch)
    assert supply(1)["forms"] == 1
    assert supply(2)["forms"] == 0
    assert "forms" not in reviewed.queue_snapshot(1)["report"]


def test_migration_preserves_old_lock_and_receipt():
    from src.storage.migrations import CURRENT_SCHEMA_VERSION, run_migrations

    with get_db_connection() as db:
        db.execute("delete from schema_migrations where version=?", (CURRENT_SCHEMA_VERSION,))
        db.execute("drop table dispatch_attempts")
        db.execute("drop table review_memory")
        db.execute("drop index idx_review_sampling")
        db.execute("alter table application_queue drop column provider")
        for key, state, proof in (
            ("first", "uncertain", ""),
            ("second", "submitted", "fixture proof"),
        ):
            db.execute(
                """insert into application_queue(user_id,job_key,generation,version,target,state,receipt,answers,updated)
            values(1,?,'old',1,?,?,?,'{}',1)""",
                (key, "https://example.invalid/" + key, state, proof),
            )
        run_migrations(db)
        run_migrations(db)
        assert [
            tuple(r)
            for r in db.execute(
                "select state,receipt,provider from application_queue order by id"
            )
        ] == [("uncertain", "", ""), ("submitted", "fixture proof", "")]
        assert not db.execute("pragma foreign_key_check").fetchall()
    assert not reviewed.claim(lane="sender")


@pytest.mark.asyncio
async def test_verification_and_blocker_distinction(tmp_path, monkeypatch):
    """Distinguish passive security scripts from interactive CAPTCHA, employer blocks, and Pinpoint forms."""
    await seed(tmp_path, monkeypatch)
    from src.application.reviewed import list_tasks, queue_action
    from src.application.worker import work_once

    # 1. Passive security script reference alone on an ordinary POST form must NOT false-positive as CAPTCHA.
    passive_html = """<form method="POST" enctype="multipart/form-data">
      <label>Email<input name="contact" required type="email"></label>
      <label>Resume<input name="cv" required type="file"></label>
      <script src="https://www.recaptcha.net/recaptcha/enterprise.js?render=test"></script>
      <button>Submit application</button></form>"""

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        original = browser.new_context

        async def context_passive(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    content_type="text/html",
                    body="<h1>Application submitted!</h1><p>Confirmation ID: PASSIVE99</p>",
                )
                if (route.request.method == "POST" and "jobs.lever.co" in route.request.url)
                else (
                    route.fulfill(content_type="text/html", body=passive_html)
                    if "jobs.lever.co" in route.request.url
                    else route.fallback()
                ),
            )
            return ctx

        monkeypatch.setattr(browser, "new_context", context_passive)
        queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
        assert await work_once(browser)
        item = list_tasks(1)[0]
        assert item["state"] == "review"
        queue_action(
            1,
            {
                "action": "approve",
                "items": [
                    {
                        "key": "c:x",
                        "review": item["form"]["review"],
                        "answers": ["ada@example.org", "cv.txt"],
                        "confirmed": True,
                    }
                ],
            },
        )
        assert await work_once(browser)
        result = list_tasks(1)[0]
        assert result["state"] == "submitted"
        assert "PASSIVE99" in result["receipt"]
        await browser.close()

    # 2. HTTP 403 explicit block must classify cleanly as employer_blocked.
@pytest.mark.asyncio
async def test_employer_403_and_pinpoint_support(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    from src.application.reviewed import list_tasks, queue_action
    from src.application.worker import work_once

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        original = browser.new_context

        async def context_403(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route(
                "**/*",
                lambda route: route.fulfill(status=403, content_type="text/html", body="<h1>Access Denied</h1>")
                if "jobs.lever.co" in route.request.url
                else route.fallback(),
            )
            return ctx

        monkeypatch.setattr(browser, "new_context", context_403)
        queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
        assert await work_once(browser)
        result = list_tasks(1)[0]
        assert result["state"] == "manual"
        assert result["reason"] == "employer_blocked"
        await browser.close()

    # 3. Pinpoint form with static hidden metadata + Rails checkbox "0" prefix submits cleanly.
    from src.application.providers import ADAPTERS
    from src.application.worker import matches_payload

    assert ADAPTERS["pinpoint"].identify(
        {
            "apply_url": "https://davies.pinpointhq.com/en/postings/6466874d-276b-4cdb-91dc-899da7b7aed2/applications/new",
            "ats_tenant": "davies",
            "ats_job_id": "114598",
        }
    )
    assert ADAPTERS["pinpoint"].submission_supported is True
    assert matches_payload(
        "multipart/form-data; boundary=b",
        (
            b'--b\r\nContent-Disposition: form-data; name="application[process_information]"\r\n\r\n0\r\n'
            b'--b\r\nContent-Disposition: form-data; name="application[process_information]"\r\n\r\n1\r\n--b--\r\n'
        ),
        {"application[process_information]": ["0", "1"]},
    )
