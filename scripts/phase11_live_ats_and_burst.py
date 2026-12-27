"""
Phase 11 Fast Execution:
1. Finish `open_apply_jobs_hf` + record honest `lynceus_jobs` schema finding (`no_urls_company_names_only`).
2. Register all newly discovered `jobdatalabs` + `hf` ATS boards into `job_sources`.
3. Concurrently live-test all 32 new permanently-free ATS adapters against real boards.
4. Run a fast Tier S/A polling burst across 80 high-velocity boards & measure 1h/6h/24h/7d gains.
"""

import asyncio
from datetime import datetime
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import aiohttp

from src.discovery.board_registry import BoardRegistry
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.sources.bulk_importer import BulkDatasetImporter
from src.storage.db import get_db_connection, get_db_path, init_db


NEW_PROVIDERS = [
    "peopleforce", "manatal", "talexio", "jibe", "eightfold",
    "careerplug", "loxo", "applicantpro", "clearcompany", "freshteam",
    "avature", "careerspage", "applicantai", "gem", "join", "jobaps",
    "paylocity", "paycom", "brassring", "talentlyft", "getro",
    "softgarden", "dvinci", "trakstar", "homerun", "dover", "comeet",
    "talentreef", "paycor", "hirehive", "paradox", "sagehr",
]


