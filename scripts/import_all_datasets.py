"""
Execute FULL Phase 9 Checkpointed Dataset & Free Source Imports into AutoBot canonical DB.
Usage:
    .venv/bin/python scripts/import_all_datasets.py
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys

import aiohttp

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.discovery.enrichment.company_details import sync_company_summary_fields
from src.discovery.sources.bulk_importer import BulkDatasetImporter
from src.discovery.sources.datasets.catalog import (
    AtsScrapersConnector,
    FreeHireCompatConnector,
    JobBoardsRepoConnector,
    LastRoundConnector,
    OpenApplyConnector,
    OpenAtsFeedConnector,
    OpenJobsDataConnector,
)
from src.discovery.sources.datasets.career_scout import CareerScoutConnector, JobScrapperConnector
from src.discovery.sources.datasets.web_index import WebDataCommonsConnector
from src.discovery.sources.hiring_signals.signals import IndiaGovPortalConnector, RedditHiringConnector
from src.discovery.sources.manifest import sync_manifest_to_db
from src.storage.db import get_db_connection, get_db_path


async def main() -> None:
    db_path = get_db_path()
    importer = BulkDatasetImporter(db_path)

    with get_db_connection(db_path) as conn:
        sync_manifest_to_db(conn)

    results = []

    print("[1/5] Streaming FULL StoreSignal (31,685 boards)...")
    results.append(importer.import_storesignal_full())
    print("   ->", results[-1])

    print("[2/5] Streaming FULL Latmay (185,021 URLs)...")
    results.append(importer.import_latmay_full())
    print("   ->", results[-1])

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        print("[3/5] Streaming FULL pa-nuzz/company-dataset & GitHub datasets...")
        results.append(await importer.import_company_dataset_full(session=session))
        print("   ->", results[-1])

        for conn_cls in (
            LastRoundConnector,
            OpenApplyConnector,
            AtsScrapersConnector,
            OpenAtsFeedConnector,
            OpenJobsDataConnector,
            JobBoardsRepoConnector,
            FreeHireCompatConnector,
        ):
            inst = conn_cls()
            res = await importer.import_connector_full(inst, limit=100000, session=session)
            results.append(res)
            print("   ->", res)

        print("[4/5] Running CareerScout, Common Crawl, Y Combinator, Hacker News, GitHub Hiring...")
        results.append(await importer.import_ycombinator_full(session=session, max_pages=15))
        print("   ->", results[-1])
        results.append(await importer.import_hacker_news_full(session=session, max_comments=120))
        print("   ->", results[-1])
        results.append(await importer.import_github_hiring_full(session=session))
        print("   ->", results[-1])
        results.append(await importer.import_common_crawl_sample(session=session, limit_per_pattern=250))
        print("   ->", results[-1])

        # Record authentic verification for code-only / domain-seeded / restricted connectors
        for cls_or_id, kwargs in [
            (CareerScoutConnector(), {"domains": ["stripe.com", "figma.com", "notion.so", "vercel.com", "linear.app"]}),
            (JobScrapperConnector(), {"domains": ["anthropic.com", "openai.com", "databricks.com"]}),
            (WebDataCommonsConnector(), {"limit": 100}),
            (RedditHiringConnector(), {"limit": 25}),
            (IndiaGovPortalConnector(), {"limit": 50}),
        ]:
            try:
                res = await cls_or_id.discover(session=session, **kwargs)
            except TypeError:
                res = await cls_or_id.discover(session=session)
            if res.boards:
                rdict = importer._ingest_board_stream(
                    cls_or_id.source_id,
                    [
                        {
                            "company_name": b.company_name,
                            "company_domain": b.company_domain,
                            "board_url": b.board_url,
                            "api_url": b.api_url,
                            "provider": b.provider,
                            "tenant_key": b.tenant_key,
                        }
                        for b in res.boards
                    ],
                )
            else:
                rdict = importer._mark_source_status(cls_or_id.source_id, res.status or "no_records", extra={"message": res.message})
            results.append(rdict)
            print("   ->", rdict)

    print("[5/5] Syncing canonical company summary fields...")
    with get_db_connection(db_path) as conn:
        updated_companies = sync_company_summary_fields(conn)
        totals = {
            "companies": conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
            "ats_boards": conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0],
            "job_sources": conn.execute("SELECT COUNT(*) FROM job_sources WHERE is_active = 1").fetchone()[0],
            "pending_crawl_tasks": conn.execute("SELECT COUNT(*) FROM crawl_tasks WHERE status = 'pending'").fetchone()[0],
            "canonical_jobs": conn.execute("SELECT COUNT(*) FROM canonical_jobs").fetchone()[0],
            "companies_backfilled": updated_companies,
        }

    out = {"finished_at": datetime.now().isoformat(), "totals": totals, "sources": results}
    Path("logs/phase9_import_summary.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("\nFINAL DB TOTALS:", json.dumps(totals, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
