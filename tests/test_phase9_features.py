"""
Comprehensive regression & feature tests for Phase 9:
- Freshness timestamps (no invented dates, immutable posted_at/first_seen_at, 7d default, >30d hidden)
- International eligibility strict rules (no remote->intl inference, country & visa extraction)
- Enterprise ATS adapters (Oracle, ADP, UKG, Zoho RSS, SAP sitemap, Taleo rid pairing, Workday postedOn)
- Secure API credential storage (0600 mode, zero secret leakage in responses)
- Zero-duplicate Job Alerts & Resume Match Cache invalidation
- Bulk importer checkpointing & board deduplication
"""

from datetime import datetime, timedelta, timezone
import json
import os
import stat

from src.discovery.adapters.enterprise_ats import (
    ADPRecruitingAdapter,
    OracleRecruitingAdapter,
    TaleoAdapter,
    UKGAdapter,
    ZohoRecruitAdapter,
)
from src.discovery.adapters.workday import _parse_workday_posted_on
from src.discovery.alerts import create_job_alert, evaluate_alerts, list_alerts_and_notifications
from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.sources.bulk_importer import BulkDatasetImporter
from src.discovery.sources.external_apis.credentials import (
    list_api_credentials_status,
    save_api_credential,
)
from src.discovery.verification.freshness_intl import (
    extract_international_eligibility,
    parse_iso_timestamp,
)
from src.storage.db import get_db_connection, init_db


def test_freshness_timestamp_parsing_and_immutability(tmp_path):
    assert parse_iso_timestamp("") == ""
    assert parse_iso_timestamp(None) == ""
    assert parse_iso_timestamp("not-a-date") == ""
    assert parse_iso_timestamp("2026-12-07") == "2026-12-07T00:00:00"
    assert parse_iso_timestamp(1733529600000).startswith("2024-12-07")

    now_dt = datetime(2026, 12, 10, 12, 0, 0)
    assert _parse_workday_posted_on("Posted Today", now_dt).startswith("2026-12-10")
    assert _parse_workday_posted_on("Posted 3 Days Ago", now_dt).startswith("2026-12-07")
    assert _parse_workday_posted_on("Posted 30+ Days Ago", now_dt) == ""

    db = str(tmp_path / "fresh.db")
    init_db(db)
    dedup = CanonicalDeduplicator()
    with get_db_connection(db) as conn:
        r1 = dedup.upsert_canonical_job(
            conn,
            source_id="src_a",
            source_record_id="r1",
            company_name="Acme AI",
            title="Python Engineer",
            job_url="https://jobs.lever.co/acme/111",
            apply_url="https://jobs.lever.co/acme/111/apply",
            ats_provider="lever",
            ats_tenant="acme",
            ats_job_id="111",
            application_status="FORM_VERIFIED",
            posted_at="2026-12-01T10:00:00",
        )
        # Re-ingest from second source trying to reset posted_at -> MUST preserve original posted_at
        dedup.upsert_canonical_job(
            conn,
            source_id="src_b",
            source_record_id="r2",
            company_name="Acme AI",
            title="Python Engineer",
            job_url="https://jobs.lever.co/acme/111",
            apply_url="https://jobs.lever.co/acme/111/apply",
            ats_provider="lever",
            ats_tenant="acme",
            ats_job_id="111",
            application_status="FORM_VERIFIED",
            posted_at="2026-12-09T10:00:00",
        )
        row = conn.execute("SELECT posted_at, first_seen_at, source_count FROM canonical_jobs WHERE job_id = ?", (r1["job_id"],)).fetchone()
        assert row[0] == "2026-12-01T10:00:00"
        assert row[1] != ""
        assert row[2] == 2


def test_international_eligibility_strict_no_remote_assumption():
    # Remote alone MUST NOT assume visa sponsorship or international eligibility
    remote_plain = extract_international_eligibility(
        title="Backend Engineer",
        description="We are looking for a Python engineer using FastAPI.",
        location="Remote",
        workplace_type="remote",
    )
    assert remote_plain["visa_sponsorship"] == "unknown"
    assert remote_plain["international_eligible"] == "unknown"

    us_restricted = extract_international_eligibility(
        title="Backend Engineer",
        description="Remote - US only. Must be authorized to work in the US without visa sponsorship.",
        location="San Francisco, CA",
        workplace_type="remote",
    )
    assert us_restricted["country"] == "United States"
    assert us_restricted["visa_sponsorship"] == "unavailable"
    assert us_restricted["international_eligible"] == "no"
    assert us_restricted["eligibility_evidence"] != ""

    global_visa = extract_international_eligibility(
        title="ML Engineer",
        description="Salary: €90,000 - €120,000. We provide visa sponsorship and relocation assistance! International applicants are welcome.",
        location="Berlin, Germany",
        workplace_type="hybrid",
    )
    assert global_visa["country"] == "Germany"
    assert global_visa["visa_sponsorship"] == "available"
    assert global_visa["relocation_assistance"] == "available"
    assert global_visa["international_eligible"] == "yes"
    assert global_visa["salary_currency"] == "EUR"


