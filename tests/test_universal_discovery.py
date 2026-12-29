"""
Comprehensive Acceptance, Adapter, Connector & Dashboard Integration Tests
for AutoBot Universal ATS Discovery & Direct Application Engine (Phases 1-7).
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer
import pytest

from src.discovery.adapters.base import BaseJobSourceAdapter
from src.discovery.adapters.breezy import BreezyAdapter
from src.discovery.adapters.custom_site import CustomSiteAdapter
from src.discovery.adapters.enterprise_ats import ADPRecruitingAdapter, OracleRecruitingAdapter
from src.discovery.adapters.recruitee import RecruiteeAdapter
from src.discovery.adapters.rippling import RipplingAdapter
from src.discovery.adapters.workable import WorkableAdapter
from src.discovery.adapters.workday import WorkdayAdapter
from src.discovery.applications.form_detector import detect_form_in_html
from src.discovery.applications.form_resolver import ApplicationFormResolver
from src.discovery.applications.redirect_resolver import resolve_redirects_safely
from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.discovery.identity.url_normalizer import normalize_job_url
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.security import SSRFValidationError
from src.discovery.sources.datasets import (
    CareerScoutConnector,
    CommonCrawlConnector,
    LatmayConnector,
    PendingVerificationConnector,
    StoreSignalConnector,
)
from src.discovery.sources.external_apis import (
    BudgetGuard,
    HeadcountLabsConnector,
    TheirStackConnector,
)
from src.discovery.sources.hiring_signals import (
    HackerNewsConnector,
    PortalExternalLinksConnector,
    USAJobsConnector,
)
from src.discovery.sources.manifest import load_source_manifest, sync_manifest_to_db
from src.discovery.verification.job_status import classify_http_status
from src.discovery.verification.link_security import validate_public_http_url
from src.storage.db import get_db_connection, init_db
from src.web.server import create_app


def _mock_session(status: int = 200, json_data=None, text_data: str | None = None):
    resp = MagicMock()
    resp.status = status
    resp.headers = {}
    resp.connection = None
    resp.content = None
    if json_data is not None:
        resp.json = AsyncMock(return_value=json_data)
    if text_data is not None:
        resp.text = AsyncMock(return_value=text_data)
        resp.read = AsyncMock(return_value=text_data.encode("utf-8"))

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock()
    session.closed = False
    session.get = MagicMock(return_value=ctx)
    session.post = MagicMock(return_value=ctx)
    return session


# ── Acceptance Tests (Section 15) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_1_same_job_imported_from_ten_sources_creates_one_canonical_job(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    orch = DiscoveryOrchestrator(db_path=db_path)

    sources = [
        "linkedin", "headcount_labs", "theirstack", "fantastic_jobs", "common_crawl",
        "storesignal", "jobspy", "lever_api", "latmay", "openapply",
    ]
    with get_db_connection(db_path) as conn:
        for i, src in enumerate(sources):
            res = orch.deduplicator.upsert_canonical_job(
                conn,
                source_id=src,
                source_record_id=f"{src}-rec-1",
                company_name="Example Corp",
                title="Python Developer",
                job_url=f"https://jobs.lever.co/example/abc123?utm_source={src}",
                apply_url=f"https://jobs.lever.co/example/abc123/apply?utm_source={src}",
                ats_provider="lever",
                ats_tenant="example",
                ats_job_id="abc123",
            )
            assert (res["created"] is True) if i == 0 else (res["created"] is False)

        count = conn.execute("SELECT COUNT(*) FROM canonical_jobs").fetchone()[0]
        obs = conn.execute("SELECT COUNT(*) FROM canonical_job_sources").fetchone()[0]
        src_count = conn.execute("SELECT source_count FROM canonical_jobs").fetchone()[0]
        assert count == 1
        assert obs == 10
        assert src_count == 10


def test_2_same_ats_board_imported_100_times_creates_one_board_identity(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    init_db(db_path)
    dedup = CanonicalDeduplicator()
    with get_db_connection(db_path) as conn:
        cid = dedup.company_resolver.resolve_or_create(conn, "Acme", "acme.com")
        ids = {
            dedup.board_resolver.resolve_or_create(
                conn,
                company_id=cid,
                provider="greenhouse",
                tenant_key="acme",
                career_site_key="default",
                board_url="https://boards.greenhouse.io/acme",
            )
            for _ in range(100)
        }
        assert len(ids) == 1
        assert conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0] == 1


def test_3_concurrent_duplicate_ingestion_produces_no_duplicates(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    init_db(db_path)
    dedup = CanonicalDeduplicator()

    def _worker(idx: int):
        with get_db_connection(db_path) as conn:
            return dedup.upsert_canonical_job(
                conn,
                source_id=f"src_{idx % 4}",
                source_record_id=f"rec_{idx}",
                company_name="Concurrent Labs",
                title="Staff Engineer",
                job_url="https://jobs.ashbyhq.com/concurrent/role-777",
                apply_url="https://jobs.ashbyhq.com/concurrent/role-777/application",
                ats_provider="ashby",
                ats_tenant="concurrent",
                ats_job_id="role-777",
            )

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_worker, range(12)))

    with get_db_connection(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM canonical_jobs").fetchone()[0] == 1


def test_4_url_normalization_strips_tracking_preserves_job_ids():
    u1 = normalize_job_url("https://jobs.lever.co/example/abc123/apply/?utm_source=linkedin&utm_medium=social").canonical_url
    u2 = normalize_job_url("https://jobs.lever.co/example/abc123/apply?utm_source=indeed&ref=feed").canonical_url
    assert u1 == u2 == "https://jobs.lever.co/example/abc123/apply"

    gh1 = normalize_job_url("https://example.com/careers?gh_jid=98765&utm_source=x").canonical_url
    gh2 = normalize_job_url("https://example.com/careers?gh_jid=11111&utm_source=x").canonical_url
    assert gh1 != gh2
    assert "gh_jid=98765" in gh1


def test_5_identical_titles_different_requisitions_both_preserved(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    init_db(db_path)
    dedup = CanonicalDeduplicator()
    with get_db_connection(db_path) as conn:
        r1 = dedup.upsert_canonical_job(
            conn,
            source_id="workday",
            source_record_id="r1",
            company_name="MegaCorp",
            title="Software Engineer",
            job_url="https://megacorp.wd1.myworkdayjobs.com/External/job/REQ-1001",
            ats_provider="workday",
            ats_tenant="megacorp",
            ats_job_id="REQ-1001",
            requisition_id="REQ-1001",
        )
        r2 = dedup.upsert_canonical_job(
            conn,
            source_id="workday",
            source_record_id="r2",
            company_name="MegaCorp",
            title="Software Engineer",
            job_url="https://megacorp.wd1.myworkdayjobs.com/External/job/REQ-1002",
            ats_provider="workday",
            ats_tenant="megacorp",
            ats_job_id="REQ-1002",
            requisition_id="REQ-1002",
        )
        assert r1["job_id"] != r2["job_id"]
        assert conn.execute("SELECT COUNT(*) FROM canonical_jobs").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_6_to_11_and_16_form_verification_states_and_strict_rules(tmp_path):
    resolver = ApplicationFormResolver()

    # 6. Official form with mismatched job ID -> rejected (UNVERIFIED)
    mismatch = await resolver.resolve(
        job_url="https://boards.greenhouse.io/acme/jobs/12345",
        apply_url_hint="https://boards.greenhouse.io/acme/jobs/99999",
        expected_company_name="Acme",
        expected_job_id="12345",
    )
    assert mismatch.verification_status == "UNVERIFIED"
    assert mismatch.job_id_verified is False

    # 7. Expired application form -> EXPIRED and hidden from active jobs
    expired_det = detect_form_in_html("<html><body>Sorry, this job has expired and is no longer accepting applications.</body></html>")
    assert expired_det.status == "EXPIRED"

    db_path = str(tmp_path / "autobot.db")
    orch = DiscoveryOrchestrator(db_path=db_path)
    with get_db_connection(db_path) as conn:
        up = orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="greenhouse",
            source_record_id="exp-1",
            company_name="Acme",
            title="Closed Role",
            job_url="https://boards.greenhouse.io/acme/jobs/55555",
            ats_provider="greenhouse",
            ats_tenant="acme",
            ats_job_id="55555",
        )
        from src.discovery.applications.form_resolver import ResolvedApplication
        resolver.record_resolution(
            conn,
            up["job_id"],
            ResolvedApplication(
                form_url="https://boards.greenhouse.io/acme/jobs/55555",
                normalized_form_url="https://boards.greenhouse.io/acme/jobs/55555",
                provider="greenhouse",
                form_kind="closed",
                verification_status="EXPIRED",
                employer_verified=True,
                job_id_verified=True,
                reason="closed",
            ),
        )
    assert orch.get_canonical_jobs(strict_ats_only=True) == []

    # 8. Generic career homepage -> BOARD_ONLY (never accepted as an application form)
    generic = await resolver.resolve(
        job_url="https://example.com/careers",
        expected_company_name="Example",
        expected_company_domain="example.com",
    )
    assert generic.verification_status == "BOARD_ONLY"

    # 9. LinkedIn redirect to employer ATS -> extracts official ATS destination
    li_url = "https://www.linkedin.com/safety/go/?url=https%3A%2F%2Fjobs.lever.co%2Facme%2Frole-1%2Fapply"
    with patch("src.discovery.verification.link_security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        redir, _ = await resolve_redirects_safely(li_url, session=_mock_session(status=200), fetch_html=False)
    assert redir.final_url == "https://jobs.lever.co/acme/role-1/apply"

    # 10. Embedded application form -> FORM_EMBEDDED
    emb = detect_form_in_html('<div id="grnhse_app"></div><iframe src="https://boards.greenhouse.io/embed/job_app?for=acme"></iframe>', "https://acme.com/jobs/be")
    assert emb.status == "FORM_EMBEDDED"

    # 11. Workday requiring login -> AUTH_REQUIRED
    wd = await resolver.resolve(
        job_url="https://acme.wd1.myworkdayjobs.com/en-US/External/job/Engineer/JR100",
        provider_hint="workday",
        expected_company_name="Acme",
    )
    assert wd.verification_status == "AUTH_REQUIRED"

    # 16. Application verification never invokes HTTP POST (no real applications submitted)
    sess = _mock_session(status=200, text_data='<form id="apply"><input type="file" name="resume"/></form>')
    with patch("src.discovery.verification.link_security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        verified = await resolver.resolve(
            job_url="https://acme.com/jobs/backend-123",
            expected_company_name="Acme",
            expected_company_domain="acme.com",
            live_fetch=True,
            session=sess,
        )
    assert verified.verification_status == "FORM_EMBEDDED"
    assert sess.post.call_count == 0


def test_12_api_credit_limit_pauses_without_charging(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    init_db(db_path)
    guard = BudgetGuard()
    with get_db_connection(db_path) as conn:
        # TheirStack free monthly allowance = 350; consume 350
        ok1, _ = guard.can_consume(conn, "theirstack", requested_records=350)
        assert ok1 is True
        guard.record_usage(conn, "theirstack", records_retrieved=350)
        # Next request exceeds 350 and zero-spend default refuses billable request
        ok2, reason = guard.can_consume(conn, "theirstack", requested_records=1)
        assert ok2 is False
        assert "budget_paused_zero_spend" in reason


def test_13_temporary_provider_outage_does_not_mark_jobs_closed():
    assert classify_http_status(429, "Rate limit exceeded") == "BLOCKED"
    assert classify_http_status(403, "Access denied") == "BLOCKED"
    assert classify_http_status(503, "Service unavailable") == "UNVERIFIED"
    assert classify_http_status(404, "Not found") == "EXPIRED"


def test_14_malicious_or_private_network_urls_blocked():
    for bad in (
        "http://127.0.0.1:8000/jobs",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/careers",
        "file:///etc/passwd",
        "https://10.0.0.1/internal",
    ):
        with pytest.raises(SSRFValidationError):
            validate_public_http_url(bad, allow_http=True)


@pytest.mark.asyncio
async def test_15_importing_same_dataset_twice_produces_zero_new_duplicates(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    orch = DiscoveryOrchestrator(db_path=db_path)
    conn_res = await StoreSignalConnector().discover(
        records=[{"company": "Cloudflare", "ats": "greenhouse", "slug": "cloudflare", "board_url": "https://boards.greenhouse.io/cloudflare"}]
    )
    first = await orch.ingest_connector_result(conn_res)
    second = await orch.ingest_connector_result(conn_res)
    assert first["boards_created"] == 1
    assert second["boards_created"] == 0


# ── Expanded 24+ ATS Adapters & Custom Website Extractor ────────────────────


@pytest.mark.asyncio
async def test_all_25_ats_types_registered_and_parse_fixtures(tmp_path):
    engine = JobDiscoveryEngine(db_path=str(tmp_path / "autobot.db"))
    ats_types = [st for st in SourceType if st not in (SourceType.MANUAL, SourceType.USER_IMPORT)]
    assert len(ats_types) >= 60  # 59 ATS platforms + custom_website (expanded from 25)

    for st in ats_types:
        adapter = engine._get_adapter(JobSourceConfig(name="TestCo", source_type=st, board_token_or_slug="testco"))
        assert isinstance(adapter, BaseJobSourceAdapter)

    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        with patch("src.discovery.verification.link_security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
            wd_jobs = await WorkdayAdapter(JobSourceConfig(name="Acme", source_type=SourceType.WORKDAY, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data={"jobPostings": [{"title": "Principal SWE", "externalPath": "/job/NYC/Principal_JR99", "locationsText": "New York, NY", "bulletFields": ["JR99"]}]})
            )
            assert len(wd_jobs) == 1 and wd_jobs[0].raw_data["requisition_id"] == "JR99"

            wk_jobs = await WorkableAdapter(JobSourceConfig(name="Acme", source_type=SourceType.WORKABLE, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data={"name": "Acme", "jobs": [{"shortcode": "ABC12", "title": "Data Scientist", "telecommuting": True, "application_url": "https://apply.workable.com/acme/j/ABC12/apply/"}]})
            )
            assert len(wk_jobs) == 1 and wk_jobs[0].is_remote is True

            rec_jobs = await RecruiteeAdapter(JobSourceConfig(name="Acme", source_type=SourceType.RECRUITEE, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data={"offers": [{"id": 501, "title": "Go Engineer", "remote": True, "careers_apply_url": "https://acme.recruitee.com/o/go-eng/c/new"}]})
            )
            assert len(rec_jobs) == 1 and rec_jobs[0].application_url.endswith("/c/new")

            rip_jobs = await RipplingAdapter(JobSourceConfig(name="Acme", source_type=SourceType.RIPPLING, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(text_data='<a href="/acme/jobs/12345678-role">Security Engineer</a>')
            )
            assert len(rip_jobs) == 1

            br_jobs = await BreezyAdapter(JobSourceConfig(name="Acme", source_type=SourceType.BREEZY, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data=[{"id": "br-1", "name": "DevOps", "location": {"name": "Remote", "is_remote": True}, "url": "https://acme.breezy.hr/p/br-1"}])
            )
            assert len(br_jobs) == 1

            ora_jobs = await OracleRecruitingAdapter(JobSourceConfig(name="Acme", source_type=SourceType.ORACLE_RECRUITING, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data={"items": [{"requisitionList": [{"Id": "ORA-1", "Title": "Cloud Architect", "PrimaryLocation": "Austin, TX"}]}]})
            )
            assert len(ora_jobs) == 1 and ora_jobs[0].raw_data["auth_required"] is True

            adp_jobs = await ADPRecruitingAdapter(JobSourceConfig(name="Acme", source_type=SourceType.ADP_RECRUITING, board_token_or_slug="acme")).fetch_jobs(
                session=_mock_session(json_data={"jobRequisitions": [{"itemID": "ADP-1", "requisitionTitle": "Payroll Analyst"}]})
            )
            assert len(adp_jobs) == 1

            custom_html = """
            <html><head><script type="application/ld+json">
            {"@context":"https://schema.org","@type":"JobPosting","title":"Robotics Engineer","url":"https://customco.com/jobs/robotics-1","jobLocationType":"TELECOMMUTE","hiringOrganization":{"name":"CustomCo"},"description":"Build autonomous systems."}
            </script></head><body></body></html>
            """
            cust_jobs = await CustomSiteAdapter(
                JobSourceConfig(name="CustomCo", source_type=SourceType.CUSTOM_WEBSITE, board_token_or_slug="customco.com", base_url="https://customco.com/careers")
            ).fetch_jobs(session=_mock_session(text_data=custom_html))
            assert len(cust_jobs) == 1 and cust_jobs[0].is_remote is True


# ── Phase 3, 4, 6 Connectors, Manifest & Reversible Merges ──────────────────


@pytest.mark.asyncio
async def test_phase_3_4_6_connectors_manifest_and_reversible_merge(tmp_path):
    db_path = str(tmp_path / "autobot.db")
    orch = DiscoveryOrchestrator(db_path=db_path)
    synced = orch.sync_manifest()
    assert synced >= 30
    manifest = load_source_manifest()
    assert "storesignal" in manifest and "headcount_labs" in manifest and "hacker_news" in manifest

    # Pending verification explicit status
    pend = await PendingVerificationConnector(source_id="stillopen").discover()
    assert pend.status == "pending_verification"

    # Uncredentialed paid API pauses safely
    with patch.dict("os.environ", {}, clear=True):
        no_key = await HeadcountLabsConnector().discover()
        assert no_key.status == "skipped_credentials"
        no_usa = await USAJobsConnector().discover()
        assert no_usa.status == "skipped_credentials"

    # CareerScout, CommonCrawl, Latmay, HackerNews, PortalExternalLinks
    cs = await CareerScoutConnector().discover(
        html_by_url={"https://acme.com/": '<a href="https://boards.greenhouse.io/acme">Careers</a>'}
    )
    assert cs.boards and cs.boards[0].provider == "greenhouse"

    cc = await CommonCrawlConnector().discover(cdx_lines=['{"url": "https://jobs.ashbyhq.com/linear"}'])
    assert cc.boards and cc.boards[0].provider == "ashby"

    lat = await LatmayConnector().discover(records=[{"url": "https://jobs.lever.co/netlify", "company": "Netlify"}])
    assert lat.boards and lat.boards[0].provider == "lever"

    hn = await HackerNewsConnector().discover(comments=[{"id": 1, "text": "Acme AI | Remote | https://acme.ai/careers"}])
    assert hn.jobs and hn.jobs[0].signal_kind == "hiring_announcement"
    ing_hn = await orch.ingest_connector_result(hn)
    assert ing_hn["jobs_created"] == 0  # Hiring announcement queued, not published as verified vacancy!

    # Headcount Labs + TheirStack with conn budget tracking
    with get_db_connection(db_path) as conn:
        hcl = await HeadcountLabsConnector().discover(
            conn=conn,
            records=[{"id": "h1", "company_name": "Acme", "title": "Backend Engineer", "url": "https://jobs.lever.co/acme/be-1", "apply_url": "https://jobs.lever.co/acme/be-1/apply"}],
        )
        ts = await TheirStackConnector().discover(
            conn=conn,
            records=[{"id": "t1", "company": "Acme", "job_title": "Backend Engineer", "final_url": "https://jobs.lever.co/acme/be-1/apply"}],
        )
    await orch.ingest_connector_result(hcl)
    await orch.ingest_connector_result(ts)
    assert len(orch.get_canonical_jobs(strict_ats_only=True)) == 1

    # Reversible merge test
    with get_db_connection(db_path) as conn:
        j1 = orch.deduplicator.upsert_canonical_job(
            conn, source_id="a", source_record_id="1", company_name="Beta", title="SWE", job_url="https://beta.com/jobs/1", ats_job_id="1"
        )["job_id"]
        j2 = orch.deduplicator.upsert_canonical_job(
            conn, source_id="b", source_record_id="2", company_name="Beta", title="SWE II", job_url="https://beta.com/jobs/2", ats_job_id="2"
        )["job_id"]
        mid = orch.deduplicator.merge_jobs(conn, j2, j1)
        assert conn.execute("SELECT job_status FROM canonical_jobs WHERE job_id = ?", (j2,)).fetchone()[0] == "MERGED"
        assert orch.deduplicator.revert_merge(conn, mid) is True
        assert conn.execute("SELECT job_status FROM canonical_jobs WHERE job_id = ?", (j2,)).fetchone()[0] == "OPEN"

    # Portal external links
    pl = await PortalExternalLinksConnector().discover(
        records=[{"id": "li-1", "title": "SRE", "company": "Acme", "portal_url": "https://linkedin.com/jobs/view/9", "external_apply_url": "https://boards.greenhouse.io/acme/jobs/99"}]
    )
    assert pl.jobs and pl.jobs[0].apply_url_hint == "https://boards.greenhouse.io/acme/jobs/99"


@pytest.mark.asyncio
async def test_dashboard_universal_discovery_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "0")
    db_path = str(tmp_path / "web_test.db")
    monkeypatch.setenv("AUTOBOT_DB_PATH", db_path)
    monkeypatch.setenv("AUTOBOT_DISABLE_SCHEDULER", "1")
    init_db(db_path)

    app = create_app()
    async with TestClient(TestServer(app)) as client:
        for ep in (
            "/api/discovery/canonical-jobs",
            "/api/discovery/manifest",
            "/api/discovery/companies",
            "/api/discovery/boards",
            "/api/discovery/merges",
            "/api/discovery/verification-queue",
        ):
            r = await client.get(ep)
            assert r.status == 200

        r_res = await client.post("/api/discovery/resolve-url", json={"url": "https://jobs.lever.co/acme/role-1/apply", "company": "Acme"})
        assert r_res.status == 200
        body = await r_res.json()
        assert body["verification_status"] == "FORM_VERIFIED"