async def main() -> None:
    db = get_db_path()
    init_db(db)
    before_stats = DiscoveryOrchestrator(db).get_extended_stats()

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        try:
            await s.post("http://127.0.0.1:8000/api/discovery/scheduler/pause", json={})
        except Exception:
            pass

    imp = BulkDatasetImporter(db)
    imp._mark_source_status(
        "lynceus_jobs",
        "no_urls_company_names_only",
        extra={"note": "Dataset CSVs contain only company/title/location/posted without career or application URLs."},
    )

    connector = aiohttp.TCPConnector(limit=48, limit_per_host=4, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=20)) as s:
        oa_res = await imp.import_open_apply_jobs_full(max_rows=5000, session=s)

        # Register all newly supported ATS boards from `ats_boards` into `job_sources`
        with get_db_connection(db) as conn:
            now_iso = datetime.now().isoformat()
            ph = ",".join("?" for _ in NEW_PROVIDERS)
            rows = conn.execute(
                f"SELECT tenant_key, provider, COALESCE(NULLIF(api_url,''), board_url) FROM ats_boards WHERE LOWER(provider) IN ({ph})",
                NEW_PROVIDERS,
            ).fetchall()
            reg_rows = [(t or p, p, t, u, now_iso) for t, p, u in rows if t and u]
            conn.executemany(
                "INSERT OR IGNORE INTO job_sources (name, source_type, board_token_or_slug, base_url, is_active, refresh_interval, status, activity_tier, created_at) VALUES (?, ?, ?, ?, 1, 7200, 'active', 'normal', ?)",
                reg_rows,
            )
            conn.commit()
            registered_new_total = conn.execute(
                f"SELECT COUNT(*) FROM job_sources WHERE source_type IN ({ph})", NEW_PROVIDERS
            ).fetchone()[0]

        # Concurrently test all 32 new ATS adapters against real boards
        engine = JobDiscoveryEngine(db)
        prov_sem = asyncio.Semaphore(8)
        persist_lock = asyncio.Lock()
        new_results: dict = {}

        async def _probe_provider(prov: str) -> None:
            async with prov_sem:
                with get_db_connection(db) as conn:
                    b_rows = conn.execute(
                        "SELECT tenant_key, board_url, api_url FROM ats_boards WHERE LOWER(provider) = ? LIMIT 6",
                        (prov,),
                    ).fetchall()
                st = SourceType(prov)
                tested = 0
                fetched_total = 0
                sample_board = ""
                sample_titles: list[str] = []
                for slug, bu, au in b_rows:
                    tested += 1
                    target_bu = (au or bu or "").strip()
                    if not target_bu or not target_bu.startswith("https://"):
                        continue
                    cfg = JobSourceConfig(name=slug, source_type=st, board_token_or_slug=slug, base_url=target_bu)
                    res = await engine._fetch_single_source(cfg, s)
                    jobs = res.jobs or []
                    if jobs:
                        fetched_total += len(jobs)
                        async with persist_lock:
                            await asyncio.to_thread(engine.persist_and_update_freshness, cfg, jobs, res.is_complete)
                        sample_board = target_bu
                        sample_titles = [j.title for j in jobs[:3]]
                        break
                new_results[prov] = {
                    "boards_probed": tested,
                    "live_jobs_fetched": fetched_total,
                    "sample_board": sample_board,
                    "sample_titles": sample_titles,
                    "operational": fetched_total > 0,
                }

        await asyncio.gather(*(_probe_provider(p) for p in NEW_PROVIDERS))

        # Run a Tier S/A fast polling burst (80 high-velocity boards from Greenhouse/Ashby/Lever/etc.)
        with get_db_connection(db) as conn:
            top_rows = conn.execute(
                """
                SELECT name, source_type, board_token_or_slug, base_url
                FROM job_sources
                WHERE is_active = 1 AND source_type IN ('greenhouse', 'ashby', 'lever', 'workable', 'smartrecruiters', 'teamtailor')
                ORDER BY
                    CASE WHEN activity_tier IN ('tier_s', 'frequent') THEN 0 ELSE 1 END,
                    last_retrieved_count DESC,
                    COALESCE(NULLIF(last_synced_at, ''), '1970') ASC
                LIMIT 80
                """
            ).fetchall()

        burst_sem = asyncio.Semaphore(12)
        burst_ok = 0
        burst_jobs = 0
        burst_new = 0

        async def _sync_burst(r) -> None:
            nonlocal burst_ok, burst_jobs, burst_new
            async with burst_sem:
                cfg = JobSourceConfig(name=r[0], source_type=SourceType(r[1]), board_token_or_slug=r[2], base_url=r[3])
                res = await engine._fetch_single_source(cfg, s)
                if res.jobs is not None:
                    burst_ok += 1
                    burst_jobs += len(res.jobs)
                    async with persist_lock:
                        saved = await asyncio.to_thread(engine.persist_and_update_freshness, cfg, res.jobs, res.is_complete)
                    burst_new += len(saved)

        await asyncio.gather(*(_sync_burst(r) for r in top_rows))

        try:
            await s.post("http://127.0.0.1:8000/api/discovery/scheduler/resume", json={})
        except Exception:
            pass

    after_stats = DiscoveryOrchestrator(db).get_extended_stats()

    with get_db_connection(db) as conn:
        ckpts = {
            r[0]: {"total_processed": r[1], "imported": r[2], "duplicate": r[3], "status": r[4], "etag": r[5]}
            for r in conn.execute("SELECT source_id, total_processed, imported_count, duplicate_count, last_status, etag FROM ingestion_checkpoints").fetchall()
        }
        total_live_ats = conn.execute(
            "SELECT COUNT(DISTINCT ats_provider) FROM canonical_jobs WHERE ats_provider != '' AND ats_provider != 'custom_website'"
        ).fetchone()[0]
        live_ats_counts = [
            list(r)
            for r in conn.execute(
                "SELECT ats_provider, COUNT(*) FROM canonical_jobs WHERE closed_at = '' GROUP BY ats_provider ORDER BY COUNT(*) DESC"
            ).fetchall()
        ]

    live_new = sorted([k for k, v in new_results.items() if v["operational"]])
    out = {
        "completed_at": datetime.now().isoformat(),
        "open_apply_jobs_hf": oa_res,
        "new_ats_job_sources_registered": registered_new_total,
        "new_ats_operational_count": len(live_new),
        "new_ats_operational_list": live_new,
        "new_ats_live_tests": new_results,
        "total_live_ats_providers_with_jobs": total_live_ats,
        "live_ats_counts": live_ats_counts,
        "fast_poll_burst": {"boards_synced": burst_ok, "jobs_fetched": burst_jobs, "new_jobs_saved": burst_new},
        "before_stats_freshness": {k: before_stats[k] for k in ("verified_jobs", "posted_1h", "posted_6h", "posted_24h", "posted_3d", "posted_7d", "posted_14d", "posted_30d", "older_than_30d", "unknown_date", "unique_companies", "unique_boards")},
        "after_stats_freshness": {k: after_stats[k] for k in ("verified_jobs", "posted_1h", "posted_6h", "posted_24h", "posted_3d", "posted_7d", "posted_14d", "posted_30d", "older_than_30d", "unknown_date", "unique_companies", "unique_boards")},
        "phase11_checkpoints": {k: ckpts[k] for k in ("oss_board_monitors", "cleanfeeds_tech_jobs", "reaver_job_market_daily", "lynceus_jobs", "headcount_labs_internships", "open_apply_jobs_hf", "jobdatalabs_ats_postings") if k in ckpts},
    }
    (ROOT / "logs" / "phase11_live_results.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({
        "new_ats_operational_count": len(live_new),
        "new_ats_operational_list": live_new,
        "total_live_ats_providers_with_jobs": total_live_ats,
        "fast_poll_burst": out["fast_poll_burst"],
        "before": out["before_stats_freshness"],
        "after": out["after_stats_freshness"],
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
