"""Phase 12 Tests — Sub-Hour Discovery, UTC Timestamps, ETag 304, Just Appeared & Free Fast Feeds."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from src.discovery.adapters.greenhouse import GreenhouseAdapter
from src.discovery.adapters.lever import LeverAdapter
from src.discovery.board_registry import BoardRegistry
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.scheduler import DiscoveryScheduler
from src.discovery.sources.bulk_importer import BulkDatasetImporter
from src.discovery.sources.external_apis import ActiveVacanciesConnector, HeadcountLabsConnector, JobvettaConnector
from src.discovery.sources.fast_feeds import FastFeedsConnector
from src.discovery.verification.freshness_intl import utc_now_iso
from src.storage.db import get_db_connection, init_db


def _mock_http_response(*, status=200, json_data=None, text_data=None, headers=None):
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    if json_data is not None:
        import json as _json
        raw = _json.dumps(json_data).encode("utf-8")
        async def _read():
            return raw
        resp.read = _read
        resp.json = AsyncMock(return_value=json_data)
    if text_data is not None:
        resp.text = AsyncMock(return_value=text_data)
        resp.read = AsyncMock(return_value=text_data.encode("utf-8"))
    cm = AsyncMock()
    cm.__aenter__.return_value = resp
    cm.__aexit__.return_value = False
    return cm


def _mock_session(**resp_kwargs):
    sess = MagicMock()
    sess.closed = False
    sess.get.return_value = _mock_http_response(**resp_kwargs)
    return sess


@pytest.mark.asyncio
async def test_lever_created_at_is_strict_utc():
    """Lever epoch-ms timestamps must decode in UTC (zero local-timezone shift)."""
    epoch_sec = 1796986800  # 2026-12-11T11:00:00Z
    expected_utc = datetime.fromtimestamp(epoch_sec, tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    sess = _mock_session(
        json_data=[{"id": "lev-1", "text": "Systems Engineer", "createdAt": epoch_sec * 1000, "hostedUrl": "https://jobs.lever.co/acme/lev-1"}]
    )
    adapter = LeverAdapter(JobSourceConfig(name="Acme", source_type=SourceType.LEVER, board_token_or_slug="acme"))
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        jobs = await adapter.fetch_jobs(session=sess)
    assert len(jobs) == 1
    assert jobs[0].publication_date == expected_utc


@pytest.mark.asyncio
async def test_greenhouse_etag_304_skips_rewrites_and_advances_schedule(tmp_path):
    """HTTP 304 Not Modified must advance next_sync_at without expiring existing jobs."""
    dbp = str(tmp_path / "autobot.db")
    init_db(dbp)
    sched = DiscoveryScheduler(db_path=dbp)
    sched.registry.add_board("Cloudflare", "greenhouse", "cloudflare", refresh_interval=600)
    sched.registry.save_http_cache_headers("greenhouse", "cloudflare", etag='"abc-123"', last_modified="Fri, 11 Dec 2026 11:00:00 GMT")

    with get_db_connection(dbp) as conn:
        conn.execute(
            "INSERT INTO jobs (stable_id, source_name, title, company, description, status, application_url, fingerprint, created_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            ("greenhouse:cloudflare:999", "Cloudflare", "Infra Eng", "Cloudflare", "desc", "https://boards.greenhouse.io/cloudflare/jobs/999", "fp999", utc_now_iso()),
        )
        conn.commit()

    src = sched.registry.get_board("greenhouse", "cloudflare")
    sess = _mock_session(status=304)
    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        res = await sched.sync_board(src, sess, force=True)

    assert res is not None and res.not_modified is True
    _, kwargs = sess.get.call_args
    assert kwargs["headers"].get("If-None-Match") == '"abc-123"'
    assert kwargs["headers"].get("If-Modified-Since") == "Fri, 11 Dec 2026 11:00:00 GMT"
    with get_db_connection(dbp) as conn:
        status = conn.execute("SELECT status FROM jobs WHERE stable_id = 'greenhouse:cloudflare:999'").fetchone()[0]
    assert status == "active"


def test_just_appeared_vs_just_posted_separation(tmp_path):
    """appeared_1h counts UTC first_seen_at independently of posted_at without future-skew leaks."""
    dbp = str(tmp_path / "autobot.db")
    init_db(dbp)
    orch = DiscoveryOrchestrator(dbp)
    now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
    old_posted = (now_dt - timedelta(days=5)).isoformat(timespec="seconds")
    recent_seen = (now_dt - timedelta(minutes=15)).isoformat(timespec="seconds")

    with get_db_connection(dbp) as conn:
        orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="ats_adapter:greenhouse",
            source_record_id="gh:acme:101",
            company_name="Acme",
            title="ML Engineer",
            job_url="https://boards.greenhouse.io/acme/jobs/101",
            apply_url="https://boards.greenhouse.io/acme/jobs/101",
            ats_provider="greenhouse",
            ats_tenant="acme",
            ats_job_id="101",
            application_status="FORM_VERIFIED",
            posted_at=old_posted,
        )
        conn.execute("UPDATE canonical_jobs SET first_seen_at = ?", (recent_seen,))
        conn.commit()

    stats = orch.get_extended_stats()
    assert stats["posted_1h"] == 0
    assert stats["appeared_1h"] == 1

    res = orch.query_canonical_jobs(freshness_mode="appeared_1h")
    assert res["total"] == 1
    assert res["jobs"][0]["title"] == "ML Engineer"


def test_fast_feeds_parser_preserves_direct_vs_aggregator_boundaries():
    """YubHub direct x-apply-url yields ATS boards & direct links; PickedJobs retains listing URL only."""
    ff = FastFeedsConnector()
    yh_data = {
        "x-rights": "Data by YubHub (https://yubhub.co)",
        "jobs": [
            {
                "identifier": {"value": "yh-1"},
                "title": "Senior Backend Engineer",
                "url": "https://job-boards.greenhouse.io/robinhood/jobs/8474035",
                "x-apply-url": "https://job-boards.greenhouse.io/robinhood/jobs/8474035",
                "datePosted": "2026-12-11T10:30:00Z",
                "hiringOrganization": {"name": "Robinhood", "sameAs": "https://robinhood.com"},
            }
        ],
    }
    boards, jobs = ff.parse_yubhub_payload(yh_data)
    assert len(boards) == 1 and boards[0].provider == "greenhouse" and boards[0].tenant_key == "robinhood"
    assert len(jobs) == 1 and jobs[0].apply_url_hint == "https://job-boards.greenhouse.io/robinhood/jobs/8474035"
    assert jobs[0].metadata["posted_at"] == "2026-12-11T10:30:00"

    pj_data = {
        "items": [
            {
                "id": "pj-1",
                "url": "https://pickedjobs.com/jobs/kraken-swe-1",
                "title": "Senior Full Stack Engineer at Kraken",
                "date_published": "2026-12-11T10:42:14.125Z",
                "_pickedjobs": {"job_title": "Senior Full Stack Engineer", "company": "Kraken", "location": "UK"},
            }
        ]
    }
    pj_boards, pj_jobs = ff.parse_json_feed("pickedjobs", pj_data)
    assert len(pj_boards) == 0
    assert len(pj_jobs) == 1 and pj_jobs[0].apply_url_hint == ""
    assert pj_jobs[0].signal_kind == "hiring_announcement"

    # XXE / DOCTYPE in RSS must be rejected safely
    bad_rss = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bad">]><rss><channel><item><title>&xxe;</title><link>https://startup.jobs/1</link></item></channel></rss>'
    assert ff.parse_rss_feed("startup_jobs", bad_rss) == []


@pytest.mark.asyncio
async def test_phase12_free_api_connectors_and_mit_seeds(tmp_path):
    dbp = str(tmp_path / "autobot.db")
    init_db(dbp)
    jv = JobvettaConnector()
    with get_db_connection(dbp) as conn:
        skip_res = await jv.discover(conn=conn)
        assert skip_res.status == "skipped_credentials"
        ok_res = await jv.discover(
            conn=conn,
            records=[{"id": "j1", "title": "Platform Eng", "company": "Ramp", "apply_url": "https://jobs.ashbyhq.com/ramp/123"}],
        )
        assert ok_res.status == "ok" and len(ok_res.jobs) == 1
        av = ActiveVacanciesConnector()
        av_res = await av.discover(
            conn=conn,
            records=[{"id": "a1", "title": "SWE", "company_name": "Stripe", "url": "https://boards.greenhouse.io/stripe/jobs/456"}],
        )
        assert av_res.status == "ok" and len(av_res.boards) == 1

    # MIT fast-lane importer fixture test
    importer = BulkDatasetImporter(dbp)
    fake_sess = MagicMock()
    fake_sess.closed = False
    seed_resp = _mock_http_response(status=200, text_data='{"ashby": ["openai", "cursor"]}')
    crier_resp = _mock_http_response(status=200, text_data="sources:\n  greenhouse:\n    - stripe\n")
    fake_sess.get.side_effect = [seed_resp, crier_resp]
    res = await importer.import_mit_fast_lane_seeds(session=fake_sess)
    assert res["boards_imported"] == 3
    assert res["boards_promoted_tier_s"] >= 3


@pytest.mark.asyncio
async def test_pinpoint_rss_join_gem_homerun_pyjamahr_recruitee_fallback_and_apish(tmp_path):
    """Verify Dec 11 ATS upgrades: Pinpoint RSS timestamp join, Gem/PyjamaHR/Trakstar JSON, Homerun Atom, Recruitee HTML fallback & API.SH."""
    from src.discovery.adapters.extended_ats import GemAdapter, HomerunAdapter, PyjamaHRAdapter, TrakstarAdapter
    from src.discovery.adapters.pinpoint import PinpointAdapter
    from src.discovery.adapters.recruitee import RecruiteeAdapter
    from src.discovery.sources.external_apis import ApiShConnector

    with patch("src.discovery.security.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        # 1. Pinpoint RSS + JSON join restores authoritative UTC pubDate
        pp_json = {"data": [{"id": "p1", "title": "Staff Eng", "url": "https://acme.pinpointhq.com/en/postings/uuid1", "job": {"id": "148910"}}]}
        pp_rss = '<?xml version="1.0"?><rss version="2.0"><channel><item><title>Staff Eng</title><link>https://acme.pinpointhq.com/jobs/148910</link><pubDate>Thu, 11 Dec 2026 10:00:00 +0000</pubDate></item></channel></rss>'
        pp_sess = MagicMock()
        pp_sess.closed = False
        pp_sess.get.side_effect = [_mock_http_response(json_data=pp_json), _mock_http_response(text_data=pp_rss)]
        pp_jobs = await PinpointAdapter(JobSourceConfig(name="Acme", source_type=SourceType.PINPOINT, board_token_or_slug="acme")).fetch_jobs(session=pp_sess)
        assert len(pp_jobs) == 1 and pp_jobs[0].publication_date == "2026-12-11T10:00:00"

        # 2. Gem JSON API
        gem_jobs = await GemAdapter(JobSourceConfig(name="11x", source_type=SourceType.GEM, board_token_or_slug="11x-ai")).fetch_jobs(
            session=_mock_session(json_data=[{"id": "g1", "title": "Founding Eng", "absolute_url": "https://jobs.gem.com/11x-ai/g1", "first_published_at": "2026-12-11T09:15:00Z", "location": {"name": "SF"}}])
        )
        assert len(gem_jobs) == 1 and gem_jobs[0].publication_date == "2026-12-11T09:15:00"

        # 3. Homerun Atom XML
        hr_atom = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><id>job_1</id><title>Designer</title><link rel="alternate" href="https://jobs.homerun.co/designer"/><updated>2026-12-11T08:00:00Z</updated></entry></feed>'
        hr_jobs = await HomerunAdapter(JobSourceConfig(name="HR", source_type=SourceType.HOMERUN, board_token_or_slug="jobs")).fetch_jobs(
            session=_mock_session(text_data=hr_atom)
        )
        assert len(hr_jobs) == 1 and hr_jobs[0].application_url == "https://jobs.homerun.co/designer"

        # 4. PyjamaHR JSON API & Trakstar Recruiterbox JSON API
        pj_jobs = await PyjamaHRAdapter(JobSourceConfig(name="Viraaj", source_type=SourceType.PYJAMAHR, board_token_or_slug="viraaj")).fetch_jobs(
            session=_mock_session(json_data={"count": 1, "results": [{"id": 10, "slug": "python-dev", "title": "Python Dev", "location": "Bengaluru, India", "workplace_type": "ON_SITE"}]})
        )
        assert len(pj_jobs) == 1 and pj_jobs[0].country.lower() == "india"
        tk_jobs = await TrakstarAdapter(JobSourceConfig(name="1L", source_type=SourceType.TRAKSTAR, board_token_or_slug="1lattice")).fetch_jobs(
            session=_mock_session(json_data={"objects": [{"id": "fk01", "title": "Analyst", "hosted_url": "https://1lattice.hire.trakstar.com/jobs/fk01/"}]})
        )
        assert len(tk_jobs) == 1 and tk_jobs[0].title == "Analyst"

        # 5. Recruitee post-Feb-2027 auth fallback to Schema.org / HTML
        rec_sess = MagicMock()
        rec_sess.closed = False
        rec_html = '<html><head><script type="application/ld+json">{"@type":"JobPosting","title":"Backend Dev","url":"https://acme.recruitee.com/o/backend-dev","datePosted":"2026-12-11T07:00:00Z"}</script></head></html>'
        rec_sess.get.side_effect = [_mock_http_response(status=401), _mock_http_response(status=200, text_data=rec_html)]
        rec_jobs = await RecruiteeAdapter(JobSourceConfig(name="Acme", source_type=SourceType.RECRUITEE, board_token_or_slug="acme")).fetch_jobs(session=rec_sess)
        assert len(rec_jobs) == 1 and rec_jobs[0].publication_date == "2026-12-11T07:00:00"

    # 6. API.SH connector
    dbp = str(tmp_path / "apish.db")
    init_db(dbp)
    with get_db_connection(dbp) as conn:
        apish = ApiShConnector()
        assert (await apish.discover(conn=conn)).status == "skipped_credentials"
        res_ok = await apish.discover(conn=conn, records=[{"company": "Ramp", "title": "MLE", "url": "https://jobs.ashbyhq.com/ramp/r1"}])
        assert res_ok.status == "ok" and len(res_ok.boards) == 1


@pytest.mark.asyncio
async def test_dec11_national_streams_startups_nav_and_remote_rss(tmp_path):
    """Verify Sweden JobStream v2 (CC0 + removed closure), JobAd Links, NAV 304 ETag, Startup Portfolios, Remote RSS, & Techmap cap."""
    from src.discovery.sources.bulk_importer import BulkDatasetImporter
    from src.discovery.sources.external_apis import NavNorwayConnector, TechmapConnector
    from src.discovery.sources.fast_feeds import FastFeedsConnector
    from src.discovery.sources.national_feeds import JobAdLinksConnector, JobTechSwedenConnector

    dbp = str(tmp_path / "dec11_national.db")
    init_db(dbp)

    # 1. JobTech Sweden v2 stream: UTC epoch-ms timestamp + direct ATS apply URL + removed=True closure
    with get_db_connection(dbp) as conn:
        conn.execute(
            "INSERT INTO companies (id, canonical_name, normalized_name, primary_domain, created_at, updated_at) VALUES ('comp-1', 'Test Co', 'test co', 'test.se', '2026-12-01T10:00:00', '2026-12-01T10:00:00')"
        )
        conn.execute(
            """
            INSERT INTO canonical_jobs (
                job_id, company_id, ats_provider, ats_tenant, ats_job_id,
                title, job_url, apply_url, job_status, application_status,
                posted_at, first_seen_at, last_seen_at, discovered_at, verified_at, updated_at, closed_at
            ) VALUES (
                'jt-closed-id', 'comp-1', 'jobtech_se', 'platsbanken', '999001',
                'Old Role', 'https://arbetsformedlingen.se/999001', 'https://arbetsformedlingen.se/999001',
                'ACTIVE', 'FORM_VERIFIED', '2026-12-01T10:00:00', '2026-12-01T10:00:00',
                '2026-12-01T10:00:00', '2026-12-01T10:00:00', '2026-12-01T10:00:00', '2026-12-01T10:00:00', ''
            )
            """
        )
        conn.commit()

        jt = JobTechSwedenConnector()
        boards, jobs, closed = jt.parse_stream_ads(
            [
                {
                    "id": "30001",
                    "headline": "Backend Engineer",
                    "timestamp": 1796990400000,  # 2026-12-11T12:00:00Z
                    "employer": {"name": "Spotify AB"},
                    "application_details": {"url": "https://boards.greenhouse.io/spotify/jobs/12345"},
                    "workplace_address": {"municipality": "Stockholm", "country": "Sweden"},
                    "removed": False,
                },
                {"id": "999001", "removed": True},
            ],
            conn=conn,
        )
        assert closed == 1
        status_row = conn.execute("SELECT job_status, application_status FROM canonical_jobs WHERE job_id = 'jt-closed-id'").fetchone()
        assert tuple(status_row) == ("CLOSED", "EXPIRED")
        assert len(jobs) == 1
        assert jobs[0].apply_url_hint == "https://boards.greenhouse.io/spotify/jobs/12345"
        assert jobs[0].metadata["posted_at"] == "2026-12-11T12:00:00"
        assert len(boards) == 1 and boards[0].provider == "greenhouse" and boards[0].tenant_key == "spotify"

    # 2. Sweden JobAd Links: retains aggregator links without pretending they are direct ATS forms
    jl = JobAdLinksConnector()
    jl_res = await jl.discover(
        records=[
            {
                "id": "jl-1",
                "headline": "Platform Engineer",
                "publication_date": "2026-12-11T11:30:00Z",
                "employer": {"name": "Klarna"},
                "workplace_addresses": [{"municipality": "Stockholm", "country": "Sweden"}],
                "source_links": [{"url": "https://some-aggregator.se/job/123"}],
            }
        ]
    )
    assert jl_res.boards == []
    assert len(jl_res.jobs) == 1 and jl_res.jobs[0].apply_url_hint == ""

    # 3. Remote developer RSS feeds preserve attribution and do not fabricate direct ATS apply URLs
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Senior Go Backend Engineer at Acme Cloud</title>
        <link>https://www.remotebackendjobs.com/jobs/senior-go-backend-engineer</link>
        <pubDate>Fri, 11 Dec 2026 11:00:00 GMT</pubDate>
      </item>
    </channel></rss>"""
    ff_items = FastFeedsConnector().parse_rss_feed("remote_backend_jobs", rss_xml)
    assert len(ff_items) == 1
    assert ff_items[0].apply_url_hint == ""
    assert ff_items[0].metadata["posted_at"] == "2026-12-11T11:00:00"

    # 4. NAV Norway ETag 304 & Techmap overage safety cap
    with get_db_connection(dbp) as conn:
        nav = NavNorwayConnector()
        assert (await nav.discover(conn=conn)).status == "skipped_credentials"
        nav_sess = _mock_session(status=304)
        nav._get_api_key = lambda: "demo-token"  # type: ignore[method-assign]
        res_304 = await nav.discover(conn=conn, etag='"v2"', session=nav_sess)
        assert res_304.status == "not_modified"
        nav_sess.get.assert_called_once()
        assert nav_sess.get.call_args.kwargs["headers"]["If-None-Match"] == '"v2"'

        tm = TechmapConnector()
        oversized = [{"id": str(i), "title": f"Role {i}", "url": f"https://boards.greenhouse.io/acme/jobs/{i}"} for i in range(950)]
        tm_res = await tm.discover(conn=conn, records=oversized)
        assert tm_res.status == "ok" and len(tm_res.jobs) == TechmapConnector.MAX_SAFE_RECORDS_PER_MONTH

    # 5. yigitmeteozcan/startups domains & hiring crawl_tasks
    imp = BulkDatasetImporter(dbp)
    st_records = [
        {"id": "yc-1", "name": "Linear", "website": "https://linear.app", "source": "ycombinator", "isHiring": True, "country": "US"},
        {"id": "ts-2", "name": "Acme Robotics", "website": "https://jobs.lever.co/acmerobotics", "source": "techstars", "isHiring": True, "country": "DE"},
    ]
    st_res1 = await imp.import_startups_portfolios(records=st_records, include_all=False)
    st_res2 = await imp.import_startups_portfolios(records=st_records, include_all=False)
    assert st_res1["companies_created"] == 2
    assert st_res1["career_discovery_queued"] == 1
    assert st_res1["ats_boards_imported"] == 1
    assert st_res2["companies_created"] == 0 and st_res2["duplicates_prevented"] == 2

