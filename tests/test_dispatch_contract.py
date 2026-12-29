"""Regression cases use intercepted requests and an isolated pytest database."""

import json

import pytest
from playwright.async_api import async_playwright

from src.application import reviewed as queue
from src.application import worker
from src.storage.db import get_db_connection
from tests.test_reviewed_pipeline import URL, seed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["expired", "wrong_tenant", "alias", "fence", "pause", "pagination"]
)
async def test_guards(case, tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    item = {"key": "c:x"}
    with get_db_connection() as db:
        if case == "expired":
            db.execute("update canonical_jobs set expires_at='2021-03-04T12:00:00'")
        if case == "wrong_tenant":
            db.execute("update canonical_jobs set ats_tenant='different'")
        if case == "alias":
            db.execute(
                "insert into application_queue(user_id,job_key,generation,version,target,state,answers,updated) values(1,'c:old','old',1,?,'uncertain','{}',1)",
                (URL.removesuffix("/apply"),),
            )
    if case in ("expired", "wrong_tenant", "alias"):
        with pytest.raises(ValueError):
            queue.queue_action(1, {"action": "inspect", "items": [item]})
        return
    queue.queue_action(1, {"action": "inspect", "items": [item]})
    if case == "pause":
        queue.queue_action(1, {"action": "pause"})
        assert queue.claim() is None
        queue.queue_action(1, {"action": "resume"})
        assert queue.claim()
    elif case == "pagination":
        with get_db_connection() as db:
            db.executemany(
                "insert into application_queue(user_id,job_key,generation,version,target,state,answers,updated) values(1,?,'old',1,?,'manual','{}',1)",
                [(str(n), URL + str(n)) for n in range(111)],
            )
        first = queue.queue_snapshot(1)
        second = queue.queue_snapshot(1, cursor=first["cursor"])
        assert len({r["key"] for r in first["tasks"] + second["tasks"]}) == 112
    else:
        old = dict(queue.claim())
        with get_db_connection() as db:
            db.execute("update application_queue set state='queued',updated=0")
        assert queue.claim()
        with pytest.raises(ValueError):
            queue.change(old, "manual")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "profile",
        "screenshot",
        "rejected",
        "aria",
        "disclosure",
        "preexisting",
        "revoke",
    ],
)
async def test_worker_boundaries(case, tmp_path, monkeypatch):
    await seed(tmp_path, monkeypatch)
    html = '<form method="post" enctype="multipart/form-data"><label>Email<input required name="email" type="email"></label><label>Resume<input required name="resume" type="file"></label><button>Submit application</button></form>'
    if case == "aria":
        html = html.replace(
            "<label>Email<input",
            '<span id="mail">Email</span><label><input aria-labelledby="mail"',
        )
    reply = "<h1>Application submitted!</h1><p>Receipt ID: FACT12345</p>"
    if case == "preexisting":
        html += reply
    calls = []

    async def intercept(route):
        if route.request.method == "POST":
            calls.append(1)
            if case == "profile":
                with get_db_connection() as db:
                    db.execute("update search_runs set generation='new'")
            return await route.fulfill(
                content_type="text/html",
                body="<p>Application rejected</p>" if case == "rejected" else reply,
            )
        return await route.fulfill(content_type="text/html", body=html)

    shot = worker.screenshot

    async def screenshot(*args):
        if case == "screenshot" and calls:
            raise OSError("disk")
        return await shot(*args)

    monkeypatch.setattr(worker, "screenshot", screenshot)
    monkeypatch.setattr(worker, "send_receipt", lambda *_: None)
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
        queue.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
        await worker.work_once(browser)
        row = queue.list_tasks(1)[0]
        assert row["state"] == "review"
        queue.queue_action(
            1,
            {
                "action": "approve",
                "items": [
                    {
                        "key": "c:x",
                        "confirmed": True,
                        "review": row["form"]["review"],
                        "answers": ["ada@example.org", "cv.txt"],
                    }
                ],
            },
        )
        if case == "disclosure":
            html = html.replace(
                "<button>", "<p>By applying you agree to new terms.</p><button>"
            )
        if case == "revoke":
            queue.queue_action(1, {"action": "revoke", "items": [{"key": "c:x"}]})
        await worker.work_once(browser)
        await browser.close()
    assert len(calls) == (0 if case in ("disclosure", "revoke") else 1)
    row = queue.list_tasks(1)[0]
    assert row["state"] == {
        "disclosure": "manual",
        "revoke": "manual",
        "rejected": "rejected",
        "preexisting": "uncertain",
    }.get(case, "submitted")
    if row["state"] == "submitted":
        with get_db_connection() as db:
            duplicate = dict(
                db.execute(
                    "select * from application_queue where state='submitted'"
                ).fetchone()
            )
        queue.change(duplicate, "submitted", receipt=duplicate["receipt"])
        assert queue.queue_snapshot(1)["progress"]["verified"] == 1
        with get_db_connection() as db:
            assert (
                db.execute(
                    "select count(*) from applications where status='submitted'"
                ).fetchone()[0]
                == 1
            )


