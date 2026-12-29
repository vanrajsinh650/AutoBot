"""Isolated end-to-end tests. All ATS traffic is intercepted inside Chromium."""

from io import BytesIO
from zipfile import ZipFile

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from playwright.async_api import async_playwright

from src.application.reviewed import claim, list_tasks, queue_action
from src.application.worker import work_once
from src.matching.pipeline import claim_search, process_search, store_resume
from src.storage.db import get_apply_portals, get_db_connection, save_job_preferences
from src.web.server import create_app

URL = "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply"
TXT = "Ada Student\nada@example.org\nSkills\nPython, SQL, FastAPI and Linux"
FORM = """<form method="POST" enctype="multipart/form-data">
<label>Email<input name="contact" required type="email"></label>
<label>Resume<input name="cv" required type="file"></label>
<label>City<select name="city" required><option value="">Select</option><option>Pune</option></select></label>
<fieldset><legend>Available immediately?</legend>
<label>Yes<input name="now" required type="radio" value="yes"></label>
<label>No<input name="now" type="radio" value="no"></label></fieldset>
<button>Submit application</button></form>"""


async def seed(tmp_path, monkeypatch):
    async def discover(_engine):
        with get_db_connection() as db:
            db.execute(
                """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
                       application_status,discovered_at,updated_at) VALUES('x','Software Engineer','lever','fixture',
                       'Python SQL',?,'FORM_VERIFIED','today','today')""",
                (URL,),
            )
        return []

    monkeypatch.setattr(
        "src.matching.pipeline.JobDiscoveryEngine.discover_jobs", discover
    )
    save_job_preferences(1, {"min_fit_threshold": 0})
    path = tmp_path / "cv.txt"
    path.write_text(TXT)
    store_resume(1, path, path.name)
    await process_search(claim_search())


