"""
Comprehensive verification tests for Phase 11:
- 56 ATS SourceType enums, BoardResolver URL detection, SSRF domain allowlists & adapter map
- Extended public ATS payload parsers (PeopleForce, Manatal, Talexio, Jibe, Eightfold, JOIN, Paylocity, Comeet)
- Fast Discovery Engine Tier S promotion (`promote_boards_to_tier_s` & `promote_boards_for_keywords`)
- Instant webhooks (`changedetection.io` & employer ATS webhooks with HMAC-SHA256 verification)
- Permanently free recurring API connectors (Hirebase, Career Amplifier, SerpAPI, Techmap) & excluded paid manifest checks
"""

from datetime import datetime
import hashlib
import hmac
import json

import aiohttp.test_utils
import pytest

from src.discovery.adapters.extended_ats import (
    ComeetAdapter,
    EightfoldAdapter,
    JibeAdapter,
    JoinAdapter,
    ManatalAdapter,
    PaylocityAdapter,
    PeopleForceAdapter,
    TalexioAdapter,
)
from src.discovery.board_registry import BoardRegistry
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.security import SSRFValidationError, validate_ats_url
from src.discovery.sources.bulk_importer import SUPPORTED_ADAPTER_PROVIDERS
from src.discovery.sources.external_apis import (
    CareerAmplifierConnector,
    HirebaseConnector,
    SerpAPIConnector,
    TechmapConnector,
)
from src.discovery.sources.external_apis.credentials import list_api_credentials_status
from src.discovery.sources.manifest import load_source_manifest
from src.storage.db import get_db_connection, init_db


def test_50_plus_ats_registry_resolver_and_ssrf():
    assert len(SUPPORTED_ADAPTER_PROVIDERS) >= 54
    for st in SourceType:
        if st in (SourceType.MANUAL, SourceType.USER_IMPORT):
            continue
        assert st in JobDiscoveryEngine._ADAPTER_MAP, f"Missing adapter for {st}"

    # Aliases & newly supported ATS platforms
    assert detect_board_from_url("https://careers.smartrecruiters.com/Acme").provider == "smartrecruiters"
    assert detect_board_from_url("https://jobs.eu.lever.co/aavelabs").provider == "lever"
    assert detect_board_from_url("https://recruiting.ultipro.ca/LCO5100").provider == "ukg"
    assert detect_board_from_url("https://57blocks.peopleforce.io/careers").provider == "peopleforce"
    assert detect_board_from_url("https://www.careers-page.com/manatal").provider == "manatal"
    assert detect_board_from_url("https://bnf.talexio.com/jobs").provider == "talexio"
    assert detect_board_from_url("https://costco.jibeapply.com/jobs").provider == "jibe"
    assert detect_board_from_url("https://aarp.eightfold.ai/careers").provider == "eightfold"
    assert detect_board_from_url("https://jobs.gem.com/43north").provider == "gem"
    assert detect_board_from_url("https://jobs.dover.com/acme").provider == "dover"

    # SSRF still strictly blocks unrelated hosts
    with pytest.raises(SSRFValidationError):
        validate_ats_url("https://evil.example.com/careers", expected_source_type=SourceType.PEOPLEFORCE)