def test_day_and_forecast():
    import datetime as dt

    from src.application.capacity import forecast
    from src.application.dispatch import window

    midnight = dt.datetime(2026, 12, 28, 18, 30, tzinfo=dt.UTC).timestamp()
    assert (
        window("Asia/Kolkata", midnight - 1)[1]
        == midnight
        == window("Asia/Kolkata", midnight)[0]
    )
    p = forecast(150, 0, 150, 0, 300, 200, 150, 14400, 0)
    assert (
        p["needed_sends"] == 200 and p["cap_gap"] == 50 and p["seconds_per_send"] == 72
    )
    assert forecast(150, 0, 0, 0, 18, 0, 0, 1, 1)["needed_sends"] is None
    assert forecast(150, 150, 150, 150, 0, 0, 0, 0, 0)["needed_sends"] == 0


def test_last_hour_and_retry_after():
    from src.discovery.adapters.throttle import retry_seconds
    from src.discovery.verification.freshness_intl import publication_bucket

    now = "2026-12-09T01:00:00"
    assert publication_bucket("2026-12-09T00:00:00", "instant", now) == "last_hour"
    assert publication_bucket("2026-12-09", "date", now) == "date_only"
    assert publication_bucket("2026-12-09T01:00:01", "instant", now) == "future"
    assert publication_bucket("2026-12-08T23:59:59", "instant", now) == "day"
    assert publication_bucket(now, "", now) == "unknown"
    assert retry_seconds("432") == 432
    assert retry_seconds("Thu, 01 Jan 1970 00:05:00 GMT", 0) == 300


def test_exact_answer_scopes():
    from src.application.questions import scope

    def key(text, uid=1, loc="Bengaluru", country="India", options=()):
        return scope(
            uid,
            {"label": text, "type": "text", "options": options},
            loc,
            "Example",
            country,
        )

    assert key("Current city") and not key("I agree to the terms")
    for a, b in (
        ("Current city", "Preferred city"),
        ("Current salary", "Expected salary"),
        ("Expected annual salary (INR)", "Expected monthly salary (INR)"),
        ("Expected annual salary (INR)", "Expected annual salary (USD)"),
        ("Availability to start", "Notice period"),
        (
            "Are you legally authorized to work in India?",
            "Will you now or in the future require visa sponsorship in India?",
        ),
        (
            "Will you now or in the future require visa sponsorship in India?",
            "Do you need sponsorship today?",
        ),
        (
            "Are you comfortable working from office 5 days a week?",
            "Would you be comfortable working from our Bengaluru office on a hybrid basis?",
        ),
    ):
        assert key(a) and key(a) != key(b)
    assert key("Expected salary") != key("Expected salary", 2)
    assert key("Expected salary") != key("Expected salary", options=["Less than 3 LPA"])
    assert not key("I am not legally authorized to work in India")


