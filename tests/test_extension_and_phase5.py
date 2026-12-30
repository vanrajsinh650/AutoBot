"""Regression tests for Phase 1-5: extension auth/prepare/resume/sync, CORS, and breakdown."""

import hashlib
import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.storage.db import get_db_connection
from src.web.server import create_app
from tests.test_reviewed_pipeline import seed


@pytest.mark.asyncio
async def test_extension_prepare_resume_sync_and_cors(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
    monkeypatch.setenv("AUTOBOT_LOCAL_REVIEWED", "1")
    monkeypatch.setenv("AUTOBOT_LOCAL_USER_ID", "1")
    monkeypatch.setenv("AUTOBOT_REVIEWED_APPLY", "1")
    await seed(tmp_path, monkeypatch)

    app = create_app()
    ext_origin = "chrome-extension://" + "a" * 32
    bad_origin = "https://evil.example"

    async with TestClient(TestServer(app)) as client:
        # Preflight CORS from verified Chrome extension origin allowed on extension routes; arbitrary web origin rejected.
        opt_ok = await client.options(
            "/api/v1/extension/prepare",
            headers={"Origin": ext_origin},
        )
        assert opt_ok.status == 204
        assert opt_ok.headers["Access-Control-Allow-Origin"] == ext_origin

        opt_bad = await client.options(
            "/api/v1/extension/prepare",
            headers={"Origin": bad_origin},
        )
        assert opt_bad.status == 403

        # Local session token issuance for Chrome extension.
        sess = await client.post("/api/v1/extension/session", headers={"Origin": ext_origin})
        assert sess.status == 200
        tok = (await sess.json())["token"]
        auth_hdr = {"Authorization": f"Bearer {tok}", "Origin": ext_origin}

        # Resume download returns verified bytes + sha256 header.
        res_resp = await client.get("/api/v1/extension/resume", headers=auth_hdr)
        assert res_resp.status == 200
        raw_cv = await res_resp.read()
        assert res_resp.headers["X-Resume-Filename"] == "cv.txt"
        assert res_resp.headers["X-Resume-Sha256"] == hashlib.sha256(raw_cv).hexdigest()

        plan_request = {
            "url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply",
            "fields": [{"index": 0, "label": "Email", "name": "contact", "type": "email", "required": True}],
        }
        assert (await client.post("/api/v1/extension/prepare", headers=auth_hdr, json=plan_request)).status == 409
        with get_db_connection() as db:
            db.execute("INSERT INTO dispatch_policy(user_id,cap) VALUES(1,1)")

        # Prepare populates email & resume from verified facts, leaves missing radio in missing_fields.
        prep_resp = await client.post(
            "/api/v1/extension/prepare",
            headers=auth_hdr,
            json={
                "url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply",
                "fields": [
                    {"index": 0, "name": "contact", "label": "Email", "type": "email", "required": True, "options": []},
                    {"index": 1, "name": "cv", "label": "Resume", "type": "file", "required": True, "options": []},
                    {"index": 2, "name": "now", "label": "Available immediately?", "type": "radio", "required": True, "options": ["Yes", "No"]},
                ],
            },
        )
        assert prep_resp.status == 200
        prep = await prep_resp.json()
        assert prep["fields"][0]["value"] == "ada@example.org"
        assert prep["fields"][1]["value"] == "cv.txt"
        assert [m["name"] for m in prep["missing_fields"]] == ["now"]

        # Save missing answer cleanly and verify re-prepare picks it up.
        ans_resp = await client.post(
            "/api/v1/extension/answer",
            headers=auth_hdr,
            json={
                "label": "Available immediately?",
                "type": "radio",
                "options": ["Yes", "No"],
                "scope": prep["missing_fields"][0]["scope"],
                "value": "Yes",
                "choice": "remember_auto",
            },
        )
        assert ans_resp.status == 200

        # Re-inspect with the saved answer before the user submits.
        resolved = await client.post("/api/v1/extension/prepare", headers=auth_hdr, json={
            **plan_request, "fields": [
                {k: field[k] for k in ("index", "name", "label", "type", "required", "options")}
                for field in prep["fields"]
            ],
        })
        assert resolved.status == 200
        prep = await resolved.json()
        assert prep["pass_a"]["passed"], prep["pass_a"]["errors"]

        # Non-confirmed attempt (uncertain) must NOT count as submitted.
        uncertain_sync = await client.post(
            "/api/v1/extension/sync",
            headers=auth_hdr,
            json={
                "attempt_token": prep["attempt_token"],
                "outcome": "uncertain",
                "detail": "Clicked submit without confirmation",
                "destination_verified": True,
                "validation_passed": True,
            },
        )
        assert uncertain_sync.status == 200
        assert (await uncertain_sync.json())["state"] == "uncertain"

        repeat = await client.post("/api/v1/extension/sync", headers=auth_hdr, json={
            "attempt_token": prep["attempt_token"], "outcome": "validation_error",
        })
        assert (await repeat.json())["state"] == "uncertain"

        # Confirmed without real employer receipt is rejected (400).
        bad_conf = await client.post(
            "/api/v1/extension/sync",
            headers=auth_hdr,
            json={
                "attempt_token": prep["attempt_token"],
                "outcome": "confirmed",
                "receipt": "Button clicked",
                "destination_verified": True,
                "validation_passed": True,
            },
        )
        assert bad_conf.status == 400

        # Weak client receipt without confirmation URL path or provider ID is rejected (400).
        weak_conf = await client.post(
            "/api/v1/extension/sync",
            headers=auth_hdr,
            json={
                "attempt_token": prep["attempt_token"],
                "outcome": "confirmed",
                "receipt": "Thank you for applying",
                "current_url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply",
                "destination_verified": True,
                "validation_passed": True,
            },
        )
        assert weak_conf.status == 400

        # Signed token for an unrecorded central attempt is refused (409).
        from src.api.platform.extension import _sign_attempt
        forged_tok = _sign_attempt({
            "uid": 1,
            "attempt": "unrecorded_attempt_xyz",
            "job_key": "c:x",
            "job_id": "x",
            "provider": "lever",
            "title": "Software Engineer",
            "company": "fixture",
            "location": "Remote",
            "apply_url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply",
            "file_hash": prep["resume"]["sha256"],
            "version": prep["resume"]["version"],
            "generation": "extension",
            "score": 90.0,
            "exp": 9999999999,
        })
        forged_sync = await client.post(
            "/api/v1/extension/sync",
            headers=auth_hdr,
            json={
                "attempt_token": forged_tok,
                "outcome": "confirmed",
                "receipt": "Application submitted! · REF999",
                "current_url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/thanks",
                "destination_verified": True,
                "validation_passed": True,
            },
        )
        assert forged_sync.status == 409

        # The earlier worker attempt in this queue must not own the assisted receipt.
        with get_db_connection() as db:
            db.execute("UPDATE application_queue SET attempt='previous-inspection' WHERE user_id=1")

        # Valid employer confirmation receipt syncs assisted submission & increments breakdown.
        good_conf = await client.post(
            "/api/v1/extension/sync",
            headers=auth_hdr,
            json={
                "attempt_token": prep["attempt_token"],
                "outcome": "confirmed",
                "receipt": "Application submitted! · EXT99887",
                "current_url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/thanks",
                "destination_verified": True,
                "validation_passed": True,
            },
        )
        assert good_conf.status == 200
        good_body = await good_conf.json()
        assert good_body == {
            "synced": True,
            "state": "confirmed",
            "apply_type": "assisted",
            "evidence_level": "client_dom_and_confirmation_url",
        }

        with get_db_connection() as db:
            linked = db.execute(
                """SELECT q.attempt=d.attempt FROM application_queue q JOIN dispatch_attempts d
                   ON d.user_id=q.user_id AND d.job_key=q.job_key WHERE q.user_id=1"""
            ).fetchone()[0]
            assert linked

        # Duplicate prepare for same job refuses with 409.
        dup_prep = await client.post(
            "/api/v1/extension/prepare",
            headers=auth_hdr,
            json={
                "url": "https://jobs.lever.co/fixture/00000000-1111-2222-3333-444444444444/apply",
                "fields": [{"index": 0, "name": "contact", "label": "Email", "type": "email", "required": True, "options": []}],
            },
        )
        assert dup_prep.status == 409

        # Queue snapshot reflects assisted_submitted == 1 cleanly without double-counting automatically_submitted.
        db_sync = get_db_connection()
        db_sync.execute(
            """UPDATE application_queue
               SET form = json_set(coalesce(nullif(form, ''), '{}'), '$.automatic', 1)
               WHERE user_id=1"""
        )
        db_sync.commit()
        db_sync.close()
        snap = await (await client.get("/api/v1/applications/reviewed", headers={"Authorization": f"Bearer {tok}"})).json()
        assert snap["report"]["breakdown"]["assisted_submitted"] == 1
        assert snap["report"]["breakdown"]["automatically_submitted"] == 0
        assert snap["report"]["breakdown"]["confirmed"] == 1

    with get_db_connection() as db:
        row = db.execute("SELECT apply_type, status, notes FROM applications WHERE user_id=1").fetchone()
        assert dict(row) == {
            "apply_type": "assisted",
            "status": "submitted",
            "notes": "Application submitted! · EXT99887",
        }


@pytest.mark.asyncio
async def test_extension_resolve_job_prioritizes_exact_ats_job_id_beyond_limit_25(tmp_path, monkeypatch):
    from src.api.platform.extension import _resolve_job_for_url

    await seed(tmp_path, monkeypatch)
    with get_db_connection() as db:
        db.execute(
            """INSERT INTO companies (id, canonical_name, normalized_name, created_at, updated_at)
               VALUES ('comp-cw', 'ConnectWise', 'connectwise', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"""
        )
        comp_id = "comp-cw"
        db.execute(
            """INSERT INTO canonical_jobs
               (job_id, company_id, ats_provider, ats_tenant, ats_job_id, title, location, country, apply_url, job_status, discovered_at, verified_at, updated_at)
               VALUES ('target-473', ?, 'greenhouse', 'connectwise', '4731656005', 'Software Test Engineer I', 'Mumbai', 'India',
                       'https://job-boards.greenhouse.io/connectwise/jobs/4731656005', 'OPEN', '2026-01-01T00:00:00', '2026-01-01T00:00:00', '2026-01-01T00:00:00')""",
            (comp_id,),
        )
        for idx in range(30):
            db.execute(
                """INSERT INTO canonical_jobs
                   (job_id, company_id, ats_provider, ats_tenant, ats_job_id, title, location, country, apply_url, job_status, discovered_at, verified_at, updated_at)
                   VALUES (?, ?, 'greenhouse', 'connectwise', ?, 'Other Role', 'Mumbai', 'India',
                           ?, 'OPEN', ?, ?, ?)""",
                (
                    f"newer-{idx}",
                    comp_id,
                    f"9000{idx}",
                    f"https://job-boards.greenhouse.io/connectwise/jobs/9000{idx}",
                    f"2026-12-30T00:{idx:02d}:00",
                    f"2026-12-30T00:{idx:02d}:00",
                    f"2026-12-30T00:{idx:02d}:00",
                ),
            )
        db.commit()
        resolved = _resolve_job_for_url(
            db,
            1,
            "https://job-boards.greenhouse.io/connectwise/jobs/4731656005",
            "greenhouse",
            None,
        )
        assert resolved["job_key"] == "c:target-473"


def test_screening_key_real_world_india_variants():
    from src.application.screening import screening_key

    assert screening_key("Current CTC (Fixed )", "Bengaluru") == "current_salary"
    assert screening_key("Could you please share your current compensation ?", "Bangalore, Karnataka India") == "current_salary"
    assert screening_key("Could you please share your expected compensation ?", "Bangalore, Karnataka India") == "expected_salary"
    assert screening_key("Work from office (Marathahalli, Bangalore )", "Bengaluru") == "bengaluru_onsite"
    assert screening_key("Are you willing to work onsite in Bangalore?*", "Bengaluru") == "bengaluru_onsite"
    assert screening_key("Are you legally authorized to work in India, the country in which this job is based?*", "Pune") == "india_authorized"
    assert screening_key("Are you legally authorized to work in the country where this position is located?*", "Pune, Maharashtra, India") == "india_authorized"
    assert screening_key("What is your expected monthly salary?", "Bengaluru") is None
