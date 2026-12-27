"""
Phase 11 Execution Script:
1. Sync expanded manifest (config/sources.yaml) to SQLite `source_registry`.
2. Reclassify existing `ats_boards` (`careers.smartrecruiters.com`, `*.peopleforce.io`, etc.)
   and register newly supported ATS boards into `job_sources`.
3. Stream all permanently free HF datasets & OSS board catalogs.
4. Live-test every newly added ATS adapter against real public employer boards,
   persist verified postings through JobDiscoveryEngine, and run a fast Tier S/A
   poll burst across high-velocity boards to measure fresh 1h/6h/24h/7d gains.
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
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.sources.bulk_importer import BulkDatasetImporter, SUPPORTED_ADAPTER_PROVIDERS
from src.discovery.sources.manifest import sync_manifest_to_db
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

    # Pause daemon scheduler briefly during bulk multi-thousand-row imports
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        try:
            await s.post("http://127.0.0.1:8000/api/discovery/scheduler/pause", json={})
        except Exception:
            pass

    report: dict = {"started_at": datetime.now().isoformat(), "imports": {}, "new_ats_live_tests": {}, "fast_poll_burst": {}}

    with get_db_connection(db) as conn:
        sync_manifest_to_db(conn)
        # Re-normalize previously imported aliases (e.g. 'hrm direct' -> 'clearcompany', 'paycor recruiting' -> 'paycor', careers.smartrecruiters.com)
        alias_sql = [
            ("clearcompany", "hrm direct"),
            ("paycor", "paycor recruiting"),
        ]
        for new_p, old_p in alias_sql:
            conn.execute("UPDATE OR IGNORE ats_boards SET provider = ? WHERE LOWER(provider) = ?", (new_p, old_p))
            conn.execute("DELETE FROM ats_boards WHERE LOWER(provider) = ?", (old_p,))
        for r_id, b_url in conn.execute("SELECT id, board_url FROM ats_boards WHERE provider = 'custom_website' LIMIT 5000").fetchall():
            det = detect_board_from_url(b_url)
            if det.provider != "custom_website":
                existing = conn.execute(
                    "SELECT id FROM ats_boards WHERE provider = ? AND tenant_key = ? AND career_site_key = ?",
                    (det.provider, det.tenant_key, det.career_site_key),
                ).fetchone()
                if existing:
                    conn.execute("INSERT OR IGNORE INTO board_aliases (board_id, alias_url, created_at) VALUES (?, ?, ?)", (existing[0], b_url, datetime.now().isoformat()))
                    conn.execute("DELETE FROM ats_boards WHERE id = ?", (r_id,))
                else:
                    conn.execute(
                        "UPDATE ats_boards SET provider = ?, tenant_key = ?, career_site_key = ?, api_url = ? WHERE id = ?",
                        (det.provider, det.tenant_key, det.career_site_key, det.api_url, r_id),
                    )
        conn.commit()

    imp = BulkDatasetImporter(db)

    # Execute all permanently free HF & OSS datasets
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as s:
        report["imports"]["oss_board_monitors"] = await imp.import_oss_monitoring_catalogs(session=s)
        report["imports"]["cleanfeeds_tech_jobs"] = await asyncio.to_thread(imp.import_cleanfeeds_tech_jobs_full, 5)
        report["imports"]["reaver_job_market_daily"] = await asyncio.to_thread(imp.import_reaver_job_market_daily_full)
        report["imports"]["lynceus_jobs"] = await asyncio.to_thread(imp.import_lynceus_jobs_full)
        report["imports"]["headcount_labs_internships"] = await imp.import_headcount_labs_internships_full(max_rows=10000, session=s)
        report["imports"]["open_apply_jobs_hf"] = await imp.import_open_apply_jobs_full(max_rows=10000, session=s)
        report["imports"]["jobdatalabs_ats_postings"] = await imp.import_jobdatalabs_ats_postings_full(max_shards=7, session=s)

        # Register newly unlocked supported ATS boards from ats_boards into active job_sources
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
            report["new_ats_job_sources_registered"] = len(reg_rows)

        # Live-test all 32 newly added ATS adapters against up to 6 real boards each from ats_boards
        engine = JobDiscoveryEngine(db)
        for prov in NEW_PROVIDERS:
            with get_db_connection(db) as conn:
                b_rows = conn.execute(
                    "SELECT tenant_key, board_url, api_url FROM ats_boards WHERE LOWER(provider) = ? LIMIT 8",
                    (prov,),
                ).fetchall()
            st = SourceType(prov)
            tested = 0
            fetched_total = 0
            persisted_total = 0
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
                    saved = await asyncio.to_thread(engine.persist_and_update_freshness, cfg, jobs, res.is_complete)
                    persisted_total += len(jobs)
                    sample_board = target_bu
                    sample_titles = [j.title for j in jobs[:3]]
                    break
            report["new_ats_live_tests"][prov] = {
                "boards_probed": tested,
                "live_jobs_fetched": fetched_total,
                "sample_board": sample_board,
                "sample_titles": sample_titles,
                "operational": fetched_total > 0,
            }

        # Run a fast Tier S/A burst of 40 active Greenhouse/Ashby/Lever boards to measure sub-1h discovery
        reg = BoardRegistry(db)
        fast_batch = reg.get_due_boards_batch(limit=40)
        burst_jobs = 0
        burst_ok = 0
        sem = asyncio.Semaphore(10)

        async def _sync_one(cfg: JobSourceConfig) -> None:
            nonlocal burst_jobs, burst_ok
            async with sem:
                res = await engine._fetch_single_source(cfg, s)
                if res.jobs is not None:
                    burst_ok += 1
                    burst_jobs += len(res.jobs)
                    await asyncio.to_thread(engine.persist_and_update_freshness, cfg, res.jobs, res.is_complete)

        await asyncio.gather(*(_sync_one(b) for b in fast_batch))
        report["fast_poll_burst"] = {"boards_synced": burst_ok, "total_jobs_processed": burst_jobs}

        # Resume dashboard scheduler
        try:
            await s.post("http://127.0.0.1:8000/api/discovery/scheduler/resume", json={})
        except Exception:
            pass

    report["live_stats_after"] = DiscoveryOrchestrator(db).get_extended_stats()
    report["completed_at"] = datetime.now().isoformat()

    out_path = ROOT / "logs" / "phase11_live_results.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    live_new = [k for k, v in report["new_ats_live_tests"].items() if v["operational"]]
    print(f"DONE. New operational ATS adapters: {len(live_new)}/{len(NEW_PROVIDERS)} -> {live_new}")
    ext = report["live_stats_after"]
    print(f"Open verified jobs: {ext['verified_jobs']}, 1h: {ext['posted_1h']}, 6h: {ext['posted_6h']}, 24h: {ext['posted_24h']}, 7d: {ext['posted_7d']}")


if __name__ == "__main__":
    asyncio.run(main())
