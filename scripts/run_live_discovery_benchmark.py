"""
AutoBot Phase 8 Live Discovery Integration & Staged Benchmark Runner.

Executes real dataset imports, deduplicates company ATS boards across overlapping
sources, live-tests every supported ATS adapter against permitted employer endpoints,
verifies direct application forms via HTTP (never submitting applications), and
records observed production readiness metrics.
"""

import argparse
import asyncio
import json
from pathlib import Path
import resource
import time
from typing import Any, Dict, List

import aiohttp

from src.discovery.applications.form_resolver import ApplicationFormResolver
from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.sources.datasets import (
    AtsScrapersConnector,
    CareerScoutConnector,
    CommonCrawlConnector,
    JobBoardsRepoConnector,
    LastRoundConnector,
    LatmayConnector,
    OpenApplyConnector,
    OpenAtsFeedConnector,
    OpenJobsDataConnector,
    StoreSignalConnector,
)
from src.discovery.sources.hiring_signals import HackerNewsConnector
from src.storage.db import get_db_connection, init_db


async def run_live_benchmark(db_path: str, *, dataset_limit: int = 300, boards_per_provider: int = 3) -> Dict[str, Any]:
    t0 = time.perf_counter()
    init_db(db_path)
    orch = DiscoveryOrchestrator(db_path=db_path)
    engine = JobDiscoveryEngine(db_path=db_path)
    manifest_count = orch.sync_manifest()

    dataset_results: List[Dict[str, Any]] = []
    async with aiohttp.ClientSession(headers={"User-Agent": "AutoBot/2.4 (+https://github.com/autobot-platform)"}) as session:
        # 1. StoreSignal (HuggingFace)
        try:
            res = await StoreSignalConnector().discover(session=session, offset=0, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "storesignal", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "storesignal", "status": "error", "error": str(exc)})

        # 2. Latmay (HuggingFace)
        try:
            res = await LatmayConnector().discover(session=session, offset=0, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "latmay", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "latmay", "status": "error", "error": str(exc)})

        # 3. LastRound ATS Directory
        try:
            res = await LastRoundConnector().discover(session=session, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "lastround_ats", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "lastround_ats", "status": "error", "error": str(exc)})

        # 4. mherzog4/job-boards
        try:
            res = await JobBoardsRepoConnector().discover(session=session, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "job_boards_gh", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "job_boards_gh", "status": "error", "error": str(exc)})

        # 5. OpenApply
        try:
            total_oa = 0
            oa_created = 0
            for prov in ("greenhouse", "lever", "ashby", "smartrecruiters", "rippling"):
                res = await OpenApplyConnector().discover(provider=prov, session=session, limit=100)
                ing = await orch.ingest_connector_result(res)
                total_oa += len(res.boards)
                oa_created += ing["boards_created"]
            dataset_results.append({"source": "openapply", "raw_boards": total_oa, "boards_created": oa_created, "status": "ok"})
        except Exception as exc:
            dataset_results.append({"source": "openapply", "status": "error", "error": str(exc)})

        # 6. Open Jobs Data (companies.json + data/new-jobs.json)
        try:
            res = await OpenJobsDataConnector().discover(session=session, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            jobs_res = await OpenJobsDataConnector().discover(
                raw_url="https://raw.githubusercontent.com/ConorsCode/open-jobs-data/main/data/new-jobs.json",
                session=session,
                limit=100,
            )
            jobs_ing = await orch.ingest_connector_result(jobs_res)
            dataset_results.append({
                "source": "open_jobs_data",
                "raw_boards": len(res.boards),
                "raw_jobs": len(jobs_res.jobs),
                "boards_created": ing["boards_created"],
                "jobs_created": jobs_ing["jobs_created"],
                "jobs_deduplicated": jobs_ing["jobs_deduplicated"],
                "status": "ok",
            })
        except Exception as exc:
            dataset_results.append({"source": "open_jobs_data", "status": "error", "error": str(exc)})

        # 7. ats-scrapers (across multiple providers!)
        try:
            as_raw = 0
            as_created = 0
            for prov, csv_url in list(AtsScrapersConnector.PROVIDER_FILES.items()):
                res = await AtsScrapersConnector().discover(raw_url=csv_url, session=session, limit=50)
                ing = await orch.ingest_connector_result(res)
                as_raw += len(res.boards)
                as_created += ing["boards_created"]
            dataset_results.append({"source": "ats_scrapers", "raw_boards": as_raw, "boards_created": as_created, "status": "ok"})
        except Exception as exc:
            dataset_results.append({"source": "ats_scrapers", "status": "error", "error": str(exc)})

        # 8. open-ats-feed (all.csv)
        try:
            res = await OpenAtsFeedConnector().discover(session=session, limit=dataset_limit)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "open_ats_feed", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "open_ats_feed", "status": "error", "error": str(exc)})

        # 9. Hacker News Who Is Hiring (fetch latest thread dynamically)
        try:
            async with session.get("https://hacker-news.firebaseio.com/v0/user/whoishiring.json", timeout=aiohttp.ClientTimeout(total=15)) as hn_u:
                u_data = await hn_u.json() if hn_u.status == 200 else {}
            latest_tid = (u_data.get("submitted") or [50716606])[0]
            res = await HackerNewsConnector().discover(thread_id=latest_tid, session=session, max_items=25)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "hacker_news", "thread_id": latest_tid, "raw_boards": len(res.boards), "raw_signals": len(res.jobs), **ing})
        except Exception as exc:
            dataset_results.append({"source": "hacker_news", "status": "error", "error": str(exc)})

        # 10. CareerScout live domain detection
        try:
            res = await CareerScoutConnector().discover(domains=["figma.com", "notion.so", "linear.app"], session=session)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "careerscout", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "careerscout", "status": "error", "error": str(exc)})

        # 11. Common Crawl CDX polite query
        try:
            res = await CommonCrawlConnector().discover(patterns=["boards.greenhouse.io/*"], session=session, limit=25)
            ing = await orch.ingest_connector_result(res)
            dataset_results.append({"source": "common_crawl", "raw_boards": len(res.boards), **ing})
        except Exception as exc:
            dataset_results.append({"source": "common_crawl", "status": "error", "error": str(exc)})

        # ── Live-test every ATS adapter against real discovered boards ───────
        ats_results: Dict[str, Any] = {}
        with get_db_connection(db_path) as conn:
            board_rows = conn.execute(
                """
                SELECT provider, tenant_key, board_url, api_url
                FROM ats_boards
                WHERE tenant_key NOT IN ('default', 'unknown', '')
                ORDER BY provider, id
                """
            ).fetchall()

        by_provider: Dict[str, List[tuple]] = {}
        for prov, slug, b_url, a_url in board_rows:
            by_provider.setdefault(prov, []).append((slug, b_url, a_url))

        all_ats_types = [st for st in SourceType if st not in (SourceType.MANUAL, SourceType.USER_IMPORT)]
        sample_urls_to_verify: List[Dict[str, Any]] = []

        for st in all_ats_types:
            prov = st.value
            candidates = by_provider.get(prov, [])[:boards_per_provider]
            if prov == "custom_website":
                candidates = [("python.org", "https://www.python.org/jobs/", "https://www.python.org/jobs/")] + candidates[: max(0, boards_per_provider - 1)]
            if not candidates:
                ats_results[prov] = {"boards_tried": 0, "jobs_fetched": 0, "status": "no_discovered_boards"}
                continue

            total_fetched = 0
            succeeded_boards = 0
            errors: List[str] = []
            samples: List[Dict[str, str]] = []
            for slug, b_url, a_url in candidates:
                # Re-normalize clean slug if legacy dataset stored URL inside slug
                clean_slug = slug
                if slug.startswith(("http://", "https://")):
                    from src.discovery.identity.board_resolver import detect_board_from_url
                    clean_slug = detect_board_from_url(slug).tenant_key
                use_base = (a_url or b_url) if st in (
                    SourceType.CUSTOM_WEBSITE, SourceType.ICIMS, SourceType.ORACLE_RECRUITING,
                    SourceType.SAP_SUCCESSFACTORS, SourceType.TALEO, SourceType.UKG,
                    SourceType.DAYFORCE, SourceType.ADP_RECRUITING, SourceType.RECRUIT_CRM,
                ) else None
                if st == SourceType.WORKDAY and b_url:
                    from urllib.parse import urlparse as _up
                    _hp = _up(b_url)
                    _pp = [p for p in _hp.path.split("/") if p]
                    _ten = clean_slug.split("/")[0] if "/" in clean_slug else (_hp.hostname or "").split(".")[0]
                    _site = clean_slug.split("/")[1] if "/" in clean_slug else (_pp[0] if _pp else "External")
                    if _hp.hostname:
                        use_base = f"https://{_hp.hostname}/wday/cxs/{_ten}/{_site}/jobs"
                cfg = JobSourceConfig(
                    name=clean_slug,
                    source_type=st,
                    board_token_or_slug=clean_slug,
                    base_url=use_base or None,
                )
                fetch_res = await engine._fetch_single_source(cfg, session)
                _, jobs, err = fetch_res
                if err is None and isinstance(jobs, list):
                    if jobs:
                        succeeded_boards += 1
                        total_fetched += len(jobs)
                        engine.persist_and_update_freshness(cfg, jobs[:25], is_complete=fetch_res.is_complete)
                        # Re-ingest top 3 jobs as overlapping external sightings to measure cross-source dedup
                        for j in jobs[:3]:
                            from src.discovery.sources.base import ConnectorResult, DiscoveryCandidate
                            await orch.ingest_connector_result(
                                ConnectorResult(
                                    source_id="cross_source_verify",
                                    jobs=[
                                        DiscoveryCandidate(
                                            source_id="cross_source_verify",
                                            source_record_id=f"dup:{j.stable_id}",
                                            company_name=j.company,
                                            title=j.title,
                                            raw_url=str((j.raw_data or {}).get("absolute_url") or j.application_url),
                                            apply_url_hint=j.application_url,
                                            ats_provider_hint=prov,
                                            ats_tenant_hint=clean_slug,
                                            ats_job_id_hint=j.stable_id.split(":", 2)[-1],
                                            location=j.location,
                                            description=j.description[:500],
                                        )
                                    ],
                                )
                            )
                        first = jobs[0]
                        samples.append({"board": clean_slug, "title": first.title, "apply_url": first.application_url})
                        if len(sample_urls_to_verify) < 25:
                            sample_urls_to_verify.append({
                                "provider": prov,
                                "company": first.company,
                                "title": first.title,
                                "job_url": str((first.raw_data or {}).get("absolute_url") or first.application_url),
                                "apply_url": first.application_url,
                                "ats_job_id": first.stable_id.split(":", 2)[-1],
                            })
                    else:
                        errors.append(f"{clean_slug}:0_jobs")
                else:
                    errors.append(f"{clean_slug}:{err}")

            ats_results[prov] = {
                "boards_tried": len(candidates),
                "boards_with_jobs": succeeded_boards,
                "jobs_fetched": total_fetched,
                "samples": samples[:2],
                "notes": errors[:3],
            }

        # ── Live HTTP Application-Form Verification Sample ───────────────────
        resolver = ApplicationFormResolver()
        live_form_checks: List[Dict[str, Any]] = []
        for item in sample_urls_to_verify:
            resolved = await resolver.resolve(
                job_url=item["job_url"],
                apply_url_hint=item["apply_url"],
                provider_hint=item["provider"],
                expected_company_name=item["company"],
                expected_job_id=item["ats_job_id"],
                live_fetch=True,
                session=session,
            )
            live_form_checks.append({
                "provider": item["provider"],
                "company": item["company"],
                "title": item["title"],
                "form_url": resolved.form_url,
                "status": resolved.verification_status,
                "http_status": resolved.http_status,
                "reason": resolved.reason,
            })

    stats = orch.get_extended_stats()
    elapsed_sec = round(time.perf_counter() - t0, 2)
    peak_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)

    report = {
        "db_path": db_path,
        "manifest_entries": manifest_count,
        "elapsed_seconds": elapsed_sec,
        "peak_rss_mb": peak_rss_mb,
        "api_cost_usd": 0.0,
        "dataset_imports": dataset_results,
        "ats_live_results": ats_results,
        "live_form_checks": live_form_checks,
        "canonical_stats": stats,
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run AutoBot Phase 8 Live Discovery Benchmark")
    parser.add_argument("--db-path", default="logs/autobot.db")
    parser.add_argument("--dataset-limit", type=int, default=300)
    parser.add_argument("--boards-per-provider", type=int, default=3)
    parser.add_argument("--out", default="data/benchmarks/live_benchmark_result.json")
    args = parser.parse_args()

    report = asyncio.run(
        run_live_benchmark(
            args.db_path,
            dataset_limit=args.dataset_limit,
            boards_per_provider=args.boards_per_provider,
        )
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "elapsed_seconds": report["elapsed_seconds"],
        "peak_rss_mb": report["peak_rss_mb"],
        "canonical_stats": report["canonical_stats"],
        "dataset_imports": report["dataset_imports"],
        "live_form_checks_count": len(report["live_form_checks"]),
    }, indent=2))


if __name__ == "__main__":
    main()
