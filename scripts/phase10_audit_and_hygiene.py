"""
Phase 10 Registry Hygiene, Authoritative Timestamp Backfill, Dedup Audit & Exact Metrics.
- Extracts ONLY authoritative posting timestamps from existing `jobs.raw_data` (never updated_at edits).
- Quarantines malformed board slugs (e.g. URL-encoded '%2410.2k', 'embed', 'v1').
- Measures Discovered vs Live-Verified companies and boards.
- Audits missed duplicates & multi-source merges across canonical_jobs.
- Stores HuggingFace commit SHAs in ingestion_checkpoints.etag & audits remaining manifest entries.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

from huggingface_hub import HfApi

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.verification.freshness_intl import parse_iso_timestamp
from src.storage.db import get_db_connection, get_db_path, init_db

INVALID_TENANTS = {"", "default", "embed", "v1", "v2", "v3", "jobs", "careers", "apply", "search", "undefined", "null"}
SLUG_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._\-/]{0,95}$")


def main() -> None:
    db = get_db_path()
    init_db(db)

    with get_db_connection(db) as conn:
        # 1. Backfill authoritative posted_at from jobs.raw_data ONLY where posted_at == ''
        rows = conn.execute(
            """
            SELECT cj.job_id, j.raw_data
            FROM canonical_jobs cj
            JOIN jobs j ON (cj.legacy_job_id = j.id OR (cj.ats_provider || ':' || cj.ats_tenant || ':' || cj.ats_job_id) = j.stable_id)
            WHERE cj.posted_at = '' AND j.raw_data != '' AND j.raw_data != '{}'
            """
        ).fetchall()

        posted_updates = []
        for jid, raw_str in rows:
            try:
                d = json.loads(raw_str)
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            raw_pub = (
                d.get("first_published")
                or d.get("publishedAt")
                or d.get("published_at")
                or d.get("published_date")
                or d.get("published")
                or d.get("published_on")
                or d.get("releasedDate")
                or d.get("createdAt")
                or d.get("created_at")
                or d.get("PostedDate")
                or d.get("postDate")
                or d.get("pubDate")
                or d.get("datePosted")
                or ""
            )
            iso_pub = parse_iso_timestamp(raw_pub)
            if iso_pub:
                posted_updates.append((iso_pub, jid))

        if posted_updates:
            conn.executemany(
                "UPDATE canonical_jobs SET posted_at = ? WHERE job_id = ? AND posted_at = ''",
                posted_updates,
            )
            conn.commit()

        # 2. Quarantine malformed ATS board slugs
        bad_js_ids = []
        for row_id, st, slug in conn.execute("SELECT id, source_type, board_token_or_slug FROM job_sources").fetchall():
            s = (slug or "").strip()
            if "%" in s or s.lower() in INVALID_TENANTS or not SLUG_RE.match(s):
                bad_js_ids.append((row_id,))
        if bad_js_ids:
            conn.executemany(
                "UPDATE job_sources SET is_active = 0, status = 'malformed_slug' WHERE id = ?",
                bad_js_ids,
            )

        bad_board_ids = []
        for bid, prov, tenant in conn.execute("SELECT id, provider, tenant_key FROM ats_boards WHERE status = 'active'").fetchall():
            t = (tenant or "").strip()
            if "%" in t or t.lower() in INVALID_TENANTS or len(t) > 100:
                bad_board_ids.append((bid,))
        if bad_board_ids:
            conn.executemany("UPDATE ats_boards SET status = 'malformed' WHERE id = ?", bad_board_ids)
        conn.commit()

        # 3. Record live HF revision SHAs + remaining manifest statuses
        try:
            api = HfApi()
            ss_sha = str(api.dataset_info("storesignalhq/ats-job-boards").sha or "")
            lm_sha = str(api.dataset_info("latmay/ats-career-page-urls").sha or "")
            if ss_sha:
                conn.execute("UPDATE ingestion_checkpoints SET etag = ? WHERE source_id = 'storesignal'", (ss_sha,))
            if lm_sha:
                conn.execute("UPDATE ingestion_checkpoints SET etag = ? WHERE source_id = 'latmay'", (lm_sha,))
        except Exception:
            ss_sha = lm_sha = ""

        now = datetime.now().isoformat()
        for sid, status_str, msg in [
            ("axmaier_ats_jobs", "code_reference_only", "Python scraping library reference without standalone board catalog"),
            ("stillopen", "pending_verification", "No verified official dataset URL configured"),
            ("university_portals", "seeded_connector_ready", "Supports domain-seeded university career extraction"),
            ("vc_portfolios", "seeded_connector_ready", "Supports VC portfolio career domain discovery"),
            ("company_blogs", "seeded_connector_ready", "Supports company hiring blog announcements"),
            ("portal_links", "operational_on_imports", "Active external apply URL extraction across LinkedIn/portal imports"),
        ]:
            conn.execute(
                """
                INSERT INTO ingestion_checkpoints (
                    source_id, cursor_or_offset, etag, total_processed, imported_count,
                    rejected_count, duplicate_count, verified_count, unresolved_count,
                    stats_json, last_status, updated_at
                ) VALUES (?, '0', '', 0, 0, 0, 0, 0, 0, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    stats_json = excluded.stats_json,
                    last_status = excluded.last_status,
                    updated_at = excluded.updated_at
                """,
                (sid, json.dumps({"note": msg}), status_str, now),
            )
        conn.commit()

        # 4. Canonical Entity Hygiene & Dedup Audits
        total_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
        verified_companies_with_jobs = conn.execute(
            "SELECT COUNT(DISTINCT company_id) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED') AND company_id IS NOT NULL"
        ).fetchone()[0]
        companies_with_valid_domain = conn.execute(
            "SELECT COUNT(*) FROM companies WHERE primary_domain != ''"
        ).fetchone()[0]

        total_boards = conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0]
        active_clean_boards = conn.execute("SELECT COUNT(*) FROM ats_boards WHERE status = 'active'").fetchone()[0]
        malformed_boards = conn.execute("SELECT COUNT(*) FROM ats_boards WHERE status = 'malformed'").fetchone()[0]
        verified_live_boards = conn.execute(
            """
            SELECT COUNT(DISTINCT ats_provider || ':' || ats_tenant)
            FROM canonical_jobs
            WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
            """
        ).fetchone()[0]
        active_polling_sources = conn.execute("SELECT COUNT(*) FROM job_sources WHERE is_active = 1").fetchone()[0]
        malformed_js = conn.execute("SELECT COUNT(*) FROM job_sources WHERE status = 'malformed_slug'").fetchone()[0]

        # Exact missed duplicate checks on OPEN canonical jobs
        dup_exact_apply = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT apply_url, COUNT(*) c FROM canonical_jobs
                WHERE job_status = 'OPEN' AND apply_url != ''
                GROUP BY apply_url HAVING c > 1
            )
            """
        ).fetchone()[0]
        dup_exact_ats_id = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT ats_provider, ats_tenant, ats_job_id, COUNT(*) c FROM canonical_jobs
                WHERE job_status = 'OPEN' AND ats_job_id != ''
                GROUP BY ats_provider, ats_tenant, ats_job_id HAVING c > 1
            )
            """
        ).fetchone()[0]
        same_title_diff_req = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT company_id, LOWER(title), COUNT(*) c FROM canonical_jobs
                WHERE job_status = 'OPEN' AND company_id IS NOT NULL
                GROUP BY company_id, LOWER(title) HAVING c > 1
            )
            """
        ).fetchone()[0]
        multi_source_jobs = conn.execute("SELECT COUNT(*) FROM canonical_jobs WHERE source_count > 1").fetchone()[0]
        merge_events = conn.execute("SELECT COUNT(*) FROM job_merge_history").fetchone()[0]

        # 5. Country & International breakdown
        top_countries = [
            {"country": r[0] or "Unspecified", "count": r[1]}
            for r in conn.execute(
                """
                SELECT CASE WHEN country = '' THEN 'Unspecified' ELSE country END AS c, COUNT(*)
                FROM canonical_jobs
                WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                GROUP BY c ORDER BY COUNT(*) DESC LIMIT 30
                """
            ).fetchall()
        ]
        now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
        cut_7d = (now_dt - timedelta(days=7)).isoformat(timespec="seconds")
        top_countries_7d = [
            {"country": r[0] or "Unspecified", "count": r[1]}
            for r in conn.execute(
                """
                SELECT CASE WHEN country = '' THEN 'Unspecified' ELSE country END AS c, COUNT(*)
                FROM canonical_jobs
                WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                  AND posted_at != '' AND posted_at >= ?
                GROUP BY c ORDER BY COUNT(*) DESC LIMIT 20
                """,
                (cut_7d,),
            ).fetchall()
        ]
        ww_remote = conn.execute(
            """
            SELECT COUNT(*) FROM canonical_jobs
            WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
              AND workplace_type = 'remote'
              AND (international_eligible = 'yes' OR LOWER(country) = 'worldwide' OR LOWER(remote_geo_restrictions) LIKE '%worldwide%')
            """
        ).fetchone()[0]
        remote_total = conn.execute(
            "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED') AND workplace_type = 'remote'"
        ).fetchone()[0]

    orch = DiscoveryOrchestrator(db)
    ext = orch.get_extended_stats()

    report_data = {
        "generated_at": now,
        "posted_at_backfilled_from_raw_data": len(posted_updates),
        "hf_revisions": {"storesignal_sha": ss_sha, "latmay_sha": lm_sha},
        "entities": {
            "total_companies_discovered": total_companies,
            "companies_with_valid_domain": companies_with_valid_domain,
            "companies_with_live_verified_jobs": verified_companies_with_jobs,
            "total_boards_discovered": total_boards,
            "clean_active_boards": active_clean_boards,
            "malformed_boards_quarantined": malformed_boards,
            "boards_with_live_verified_jobs": verified_live_boards,
            "active_polling_sources": active_polling_sources,
            "malformed_job_sources_deactivated": malformed_js,
        },
        "deduplication_audit": {
            "duplicate_open_apply_urls": dup_exact_apply,
            "duplicate_open_ats_job_ids": dup_exact_ats_id,
            "same_company_title_distinct_requisitions": same_title_diff_req,
            "multi_source_confirmed_jobs": multi_source_jobs,
            "merge_history_records": merge_events,
        },
        "freshness_9_buckets": {
            "last_1h": ext["posted_1h"],
            "last_6h": ext["posted_6h"],
            "last_24h": ext["posted_24h"],
            "last_3d": ext["posted_3d"],
            "last_7d": ext["posted_7d"],
            "last_14d": ext["posted_14d"],
            "last_30d": ext["posted_30d"],
            "older_than_30d": ext["older_than_30d"],
            "unknown_date": ext["unknown_date"],
        },
        "international": {
            "remote_verified_jobs": remote_total,
            "worldwide_remote_confirmed": ww_remote,
            "visa_available": ext["visa_available"],
            "visa_unavailable": ext["visa_unavailable"],
            "visa_unknown": ext["visa_unknown"],
            "relocation_available": ext["relocation_available"],
            "international_eligible_yes": ext["international_eligible_yes"],
            "international_eligible_no": ext["international_eligible_no"],
            "international_eligible_unknown": ext["international_eligible_unknown"],
            "country_restricted_remote": ext["country_restricted_remote"],
            "work_auth_specified": ext["work_auth_specified"],
            "top_countries_all_open": top_countries,
            "top_countries_posted_7d": top_countries_7d,
        },
        "canonical_summary": {
            "verified_open_jobs": ext["verified_jobs"],
            "auth_required_jobs": ext["auth_required_jobs"],
            "closed_expired_jobs": ext["closed_expired_jobs"],
            "unresolved_destinations": ext["unresolved_destinations"],
            "total_observations": ext["total_observations"],
        },
    }
    Path("logs/phase10_hygiene_metrics.json").write_text(json.dumps(report_data, indent=2), encoding="utf-8")
    print(json.dumps(report_data, indent=2))


if __name__ == "__main__":
    main()