def test_publication_origin_and_aliases():
    from src.discovery.identity.job_identity import build_job_identities
    from src.discovery.identity.url_normalizer import normalize_job_url

    url = "https://jobs.lever.co/foo/job"
    assert (
        "very_long_canonical_requisition_number=3"
        in normalize_job_url(
            url + "?very_long_canonical_requisition_number=3&utm_source=a"
        ).canonical_url
    )

    def ids(u):
        return build_job_identities(
            company_id="c",
            ats_provider="lever",
            ats_tenant="foo",
            ats_job_id="job",
            job_url=u,
        )[0]

    assert ids(url) != ids(url.replace("jobs.", "jobs.eu."))


@pytest.mark.asyncio
async def test_concurrent_claim_and_dry_run(tmp_path, monkeypatch):
    import asyncio

    from src.application import dispatch

    await seed(tmp_path, monkeypatch)
    queue.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    rows = await asyncio.gather(
        *(asyncio.to_thread(queue.claim, lane="inspector") for _ in range(4))
    )
    assert sum(r is not None for r in rows) == 1
    row = dict(next(r for r in rows if r is not None))
    queue.change(row, "review", form=json.dumps({"review": "fresh", "fields": []}))
    body = {
        "action": "approve",
        "items": [{"key": "c:x", "review": "fresh", "confirmed": True, "answers": []}],
    }
    queue.queue_action(1, body)
    with pytest.raises(ValueError):
        queue.queue_action(1, body)
    monkeypatch.setattr(dispatch, "transport_enabled", lambda: False)
    assert queue.claim(lane="sender") is None
    with get_db_connection() as db:
        assert not db.execute("select 1 from dispatch_attempts").fetchone()


def test_no_mock_targets_and_scoped_reuse():
    for provider in queue.ROUTES:
        for url in ("http://127.0.0.1:8111/job/1", "https://localhost/jobs/123"):
            assert not queue.application_url(provider, url)
    form = json.dumps(
        {
            "review": "group",
            "fields": [
                {
                    "type": "city",
                    "required": True,
                    "label": "Location (City)*",
                    "value": "",
                    "options": [],
                }
            ],
        }
    )
    with get_db_connection() as db:
        db.executemany(
            """insert into application_queue(user_id,job_key,generation,version,target,state,answers,updated,form)
             values(1,?,'g',1,?,'review','{}',1,?)""",
            [(k, URL + k, form) for k in ("one", "two")],
        )
    snap = queue.queue_snapshot(1)
    group = snap["groups"][0]
    assert group["count"] == 2
    body = {
        "action": "reuse",
        "scope": group["scope"],
        "revision": group["revision"],
        "value": "Pune, India",
        "remember": True,
    }
    queue.queue_action(1, body)
    with pytest.raises(ValueError):
        queue.queue_action(1, body)
    assert queue.queue_snapshot(2)["groups"] == []
    assert all(
        t["form"]["fields"][0]["value"] == "Pune, India" and t["state"] == "review"
        for t in queue.list_tasks(1)
    )
    queue.queue_action(1, {"action": "forget", "scope": group["scope"]})
    assert all(not t["form"]["fields"][0]["value"] for t in queue.list_tasks(1))


@pytest.mark.asyncio
async def test_cooldown_survives_connection_restart(tmp_path, monkeypatch):
    from src.discovery.adapters.throttle import cooling, defer

    await seed(tmp_path, monkeypatch)
    queue.queue_action(1, {"action": "inspect", "items": [{"key": "c:x"}]})
    defer(URL, "432")
    assert cooling(URL) and not cooling("https://other.example.invalid")
    assert not queue.claim(lane="inspector")
    with get_db_connection() as db:
        db.execute("update origin_cooldown set until_ts=unixepoch()-1")
    assert queue.claim(lane="inspector")


def test_publication_provenance():
    from src.discovery.verification.freshness_intl import publication_origin as source

    stamp = "2026-12-09T00:00:00"
    assert source({"first_published": stamp + "Z"}, stamp)[1] == "instant"
    assert source({"publishedAt": stamp[:10]}, stamp)[1] == "date"
    for key in ("updated_at", "createdAt", "refreshed_at"):
        assert source({key: stamp + "Z"}, stamp)[1] == "unknown"