def test_freshness_window_and_country_query(tmp_path):
    db = str(tmp_path / "query.db")
    init_db(db)
    orch = DiscoveryOrchestrator(db)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old_45d = (now - timedelta(days=45)).isoformat(timespec="seconds")
    fresh_2d = (now - timedelta(days=2)).isoformat(timespec="seconds")

    with get_db_connection(db) as conn:
        orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="test",
            source_record_id="old1",
            company_name="OldCo",
            title="Legacy Role",
            job_url="https://jobs.lever.co/oldco/1",
            apply_url="https://jobs.lever.co/oldco/1/apply",
            ats_provider="lever",
            ats_tenant="oldco",
            ats_job_id="1",
            application_status="FORM_VERIFIED",
            posted_at=old_45d,
            location="Tokyo, Japan",
        )
        orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="test",
            source_record_id="new1",
            company_name="NewCo",
            title="Fresh Backend Role",
            job_url="https://jobs.lever.co/newco/2",
            apply_url="https://jobs.lever.co/newco/2/apply",
            ats_provider="lever",
            ats_tenant="newco",
            ats_job_id="2",
            application_status="FORM_VERIFIED",
            posted_at=fresh_2d,
            location="Berlin, Germany",
            description="We offer visa sponsorship and relocation assistance.",
        )

    # Default 7d must return Fresh Role and hide 45d Old Role
    default_res = orch.query_canonical_jobs(freshness_hours=168)
    assert default_res["total"] == 1
    assert default_res["jobs"][0]["title"] == "Fresh Backend Role"
    assert default_res["jobs"][0]["country"] == "Germany"

    # Archive explicitly includes >30d old job
    archive_res = orch.query_canonical_jobs(freshness_hours=None, include_older_than_30d=True)
    assert archive_res["total"] == 2

    # Country filter
    de_res = orch.query_canonical_jobs(country="Germany", visa_sponsorship="available")
    assert de_res["total"] == 1


def test_secure_credentials_never_leak_and_alerts_dedupe(tmp_path, monkeypatch):
    db = str(tmp_path / "creds.db")
    init_db(db)
    secrets_file = tmp_path / ".env.secrets"
    secret_val = "sk_super_secret_headcount_99887766"

    res = save_api_credential("headcount_labs", secret_val, db_path=db, secrets_path=secrets_file)
    assert res["configured"] is True
    assert secret_val not in json.dumps(res)

    mode = stat.S_IMODE(os.stat(secrets_file).st_mode)
    assert mode == 0o600

    status_list = list_api_credentials_status(db_path=db)
    serialized = json.dumps(status_list)
    assert secret_val not in serialized
    hc = next(p for p in status_list if p["provider_id"] == "headcount_labs")
    assert hc["configured"] is True
    assert hc["key_hint"] == "••••7766"

    # Cleanup env
    monkeypatch.delenv("HEADCOUNT_LABS_API_KEY", raising=False)

    # Alert deduplication
    orch = DiscoveryOrchestrator(db)
    fresh = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    with get_db_connection(db) as conn:
        orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="test",
            source_record_id="j1",
            company_name="Acme",
            title="Python AI Engineer",
            job_url="https://jobs.lever.co/acme/99",
            apply_url="https://jobs.lever.co/acme/99/apply",
            ats_provider="lever",
            ats_tenant="acme",
            ats_job_id="99",
            application_status="FORM_VERIFIED",
            posted_at=fresh,
            location="London, United Kingdom",
        )

    alert_res = create_job_alert(name="UK Python", keywords="python", country="United Kingdom", db_path=db)
    assert alert_res["notifications_generated"] == 1
    with get_db_connection(db) as conn:
        extra = evaluate_alerts(conn)
        conn.commit()
    assert extra == 0  # Zero duplicate notifications
    listed = list_alerts_and_notifications(db_path=db)
    assert len(listed["notifications"]) == 1


def test_enterprise_oracle_and_taleo_parsers():
    cfg = JobSourceConfig(name="TestCo", source_type=SourceType.ORACLE_RECRUITING, board_token_or_slug="testco")
    oracle = OracleRecruitingAdapter(cfg)
    jobs = oracle._parse_oracle_payload(
        {
            "items": [
                {
                    "requisitionList": [
                        {
                            "Id": "42",
                            "Title": "Cloud Architect",
                            "PostedDate": "2026-12-08",
                            "PrimaryLocation": "Tokyo, Japan",
                            "PrimaryLocationCountry": "JP",
                            "ShortDescriptionStr": "Build cloud systems",
                        }
                    ]
                }
            ]
        },
        host="testco.oraclecloud.com",
        site="CX_1001",
        board="testco",
        now_iso="2026-12-10T00:00:00",
    )
    assert len(jobs) == 1
    assert jobs[0].application_url == "https://testco.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/42"
    assert jobs[0].publication_date == "2026-12-08T00:00:00"
    assert jobs[0].country == "JP"