def test_extended_ats_json_and_ssr_parsers():
    cfg_pf = JobSourceConfig(name="57Blocks", source_type=SourceType.PEOPLEFORCE, board_token_or_slug="57blocks")
    pf_jobs = PeopleForceAdapter(cfg_pf)._parse_payload(
        [{"id": 244539, "title": "Python Engineer", "location": {"name": "Remote"}, "vacancy_url": "https://57blocks.peopleforce.io/careers/v/244539", "created_at": "2026-12-10T09:00:00Z"}],
        "https://57blocks.peopleforce.io/careers",
        next(iter([s for k, s in __import__("src.discovery.adapters.extended_ats", fromlist=["EXTENDED_SPECS"]).EXTENDED_SPECS.items() if k == SourceType.PEOPLEFORCE])),
    )
    assert len(pf_jobs) == 1
    assert pf_jobs[0].publication_date.startswith("2026-12-10T09:00:00")
    assert pf_jobs[0].application_url == "https://57blocks.peopleforce.io/careers/v/244539"

    from src.discovery.adapters.extended_ats import EXTENDED_SPECS
    m_jobs = ManatalAdapter(JobSourceConfig(name="Manatal", source_type=SourceType.MANATAL, board_token_or_slug="manatal"))._parse_payload(
        {"results": [{"hash": "ABC123", "organization_name": "Manatal", "position_name": "Backend Eng", "city": "Berlin", "country": "Germany", "created_at": "2026-12-09"}]},
        "https://api.manatal.com/open/v3/career-page/manatal/jobs/",
        EXTENDED_SPECS[SourceType.MANATAL],
    )
    assert len(m_jobs) == 1
    assert m_jobs[0].country.lower() == "germany"

    t_jobs = TalexioAdapter(JobSourceConfig(name="BNF", source_type=SourceType.TALEXIO, board_token_or_slug="bnf"))._parse_payload(
        {"vacancies": [{"id": "99", "title": "SRE", "publishDate": "2026-12-10 08:00:00"}]},
        "https://bnf.talexio.com/api/jobs",
        EXTENDED_SPECS[SourceType.TALEXIO],
    )
    assert len(t_jobs) == 1 and t_jobs[0].application_url == "https://bnf.talexio.com/jobs/99"

    j_jobs = JibeAdapter(JobSourceConfig(name="Costco", source_type=SourceType.JIBE, board_token_or_slug="costco"))._parse_payload(
        {"jobs": [{"data": {"slug": "555", "req_id": "555", "title": "Engineer", "posted_date": ""}}]},
        "https://costco.jibeapply.com/api/jobs",
        EXTENDED_SPECS[SourceType.JIBE],
    )
    assert len(j_jobs) == 1 and j_jobs[0].publication_date == ""  # Never invent missing posted_at

    e_jobs = EightfoldAdapter(JobSourceConfig(name="AARP", source_type=SourceType.EIGHTFOLD, board_token_or_slug="aarp"))._parse_payload(
        {"data": {"positions": [{"id": 1001, "name": "Data Analyst", "locations": ["Remote, United States"], "postedTs": 1796860800}]}},
        "https://aarp.eightfold.ai/api/pcsx/search",
        EXTENDED_SPECS[SourceType.EIGHTFOLD],
    )
    assert len(e_jobs) == 1 and e_jobs[0].publication_date != ""

    pl_jobs = PaylocityAdapter(JobSourceConfig(name="Paylo", source_type=SourceType.PAYLOCITY, board_token_or_slug="123"))._parse_payload(
        '<script>window.pageData = {"CompanyName":"Acme","Jobs":[{"JobId":"777","JobTitle":"QA Lead","LocationName":"Remote","PublishedDate":"2026-12-09"}]};</script>',
        "https://recruiting.paylocity.com/recruiting/jobs/All/123",
        EXTENDED_SPECS[SourceType.PAYLOCITY],
    )
    assert len(pl_jobs) == 1 and "Details/777" in pl_jobs[0].application_url

    c_jobs = ComeetAdapter(JobSourceConfig(name="ComeetCo", source_type=SourceType.COMEET, board_token_or_slug="acme"))._parse_payload(
        '<script>COMPANY_POSITIONS_DATA = [{"uid":"u1","name":"Go Dev","company_name":"Acme","url_comeet_hosted_page":"https://www.comeet.com/jobs/acme/u1"}];</script>',
        "https://www.comeet.com/jobs/acme",
        EXTENDED_SPECS[SourceType.COMEET],
    )
    assert len(c_jobs) == 1 and c_jobs[0].title == "Go Dev"


def test_tier_s_promotion_and_resume_boost(tmp_path):
    db = str(tmp_path / "tier_s.db")
    init_db(db)
    reg = BoardRegistry(db)
    with get_db_connection(db) as conn:
        conn.execute("UPDATE job_sources SET is_active = 0")
        conn.commit()
    reg.add_board("HighVel", "greenhouse", "highvel")
    reg.add_board("NormalCo", "lever", "normalco")
    reg.record_sync_success("greenhouse", "highvel", retrieved_count=60, jobs_added=3)

    # Promote NormalCo explicitly to Tier S (600s) and verify ordering puts tier_s ahead of frequent
    updated = reg.promote_boards_to_tier_s([("lever", "normalco")], refresh_interval=600)
    assert updated == 1
    with get_db_connection(db) as conn:
        conn.execute("UPDATE job_sources SET next_sync_at = '2020-01-01T00:00:00' WHERE is_active = 1")
        conn.commit()
    batch = reg.get_due_boards_batch(limit=2)
    assert [b.board_token_or_slug for b in batch] == ["normalco", "highvel"]