@pytest.mark.asyncio
async def test_profile_to_matches(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    data = get_apply_portals(1, min_match_score=0)
    assert data["pipeline"]["state"] == "ready"
    assert data["jobs"][0]["can_queue"]
    assert data["jobs"][0]["match_score"] > 0
    assert data["jobs"][0]["id"] == "c:x"
    with get_db_connection() as db:
        db.execute("UPDATE canonical_jobs SET job_status='CLOSED'")
    assert not get_apply_portals(1)["jobs"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["receipt", "ambiguous", "challenge", "changed", "validation"]
)
async def test_worker(tmp_path, monkeypatch, case):
    await seed(tmp_path, monkeypatch)
    calls = []
    html = FORM
    if case == "challenge":
        html += '<div class="cf-turnstile">Verify you are human</div>'

    async def mock(route):
        if route.request.method == "POST":
            calls.append(route.request.post_data_buffer)
            body = "<h1>Application submitted!</h1>"
            if case != "ambiguous":
                body += "<p>Confirmation ID: ABC12345</p>"
            if case == "validation":
                body += "<p class='error'>Please correct your email</p>"
            await route.fulfill(content_type="text/html", body=body)
        else:
            await route.fulfill(content_type="text/html", body=html)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        original = browser.new_context

        async def context(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route("**/*", mock)
            return ctx

        monkeypatch.setattr(browser, "new_context", context)
        queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
        assert await work_once(browser)
        item = list_tasks(1)[0]
        assert not calls
        if case == "challenge":
            assert item["state"] == "manual"
            return
        assert item["state"] == "review", item
        answer = {
            "key": "c:x",
            "review": item["form"]["review"],
            "answers": ["ada@example.org", "cv.txt", "Pune", "No"],
        }
        with pytest.raises(ValueError):
            queue_action(1, {"action": "approve", "items": [answer]})
        answer["confirmed"] = True
        queue_action(1, {"action": "approve", "items": [answer]})
        if case == "changed":
            html = FORM.replace("City", "New question")
        assert await work_once(browser)
        result = list_tasks(1)[0]
        assert not claim()
        assert len(calls) == (0 if case == "changed" else 1), result
        with get_db_connection() as db:
            app = db.execute("SELECT * FROM applications WHERE user_id=1").fetchone()
        if case == "receipt":
            assert result["state"] == "submitted", result
            assert app["proof_screenshot"] == result["after_png"]
            assert (
                b"ada@example.org" in calls[0]
                and b"Pune" in calls[0]
                and b"cv.txt" in calls[0]
            )
            assert result["before_png"] and "ABC12345" in result["receipt"]
            async with TestClient(TestServer(create_app())) as client:
                from src.storage.auth import create_session
                owner = {"Authorization": "Bearer " + create_session(1, "default@autobot.local")}
                assert (
                    await client.get("/api/proofs/" + result["after_png"], headers=owner)
                ).status == 200
                reg = await client.post(
                    "/api/auth/register",
                    json={
                        "email": "another@example.org",
                        "password": "UniquePassword#777",
                    },
                )
                headers = {"Authorization": "Bearer " + (await reg.json())["token"]}
                assert (
                    await client.get(
                        "/api/proofs/" + result["after_png"], headers=headers
                    )
                ).status == 404
        else:
            assert not app
            assert result["state"] == ("manual" if case == "changed" else "uncertain")
        await browser.close()


@pytest.mark.asyncio
async def test_upload_docx_and_session(monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    async with TestClient(TestServer(create_app())) as client:
        response = await client.post(
            "/api/auth/register",
            json={
                "email": "student@example.org",
                "password": "UniquePassword#777",
                "browser": True,
            },
        )
        assert response.status == 200
        assert "token" not in await response.json()
        assert response.cookies["auth_token"]["httponly"]
        headers = {"Cookie": "auth_token=" + response.cookies["auth_token"].value}
        buf = BytesIO()
        with ZipFile(buf, "w") as z:
            z.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
                + TXT
                + "</w:t></w:r></w:p></w:body></w:document>",
            )
        form = FormData()
        form.add_field("file", buf.getvalue(), filename="cv.docx")
        response = await client.post("/api/upload", data=form, headers=headers)
        data = await response.json()
        assert data["pipeline"] == "queued", data
        assert "python" in str(data["structured_data"]["technical_skills"]).lower()
        assert (
            await client.get("/api/applications/reviewed", headers=headers)
        ).status == 200
        assert (
            await client.put(
                "/api/candidate/preferences",
                json={"min_fit_threshold": 0},
                headers=headers,
            )
        ).status == 200
        assert (await (await client.get("/api/apply-portals", headers=headers)).json())[
            "configured_threshold"
        ] == 0


@pytest.mark.asyncio
async def test_dashboard_authenticated_review(monkeypatch, tmp_path):
    """Real dashboard, real API, synthetic public job. Stop before worker submission."""
    from playwright.async_api import expect

    from src.application.reviewed import change

    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    async with TestServer(create_app()) as server, async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        await page.route("https://**", lambda route: route.abort())
        await page.goto(str(server.make_url("/")))
        await page.fill("#account-email", "student@example.org")
        await page.fill("#account-password", "UniquePassword#777")
        async with page.expect_navigation():
            await page.click("#account-form button[value=register]")
        await expect(page.locator("#account-dialog")).to_be_hidden()
        with get_db_connection() as conn:
            uid = conn.execute(
                "SELECT id FROM users WHERE email='student@example.org'"
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
                application_status,discovered_at,updated_at) VALUES('y','Software Engineer','lever','fixture',
                'Python SQL',?,'FORM_VERIFIED','today','today')""",
                (URL,),
            )
        path = tmp_path / "cv.txt"
        path.write_text(TXT)
        save_job_preferences(uid, {"min_fit_threshold": 0})
        store_resume(uid, path, path.name)

        async def empty(_engine):
            return []

        monkeypatch.setattr(
            "src.matching.pipeline.JobDiscoveryEngine.discover_jobs", empty
        )
        await process_search(claim_search())
        await page.click("#nav-apply-portals")
        await expect(page.locator(".inspect-one")).to_be_visible()
        await expect(page.locator("#daily-summary")).to_contain_text("0 of 150 verified today")
        await page.click("#select-eligible")
        await expect(page.locator("#portals-selected-counter")).to_have_text("1 selected")
        await page.click("#auto-selected")
        await expect(page.locator("#auto-contact")).to_contain_text("cv.txt")
        await expect(page.locator("#auto-roles")).to_contain_text("Software Engineer")
        await page.click("#auto-cancel")
        assert not list_tasks(uid)
        async with page.expect_response(
            lambda r: r.url.endswith("reviewed") and r.request.method == "POST"
        ):
            await page.click(".inspect-one")
        task = dict(claim())
        import json

        change(
            task,
            "review",
            form=json.dumps(
                {
                    "review": "token",
                    "fields": [
                        {
                            "label": "Email",
                            "value": "ada@example.org",
                            "type": "email",
                            "options": [],
                            "required": True,
                        }
                    ],
                }
            ),
        )
        await page.click("#refresh-reviews")
        await page.click("#review-rows summary")
        await expect(page.locator("[data-answer]")).to_have_value("ada@example.org")
        await page.check(".review-confirm input")
        await page.click("#send-reviewed")
        await expect(page.locator("#review-rows summary")).to_contain_text("approved")
        assert list_tasks(uid)[0]["state"] == "approved"
        from src.application.email_code import pending_code

        filling = dict(claim())
        change(filling, "sending")
        with pending_code(uid, filling["job_key"]) as future:
            change(filling, "waiting_email_code")
            await page.click("#refresh-reviews")
            code = page.locator("#review-rows input[pattern]")
            await code.fill("Abcd1234")
            await page.click("#refresh-reviews")
            await expect(code).to_have_value("Abcd1234")
            async with page.expect_response(
                lambda r: r.url.endswith("/email-code")
            ) as response:
                await page.get_by_role("button", name="Verify application").click()
            assert (await response.value).status == 202
            assert future.result() == "Abcd1234"
            await expect(code).to_have_count(0)
        for width in [360, 768, 1280]:
            await page.set_viewport_size({"width": width, "height": 900})
            assert await page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth"
            )
        assert not errors
        await browser.close()


@pytest.mark.asyncio
async def test_upload_and_bounded_matching_across_pages(monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
    from src.api.free_ats.service import query_free_ats_jobs
    from src.discovery.sources.manifest import load_source_manifest

    async def discover(_engine):
        return []

    monkeypatch.setattr(
        "src.matching.pipeline.JobDiscoveryEngine.discover_jobs", discover
    )
    async with TestClient(TestServer(create_app())) as client:
        with get_db_connection() as db:
            assert set(load_source_manifest()) <= {
                r[0] for r in db.execute("SELECT source_id FROM source_registry")
            }
            db.executemany(
                """INSERT INTO canonical_jobs(job_id,title,ats_provider,description,apply_url,application_status,discovered_at,updated_at)
               VALUES(?, 'Software Engineer', ?, 'Python SQL', ?, 'FORM_VERIFIED', 'today', 'today')""",
                [
                    (str(i), "greenhouse" if i < 240 else "lever", URL)
                    for i in range(270)
                ],
            )
            db.execute("""INSERT INTO jobs(stable_id,title,company,source_name,description,fingerprint,created_at)
                       VALUES('legacy','Engineer','Test','Manual','SQL','f','today')""")
        versions = []
        for endpoint in ["/api/upload", "/api/v1/profile/resume"]:
            form = FormData()
            form.add_field("file", TXT.encode(), filename="cv.txt")
            data = await (await client.post(endpoint, data=form)).json()
            assert data["pipeline"] == "queued"
            versions.append(data["path"])
        assert versions[0] != versions[1]
        run = claim_search()
        assert run["discover"] == 1
        await process_search(run)
        with get_db_connection() as db:
            assert (
                db.execute("SELECT sum(is_active) FROM resume_versions").fetchone()[0]
                == 1
            )
            assert db.execute("SELECT count(*) FROM job_matches").fetchone()[0] == 271
        data = query_free_ats_jobs(
            user_id=1,
            providers=["lever"],
            min_score=0.01,
            limit=12,
            offset=24,
            freshness="all",
        )
        assert data["total"] == 30
        assert len(data["jobs"]) == 6
        assert all(
            j["ats_provider"] == "lever" and j["match_score"] > 0 for j in data["jobs"]
        )
        assert (
            await client.get("/api/v1/applications/portals?min_score=NaN")
        ).status == 400
        assert (
            await client.post("/api/v1/notifications/test-email", json={})
        ).status == 409
        form = FormData()
        form.add_field("file", b"%PDF-1.5 test content", filename="bad.pdf")
        result = await (await client.post("/api/upload", data=form)).json()
        assert result["pipeline"] == "blocked"
        assert (await (await client.get("/api/profile")).json())["path"] == versions[-1]


@pytest.mark.asyncio
async def test_batch_atomicity_and_recovery(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        queue_action(
            1, {"action": "inspect", "items": [{"key": "c:x"}, {"key": "c:missing"}]}
        )
    assert list_tasks(1) == []
    queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    with get_db_connection() as db:
        db.execute("UPDATE application_queue SET state='sending',updated=0")
    assert claim() is None
    assert list_tasks(1)[0]["state"] == "uncertain"
    with pytest.raises(ValueError):
        queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})


@pytest.mark.asyncio
async def test_provider_filter_precedes_board_limit(monkeypatch):
    from src.api.free_ats.service import sync_free_ats
    from src.discovery.board_registry import BoardRegistry
    from src.discovery.registry import JobDiscoveryEngine

    BoardRegistry()
    with get_db_connection() as conn:
        conn.execute("UPDATE job_sources SET is_active=0")
        conn.executemany(
            """INSERT INTO job_sources(name,source_type,board_token_or_slug,is_active,created_at)
                           VALUES(?,?,?,1,'now')""",
            [
                (str(i), "lever" if i == 50 else "greenhouse", "fixture" + str(i))
                for i in range(51)
            ],
        )
    seen = []

    async def discover(_engine, sources, keywords):
        seen.extend(sources)
        return []

    monkeypatch.setattr(JobDiscoveryEngine, "discover_jobs", discover)
    await sync_free_ats(
        providers=["lever"],
        max_boards=1,
        include_fast_feeds=False,
        include_sweden=False,
    )
    assert [b.board_token_or_slug for b in seen] == ["fixture50"]


@pytest.mark.asyncio
async def test_student_cannot_modify_shared_sources_or_read_legacy_proof(monkeypatch):
    from src.browser.proof_audit import PROOF_DIR

    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    async with TestClient(TestServer(create_app())) as client:
        registration = await client.post(
            "/api/auth/register",
            json={"email": "private@example.org", "password": "UniquePassword#777"},
        )
        headers = {"Authorization": "Bearer " + (await registration.json())["token"]}
        for endpoint in [
            "/api/apply-portals/delete",
            "/api/v1/paid-apis/sync",
            "/api/v1/paid-apis/credentials",
        ]:
            assert (await client.post(endpoint, headers=headers, json={})).status == 403
        PROOF_DIR.mkdir(exist_ok=True, parents=True)
        (PROOF_DIR / "hidden.png").write_bytes(b"private proof")
        assert (
            await client.get("/api/proofs/hidden.png", headers=headers)
        ).status == 404
        assert (
            await client.get("/api/v1/applications/proofs/hidden.png", headers=headers)
        ).status == 404
        assert (
            await client.post("/api/applications/reviewed", headers=headers, json={})
        ).status == 409


@pytest.mark.asyncio
async def test_multiple_reviewed_roles_with_intercepted_forms(tmp_path, monkeypatch):
    """Exercise approval and receipt rules with native form fixtures, never external POSTs."""
    cases = {
        "greenhouse": (
            "https://job-boards.greenhouse.io/fixture/jobs/123",
            "Thank you for applying!",
        ),
        "ashby": (
            "https://jobs.ashbyhq.com/fixture/00000000-1111-2222-3333-444444444444/application",
            "Application submitted!",
        ),
        "personio": (
            "https://fixture.jobs.personio.de/job/123",
            "Your application has been submitted.",
        ),
        "smartrecruiters": (
            "https://jobs.smartrecruiters.com/Fixture/123-example",
            "Your application has been sent.",
        ),
    }
    signals = dict(cases.values())
    with get_db_connection() as db:
        db.executemany(
            """INSERT INTO canonical_jobs(job_id,title,ats_provider,ats_tenant,description,apply_url,
            application_status,discovered_at,updated_at) VALUES(?,'Software Engineer',?,'fixture','Python SQL',?,
            'FORM_VERIFIED','today','today')""",
            [(p, p, url) for p, (url, _) in cases.items()],
        )
    await seed(tmp_path, monkeypatch)
    sent = []

    async def intercept(route):
        req = route.request
        if req.url not in signals:
            await route.abort()
        elif req.method == "POST":
            sent.append(req.url)
            await route.fulfill(
                content_type="text/html",
                body=f"<h1>{signals[req.url]}</h1><p>Receipt ID: FIXTURE{len(sent)}</p>",
            )
        else:
            await route.fulfill(content_type="text/html", body=FORM)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        original = browser.new_context

        async def context(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route("**/*", intercept)
            return ctx

        monkeypatch.setattr(browser, "new_context", context)
        queue_action(
            1, {"action": "inspect", "items": [{"key": "c:" + p} for p in cases]}
        )
        monkeypatch.setenv("AUTOBOT_HEADFUL", "0")
        for _ in range(2):
            assert await work_once(browser, parallel_inspection=True)
        assert not sent
        tasks = list_tasks(1)
        assert all(t["state"] == "review" for t in tasks)
        items = [
            {
                "key": t["key"],
                "review": t["form"]["review"],
                "confirmed": True,
                "answers": ["ada@example.org", "cv.txt", "Pune", "No"],
            }
            for t in tasks
        ]
        with pytest.raises(ValueError):
            queue_action(
                1,
                {
                    "action": "approve",
                    "items": [*items[:-1], {**items[-1], "review": "stale"}],
                },
            )
        assert not claim()
        queue_action(1, {"action": "approve", "items": items})
        for _ in cases:
            assert await work_once(browser)
        assert sorted(sent) == sorted(signals)
        assert all(t["state"] == "submitted" and t["after_png"] for t in list_tasks(1))
        assert not await work_once(browser)
        await browser.close()


def test_public_job_routes():
    from src.application.reviewed import application_url

    host = "https://job-boards.greenhouse.io/fixtures/jobs/123"
    assert (
        application_url(
            "greenhouse", host.replace("job-boards.", "boards.") + "?gh_jid=123"
        )
        == host
    )
    assert application_url("greenhouse", host.replace("boards.", "boards.anz."))
    for suffix in [
        "?gh_jid=0123",
        "?gh_jid=456",
        "?gh_jid=123&redirect=x",
        "?gh_jid=123&gh_jid=123",
        "#x",
        "/other",
        "?",
    ]:
        assert not application_url("greenhouse", host + suffix)
    for domain in [
        "jobs.example.com",
        "boards.greenhouse.io.example.com",
        "fake@job-boards.greenhouse.io",
    ]:
        assert not application_url(
            "greenhouse", host.replace("job-boards.greenhouse.io", domain)
        )
    assert application_url(
        "workable", "https://apply.workable.com/fixture/j/A000111ABC/apply/"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "automatic",
        "screening",
        "email",
        "combo",
        "fetch",
        "hidden",
        "different_destination",
        "changed_payload",
    ],
)
async def test_automatic_authorization(tmp_path, monkeypatch, case):
    await seed(tmp_path, monkeypatch)
    monkeypatch.setenv("AUTOBOT_HEADFUL", "0")
    html = FORM.split("<label>City")[0] + "<button>Submit application</button></form>"
    if case == "screening":
        html = FORM
    elif case == "combo":
        html = html.replace(
            "<button>",
            """<label>City<input name="city" role="combobox" aria-expanded="false" aria-controls="cities" required
            onclick="this.setAttribute('aria-expanded','true');cities.hidden=false"
            onkeydown="if(event.key==='Escape'){this.setAttribute('aria-expanded','false');cities.hidden=true}"></label>
            <div role="listbox" id="cities" hidden>
             <div role="option" onclick="const c=document.querySelector('[name=city]');c.value='Pune';c.setAttribute('aria-expanded','false');cities.hidden=true">Pune</div>
            </div><button>""",
        )
    elif case == "hidden":
        html = html.replace(
            "<button>", '<input name="optin" type="hidden" value="yes"><button>'
        )
    elif case == "changed_payload":
        html += """<script>document.querySelector('form').addEventListener('submit',e=>{
        e.target.querySelector('[name=contact]').value='other@example.org';});</script>"""
    elif case == "different_destination":
        html = html.replace("<form ", '<form action="https://example.org/submit" ')
    elif case == "fetch":
        html = (
            html.replace("<form ", '<form action="' + URL + '/applications" ')
            + """
        <script>document.querySelector('form').onsubmit=async function(e) {
        e.preventDefault();const response=await fetch(this.action,{method:'POST',body:new FormData(this)});
        document.body.innerHTML=await response.text();}</script>"""
        )
    posts = []

    async def handle(route):
        request = route.request
        if request.method == "POST":
            posts.append(request.url)
            body = (
                "<p>Check your email for a verification code</p><input autocomplete=one-time-code>"
                if case == "email"
                else "<h1>Application submitted!</h1><p>Receipt ID: FIXTURE123</p>"
            )
            return await route.fulfill(content_type="text/html", body=body)
        if request.url != URL:
            return await route.abort()
        await route.fulfill(content_type="text/html", body=html)

    key = {"key": "c:x"}
    preview = queue_action(1, {"action": "preview", "items": [key]})[0]
    assert preview["email"] == "ada@example.org" and not list_tasks(1)
    consent = {**key, "confirmed": True, "revision": preview["revision"]}
    for bad in [{"confirmed": False}, {"revision": "expired"}]:
        with pytest.raises(ValueError):
            queue_action(1, {"action": "automatic", "items": [{**consent, **bad}]})
    queue_action(1, {"action": "automatic", "items": [consent]})
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        original = browser.new_context

        async def context(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route("**/*", handle)
            return ctx

        monkeypatch.setattr(browser, "new_context", context)
        assert await work_once(browser)
        task = list_tasks(1)[0]
        assert not posts
        if case in ("hidden", "different_destination"):
            assert task["state"] == "manual"
            return
        if case in ("screening", "combo"):
            assert task["state"] == "review", task
            if case == "screening":
                return
            queue_action(
                1,
                {
                    "action": "approve",
                    "items": [
                        {
                            **key,
                            "confirmed": True,
                            "review": task["form"]["review"],
                            "answers": ["ada@example.org", "cv.txt", "Pune"],
                        }
                    ],
                },
            )
        else:
            assert task["state"] == "approved", task
        assert await work_once(browser)
        result = list_tasks(1)[0]
        if case == "changed_payload":
            assert not posts and result["state"] == "manual", result
            assert "contents" in result["detail"]
            return
        assert posts == [URL + ("/applications" if case == "fetch" else "")], result
        assert result["state"] == ("uncertain" if case == "email" else "submitted"), (
            result
        )
        if case == "email":
            assert not result["after_png"] and "Email verification" in result["detail"]
        assert claim() is None
        await browser.close()


def test_outgoing_attachment_and_field_checks():
    import hashlib

    from src.application.worker import matches_payload

    content_type = "multipart/form-data; boundary=boundary"
    data = (
        b'--boundary\r\nContent-Disposition: form-data; name="city"\r\n\r\nPune\r\n'
        b'--boundary\r\nContent-Disposition: form-data; name="cv"; filename="resume.pdf"\r\n'
        b"Content-Type: application/pdf\r\n\r\nPDF-fixture\x00\xff\r\n--boundary--\r\n"
    )
    expected = {
        "city": "Pune",
        "cv": ("resume.pdf", hashlib.sha256(b"PDF-fixture\x00\xff").hexdigest()),
    }
    assert matches_payload(content_type, data, expected)
    assert not matches_payload(content_type, data.replace(b"Pune", b"Delhi"), expected)
    assert not matches_payload(
        content_type, data.replace(b"fixture", b"changed"), expected
    )
    assert not matches_payload(
        content_type, data.replace(b"resume.pdf", b"other.pdf"), expected
    )
    assert not matches_payload(content_type, data, {"city": "Pune"})
    assert not matches_payload(content_type, b"invalid", expected)
    assert not matches_payload("application/json", data, expected)


@pytest.mark.asyncio
async def test_waiting_verification_cannot_be_retried(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    inspect = {"action": "inspect", "items": [{"key": "c:x"}]}
    queue_action(1, inspect)
    with get_db_connection() as db:
        db.execute(
            "UPDATE application_queue SET state='waiting_email',updated=unixepoch()"
        )
    assert claim() is None
    assert list_tasks(1)[0]["state"] == "waiting_email"
    with pytest.raises(ValueError):
        queue_action(1, inspect)
    with get_db_connection() as db:
        db.execute("UPDATE application_queue SET updated=0")
    assert claim() is None
    assert list_tasks(1)[0]["state"] == "uncertain"
    with pytest.raises(ValueError):
        queue_action(1, inspect)


def test_greenhouse_embedded_board_identity():
    from src.application.reviewed import catalog_target

    custom = "https://careers.example.org/jobs?gh_jid=123"
    board = "https://boards.greenhouse.io/team"

    def resolve(source=custom, tenant="team", job="123", base=board):
        return catalog_target("greenhouse", source, tenant, job, base)

    assert (
        resolve() == "https://job-boards.greenhouse.io/embed/job_app?for=team&token=123"
    )
    assert not resolve(job="124")
    assert not resolve(tenant="other")
    assert not resolve(base=None)
    assert not resolve(base="https://evil.example/team")
    assert not resolve(source=custom + "&redirect=x")
    assert not resolve(source=custom.replace("https:", "http:"))
    assert not resolve(source=custom.replace("careers.", "user@careers."))


@pytest.mark.asyncio
async def test_application_code_api(monkeypatch):
    from src.application.email_code import challenge, pending_code

    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    url = "/api/v1/applications/email-code"
    async with TestClient(TestServer(create_app())) as client:
        assert (await client.post(url, json={})).status == 401
        response = await client.post(
            "/api/auth/register",
            json={"email": "owner@example.org", "password": "UniquePassword#777"},
        )
        headers = {"Authorization": "Bearer " + (await response.json())["token"]}
        with get_db_connection() as db:
            uid = db.execute(
                "SELECT id FROM users WHERE email='owner@example.org'"
            ).fetchone()[0]
        with pending_code(uid, "c:x") as future:
            token = challenge(uid, "c:x")
            assert not challenge(uid + 1, "c:x")
            body = {"key": "c:x", "challenge": token, "code": "A1B2c3D4"}
            with pending_code(uid + 1, "c:x"):
                other = {**body, "challenge": challenge(uid + 1, "c:x")}
                assert (
                    await client.post(url, headers=headers, json=other)
                ).status == 409
            assert (
                await client.post(url, json={**body, "code": "bad"}, headers=headers)
            ).status == 400
            assert not future.done()
            assert (
                await client.post(
                    url,
                    json=body,
                    headers={**headers, "Origin": "https://other.example"},
                )
            ).status == 403
            response = await client.post(url, json=body, headers=headers)
            assert response.status == 202
            assert await response.json() == {"accepted": True}
            assert future.result() == body["code"]
            assert (await client.post(url, json=body, headers=headers)).status == 409
        assert not challenge(uid, "c:x")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["paste", "timeout", "imap", "tampered", "smtp_failed"]
)
async def test_greenhouse_verification_and_receipt(tmp_path, monkeypatch, case):
    import asyncio
    from unittest.mock import MagicMock

    from src.application import email_code

    await seed(tmp_path, monkeypatch)
    url = "https://job-boards.greenhouse.io/fixture/jobs/123"
    with get_db_connection() as db:
        db.execute(
            "UPDATE canonical_jobs SET ats_provider='greenhouse', apply_url=?", (url,)
        )
        db.execute("UPDATE users SET email='ada@example.org' WHERE id=1")
    for key, value in {
        "AUTOBOT_DESKTOP_CODES": "1",
        "AUTOBOT_HEADFUL": "0",
        "EMAIL_ENABLED": "1",
        "SMTP_HOST": "smtp.example.org",
        "SMTP_USER": "admin@example.org",
        "SMTP_PASSWORD": "fixture",
        "SMTP_USE_TLS": "1",
        "EMAIL_FROM": "",
    }.items():
        monkeypatch.setenv(key, value)
    smtp = MagicMock()
    monkeypatch.setattr("src.notifications.email_service.smtplib.SMTP", smtp)
    mail = smtp.return_value.__enter__.return_value
    if case == "smtp_failed":
        mail.send_message.side_effect = OSError("mail unavailable")
    if case == "timeout":
        monkeypatch.setattr(email_code, "WAIT_SECONDS", 0.1)
    if case == "imap":
        monkeypatch.setenv("AUTOBOT_IMAP_USER_ID", "1")
        monkeypatch.setenv("AUTOBOT_IMAP_EMAIL", "ada@example.org")
        monkeypatch.setenv("AUTOBOT_IMAP_APP_PASSWORD", "fixture")
        monkeypatch.setenv("AUTOBOT_IMAP_SENDER", "applications@greenhouse.io")
        monkeypatch.setattr(email_code, "poll_inbox", lambda *args: "A1B2c3D4")
    else:
        monkeypatch.delenv("AUTOBOT_IMAP_USER_ID", raising=False)
    posts = []

    async def handle(route):
        request = route.request
        if request.method == "POST":
            posts.append(request.url)
            if request.url == url:
                html = f"""<p>Check your email for the application security code</p>
                <form method=post action="{url}/verify">
                <input name=security_code autocomplete=one-time-code maxlength=8 required>
                <button>Verify</button></form>"""
                if case == "tampered":
                    html += """<script>document.querySelector('form').onsubmit=()=>document.querySelector('input').value='00000000'</script>"""
            else:
                assert request.post_data == "security_code=A1B2c3D4"
                html = "<h1>Thank you for applying!</h1><p>Receipt ID: SUBMIT987</p>"
        else:
            if request.url != url:
                return await route.abort()
            html = (
                FORM.split("<label>City")[0]
                + "<button>Submit application</button></form>"
            )
        await route.fulfill(content_type="text/html", body=html)

    item = {"key": "c:x"}
    revision = queue_action(1, {"action": "preview", "items": [item]})[0]["revision"]
    queue_action(
        1,
        {
            "action": "automatic",
            "items": [{**item, "revision": revision, "confirmed": True}],
        },
    )
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND"]
        )
        original = browser.new_context

        async def context(**kwargs):
            ctx = await original(**kwargs)
            await ctx.route("**/*", handle)
            return ctx

        monkeypatch.setattr(browser, "new_context", context)
        assert await work_once(browser)
        assert list_tasks(1)[0]["state"] == "approved"
        run = asyncio.create_task(work_once(browser))
        if case not in {"timeout", "imap"}:
            async with asyncio.timeout(12):
                while not (token := email_code.challenge(1, "c:x")) and not run.done():
                    await asyncio.sleep(0.05)
            assert list_tasks(1)[0]["state"] == "waiting_email_code"
            assert not email_code.accept_code(2, "c:x", token, "A1B2c3D4")
            assert email_code.accept_code(1, "c:x", token, "A1B2c3D4")
        await asyncio.wait_for(run, 15)
        await browser.close()
    result = list_tasks(1)[0]
    assert not email_code.challenge(1, "c:x")
    assert claim() is None
    with get_db_connection() as db:
        assert "A1B2c3D4" not in str(
            tuple(db.execute("SELECT * FROM application_queue").fetchone())
        )
    if case in {"timeout", "tampered"}:
        assert posts == [url]
        assert result["state"] == "uncertain" and not result["after_png"]
        smtp.assert_not_called()
    else:
        assert posts == [url, url + "/verify"]
        assert result["state"] == "submitted", result
        mail.send_message.assert_called_once()
        message = mail.send_message.call_args.args[0]
        assert message["To"] == "ada@example.org"
        assert "A1B2c3D4" not in message.as_string()
        body = message.get_body().get_content()
        assert "SUBMIT987" in body and "ada@example.org" in body and "cv.txt" in body
        assert next(message.iter_attachments()).get_filename() == result["after_png"]
        assert ("failed" in result["detail"]) == (case == "smtp_failed")


def test_read_only_application_inbox(monkeypatch):
    import imaplib
    import time
    from email.message import EmailMessage
    from email.utils import formatdate
    from unittest.mock import MagicMock

    from src.application.email_code import application_code, poll_inbox

    now = time.time()
    job = {"title": "Software Engineer", "company": "Oak"}
    address = "user@example.org"
    sender = "noreply@greenhouse.io"
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = address
    msg["Date"] = formatdate(now)
    msg["Subject"] = "Oak application for Software Engineer"
    msg.set_content("Your verification code is: AbCd5678")
    assert not application_code(msg.as_bytes(), address, sender, job, now)
    msg["Authentication-Results"] = (
        "mx.google.com; dmarc=pass header.from=greenhouse.io"
    )
    assert application_code(msg.as_bytes(), address, sender, job, now) == "AbCd5678"
    assert not application_code(msg.as_bytes(), address, sender, job, now + 600)
    assert not application_code(
        msg.as_bytes(), address, "wrong@greenhouse.io", job, now
    )
    assert not application_code(
        msg.as_bytes(), address, sender, {**job, "title": "Designer"}, now
    )
    client = MagicMock()
    monkeypatch.setattr(imaplib, "IMAP4_SSL", client)
    inbox = client.return_value.__enter__.return_value
    inbox.select.return_value = ("OK", [])
    info = f"1 (INTERNALDATE {imaplib.Time2Internaldate(now)} BODY[] {{234}}".encode()
    inbox.uid.side_effect = [("OK", [b"1"]), ("OK", [(info, msg.as_bytes())])]
    assert poll_inbox((address, "password", sender), job, now) == "AbCd5678"
    inbox.select.assert_called_once_with("INBOX", readonly=True)
    assert "BODY.PEEK" in inbox.uid.call_args.args[2]
    msg.set_content("Sign in. Your verification code is: AbCd5678")
    assert not application_code(msg.as_bytes(), address, sender, job, now)


@pytest.mark.asyncio
async def test_catalog_board_required_for_embedded_preview(tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    with get_db_connection() as db:
        db.execute("""INSERT INTO companies(id,canonical_name,normalized_name,created_at,updated_at)
           VALUES('org','Oak','oak','today','today')""")
        db.execute("""INSERT INTO ats_boards(id,company_id,provider,tenant_key,board_url,last_verified_at,created_at)
            VALUES('board','org','greenhouse','oak','https://boards.greenhouse.io/oak','today','today')""")
        db.execute("""UPDATE canonical_jobs SET ats_provider='greenhouse',company_id='org',board_id='board',
             ats_tenant='oak',ats_job_id='123',apply_url='https://employer.example.org/?gh_jid=123'""")
        db.execute("UPDATE job_matches SET provider='greenhouse'")
    body = {"action": "preview", "items": [{"key": "c:x"}]}
    assert get_apply_portals(1, min_match_score=0)["jobs"][0]["can_queue"]
    assert (
        queue_action(1, body)[0]["apply_url"]
        == "https://job-boards.greenhouse.io/embed/job_app?for=oak&token=123"
    )
    with get_db_connection() as db:
        db.execute("UPDATE ats_boards SET last_verified_at=''")
    assert not get_apply_portals(1, min_match_score=0)["jobs"][0]["can_queue"]
    with pytest.raises(ValueError):
        queue_action(1, body)


@pytest.mark.asyncio
async def test_reviewed_transport_stops_post_replay():
    from aiohttp import web
    from playwright.async_api import Error

    from src.browser.backends.chromium_backend import ChromiumBackend

    requests = []

    async def show(request):
        return web.Response(
            content_type="text/html",
            text='<script src="/redirect.js"></script><form method=post><button>Send</button></form>',
        )

    async def redirect(request):
        requests.append(request.path)
        raise web.HTTPTemporaryRedirect(location="/other")

    app = web.Application()
    app.router.add_get("/", show)
    app.router.add_get("/{path:.*}", redirect)
    app.router.add_post("/{path:.*}", redirect)
    backend = ChromiumBackend(headless=True)
    backend.proxy = ""
    async with TestServer(app) as server, backend.reviewed_browser() as browser:
        ctx = await browser.new_context(service_workers="block", accept_downloads=False)
        page = await ctx.new_page()
        await page.goto(str(server.make_url("/")))
        try:
            await page.click("button", timeout=4000)
        except Error:
            pass
        assert requests == ["/redirect.js", "/"]
        await ctx.close()