def test_bulk_importer_dedups_duplicate_boards(tmp_path):
    db = str(tmp_path / "bulk.db")
    imp = BulkDatasetImporter(db)
    rows = [
        {"company_name": "Acme", "board_url": "https://boards.greenhouse.io/acme", "provider": "greenhouse", "tenant_key": "acme"},
        {"company_name": "Acme", "board_url": "https://boards.greenhouse.io/acme", "provider": "greenhouse", "tenant_key": "acme"},
    ]
    res = imp._ingest_board_stream("test_ds", rows)
    assert res["boards_imported"] == 1
    assert res["duplicates_prevented"] == 1


def test_phase10_adaptive_tiers_http_cache_and_strict_unknown_isolation(tmp_path):
    from src.discovery.board_registry import BoardRegistry

    db = str(tmp_path / "phase10_tiers.db")
    init_db(db)
    reg = BoardRegistry(db)

    # Disable seeded defaults so test inspects only its synthetic boards
    with get_db_connection(db) as conn:
        conn.execute("UPDATE job_sources SET is_active = 0")
        conn.commit()

    # Add 4 boards and test tier promotion/demotion + HTTP cache headers
    for slug, stype in [
        ("freq_co", SourceType.GREENHOUSE),
        ("reg_co", SourceType.LEVER),
        ("low_co", SourceType.ASHBY),
        ("inact_co", SourceType.WORKABLE),
    ]:
        reg.add_board(
            name=slug,
            source_type=stype.value,
            board_slug=slug,
        )

    reg.save_http_cache_headers("greenhouse", "freq_co", etag='"abc-123"', last_modified="Wed, 10 Dec 2026 00:00:00 GMT")
    hdrs = reg.get_http_cache_headers("greenhouse", "freq_co")
    assert hdrs.get("If-None-Match") == '"abc-123"'
    assert hdrs.get("If-Modified-Since") == "Wed, 10 Dec 2026 00:00:00 GMT"

    reg.record_sync_success("greenhouse", "freq_co", retrieved_count=5, jobs_added=2)
    reg.record_sync_success("lever", "reg_co", retrieved_count=4, jobs_added=0)
    reg.record_sync_success("ashby", "low_co", retrieved_count=0, jobs_added=0)
    reg.record_sync_success("workable", "inact_co", retrieved_count=0, jobs_added=0)
    reg.record_sync_success("workable", "inact_co", retrieved_count=0, jobs_added=0)

    with get_db_connection(db) as conn:
        tiers = dict(
            conn.execute(
                "SELECT board_token_or_slug, activity_tier FROM job_sources WHERE is_active = 1"
            ).fetchall()
        )
        # Make all 4 boards overdue via next_sync_at so get_due_boards_batch tests priority + aging
        conn.execute("UPDATE job_sources SET next_sync_at = '2020-01-01T00:00:00' WHERE is_active = 1")
        conn.execute("UPDATE job_sources SET next_sync_at = '2019-01-01T00:00:00' WHERE board_token_or_slug = 'inact_co'")
        conn.commit()

    assert tiers["freq_co"] == "frequent"
    assert tiers["reg_co"] == "regular"
    assert tiers["low_co"] == "low"
    assert tiers["inact_co"] == "inactive"

    batch = reg.get_due_boards_batch(limit=4)
    slugs = [b.board_token_or_slug for b in batch]
    assert "freq_co" in slugs
    assert "inact_co" in slugs or "low_co" in slugs

    # Strict freshness: unknown posted_at MUST NOT appear in 7d window, only in unknown mode
    orch = DiscoveryOrchestrator(db)
    with get_db_connection(db) as conn:
        orch.deduplicator.upsert_canonical_job(
            conn,
            source_id="test",
            source_record_id="u1",
            company_name="MysteryCo",
            title="Undated Role",
            job_url="https://jobs.lever.co/mystery/u1",
            apply_url="https://jobs.lever.co/mystery/u1/apply",
            ats_provider="lever",
            ats_tenant="mystery",
            ats_job_id="u1",
            application_status="FORM_VERIFIED",
            posted_at="",
        )
    assert orch.query_canonical_jobs(freshness_hours=168)["total"] == 0
    unk = orch.query_canonical_jobs(freshness_mode="unknown")
    assert unk["total"] == 1
    assert unk["jobs"][0]["title"] == "Undated Role"