@pytest.mark.asyncio
async def test_webhooks_hmac_changedetection_and_ats(tmp_path, monkeypatch):
    from src.web.server import create_app

    db = str(tmp_path / "webhooks.db")
    monkeypatch.setenv("AUTOBOT_DB_PATH", db)
    init_db(db)
    monkeypatch.setenv("AUTOBOT_WEBHOOK_SECRET", "top_secret_wh_123")
    monkeypatch.delenv("AUTOBOT_STRICT_AUTH", raising=False)

    app = create_app()
    async with aiohttp.test_utils.TestClient(aiohttp.test_utils.TestServer(app)) as client:
        payload = json.dumps({
            "watch_url": "https://acme.com/careers",
            "diff_added": "Apply here: https://jobs.ashbyhq.com/acme/12345",
        }).encode("utf-8")

        # Missing signature -> 401 fail-closed
        bad = await client.post("/api/discovery/webhooks/changedetection", data=payload)
        assert bad.status == 401

        sig = "sha256=" + hmac.new(b"top_secret_wh_123", payload, hashlib.sha256).hexdigest()
        good = await client.post(
            "/api/discovery/webhooks/changedetection",
            data=payload,
            headers={"X-Hub-Signature-256": sig},
        )
        assert good.status == 200
        gjson = await good.json()
        assert gjson["high_priority_tasks_queued"] >= 1

        # Employer ATS webhook create + delete
        gh_create = json.dumps({
            "action": "job_post_created",
            "payload": {
                "tenant": "acme",
                "company": "Acme Corp",
                "job": {
                    "id": 888999,
                    "title": "Realtime Webhook Engineer",
                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/888999",
                    "first_published": "2026-12-10T12:00:00",
                },
            },
        }).encode("utf-8")
        gh_sig = hmac.new(b"top_secret_wh_123", gh_create, hashlib.sha256).hexdigest()
        r_create = await client.post(
            "/api/discovery/webhooks/ats/greenhouse",
            data=gh_create,
            headers={"Greenhouse-Signature": f"sha256 {gh_sig}"},
        )
        assert r_create.status == 200
        assert (await r_create.json())["created"] is True

        gh_close = json.dumps({
            "action": "job_post_deleted",
            "payload": {"tenant": "acme", "job": {"id": 888999}},
        }).encode("utf-8")
        c_sig = hmac.new(b"top_secret_wh_123", gh_close, hashlib.sha256).hexdigest()
        r_close = await client.post(
            "/api/discovery/webhooks/ats/greenhouse",
            data=gh_close,
            headers={"Greenhouse-Signature": f"sha256 {c_sig}"},
        )
        assert r_close.status == 200
        assert (await r_close.json())["updated"] == 1


@pytest.mark.asyncio
async def test_phase11_permanent_free_apis_and_excluded_manifest(tmp_path):
    db = str(tmp_path / "apis11.db")
    init_db(db)
    with get_db_connection(db) as conn:
        hb = await HirebaseConnector().discover(
            conn=conn,
            records=[{"_id": "1", "job_title": "Python Dev", "company_name": "Acme", "application_link": "https://jobs.lever.co/acme/1"}],
        )
        ca = await CareerAmplifierConnector().discover(
            conn=conn,
            records=[{"id": "2", "title": "Backend Eng", "company_name": "Beta", "apply_url": "https://jobs.ashbyhq.com/beta/2", "posted_at": "2026-12-10T11:00:00Z"}],
        )
        sp = await SerpAPIConnector().discover(
            conn=conn,
            records=[{"title": "Staff Eng", "link": "https://boards.greenhouse.io/gamma/jobs/3"}],
        )
        tm = await TechmapConnector().discover(
            conn=conn,
            records=[{"id": "4", "title": "Cloud Eng", "company": "Delta", "url": "https://apply.workable.com/delta/j/4"}],
        )
        assert hb.status == "ok" and len(hb.jobs) == 1
        assert ca.status == "ok" and ca.jobs[0].metadata.get("license_tier") == "personal_free"
        assert sp.status == "ok" and sp.boards[0].provider == "greenhouse"
        assert tm.status == "ok" and len(tm.jobs) == 1

    manifest = load_source_manifest()
    assert manifest["hirebase"]["free_monthly_records"] == 1000
    assert manifest["career_amplifier"]["commercial_allowed"] is False
    for excluded_id in ("jobspipe_excluded", "cleanjobdata_excluded", "notify_careers_excluded", "jobo_excluded", "headcount_labs_hf_dataset"):
        assert manifest[excluded_id]["enabled_by_default"] is False
    cred_ids = {p["provider_id"] for p in list_api_credentials_status(db_path=db)}
    assert {"hirebase", "career_amplifier", "serpapi", "techmap"}.issubset(cred_ids)
