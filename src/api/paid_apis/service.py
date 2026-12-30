"""
Paid & Key-Gated External APIs Service.

Isolates all external job/search APIs that require API keys or paid credits
(Headcount Labs, TheirStack, Fantastic.jobs, PredictLeads, Coresignal, Brave,
Tavily, Firecrawl, Apify, SerpAPI, Hirebase, Career Amplifier, Jobvetta,
Active Vacancies, API.SH, Techmap, USAJOBS, Norway NAV).
All execution flows through `BudgetGuard` and `0600` `.env.secrets`.
"""

from __future__ import annotations

import inspect
from typing import Any

from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.sources.external_apis.budget import BudgetGuard
from src.discovery.sources.external_apis.clients import (
    ActiveVacanciesConnector,
    ApifyConnector,
    ApiShConnector,
    BraveSearchConnector,
    CareerAmplifierConnector,
    CareerSitesJobSpyConnector,
    CoresignalConnector,
    FantasticJobsConnector,
    FirecrawlConnector,
    HeadcountLabsConnector,
    HirebaseConnector,
    JobvettaConnector,
    NavNorwayConnector,
    PredictLeadsConnector,
    SerpAPIConnector,
    TavilyConnector,
    TechmapConnector,
    TheirStackConnector,
)
from src.discovery.sources.external_apis.credentials import (
    PROVIDER_CATALOG,
    list_api_credentials_status,
)
from src.discovery.sources.hiring_signals.signals import USAJobsConnector
from src.discovery.sources.manifest import load_discovery_policy, load_source_manifest
from src.storage.db import get_db_connection, init_db

CONNECTOR_MAP = {
    "headcount_labs": HeadcountLabsConnector,
    "theirstack": TheirStackConnector,
    "fantastic_jobs": FantasticJobsConnector,
    "predictleads": PredictLeadsConnector,
    "coresignal": CoresignalConnector,
    "brave_search": BraveSearchConnector,
    "tavily": TavilyConnector,
    "firecrawl": FirecrawlConnector,
    "apify": ApifyConnector,
    "career_sites_for_jobspy": CareerSitesJobSpyConnector,
    "hirebase": HirebaseConnector,
    "career_amplifier": CareerAmplifierConnector,
    "serpapi": SerpAPIConnector,
    "techmap": TechmapConnector,
    "jobvetta": JobvettaConnector,
    "active_vacancies": ActiveVacanciesConnector,
    "api_sh": ApiShConnector,
    "usajobs": USAJobsConnector,
    "nav_norway": NavNorwayConnector,
}


def list_paid_providers() -> dict[str, Any]:
    """Return full provider metadata, configured key status (masked), and budget policy."""
    init_db()
    creds = list_api_credentials_status()
    manifest = load_source_manifest()
    policy = load_discovery_policy()
    enriched: list[dict[str, Any]] = []
    for item in creds:
        pid = item["provider_id"]
        spec = manifest.get(pid, {})
        enriched.append({
            **item,
            "paid": bool(spec.get("paid", False)),
            "commercial_allowed": bool(spec.get("commercial_allowed", True)),
            "cost_per_1k_overage_usd": float(spec.get("cost_per_1k_overage_usd", 0.0)),
            "has_connector": pid in CONNECTOR_MAP,
        })
    return {
        "api": "paid_apis",
        "budget": policy.get("budget", {}),
        "providers": enriched,
    }


def get_paid_usage_summary() -> dict[str, Any]:
    """Return current calendar month usage and spend from `source_usage`."""
    init_db()
    policy = load_discovery_policy()
    period = BudgetGuard.current_period()
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT source_id, records_retrieved, requests_made, estimated_cost_usd, quota_limit, updated_at
            FROM source_usage
            WHERE period_ym = ?
            ORDER BY records_retrieved DESC
            """,
            (period,),
        ).fetchall()
    usage = [
        {
            "source_id": r[0],
            "records_retrieved": int(r[1] or 0),
            "requests_made": int(r[2] or 0),
            "estimated_cost_usd": float(r[3] or 0.0),
            "quota_limit": int(r[4] or 0),
            "updated_at": r[5],
        }
        for r in rows
    ]
    return {
        "api": "paid_apis",
        "period": period,
        "budget": policy.get("budget", {}),
        "total_records": sum(u["records_retrieved"] for u in usage),
        "total_spent_usd": round(sum(u["estimated_cost_usd"] for u in usage), 4),
        "usage": usage,
    }


async def sync_paid_apis(
    *,
    providers: list[str] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Execute configured paid/external API connectors under `BudgetGuard`."""
    init_db()
    target_ids = (
        [p.strip() for p in providers if p.strip()]
        if providers
        else [p["provider_id"] for p in PROVIDER_CATALOG if p["provider_id"] in CONNECTOR_MAP]
    )
    orch = DiscoveryOrchestrator()
    results: list[dict[str, Any]] = []
    total_jobs_created = 0

    for pid in target_ids:
        cls = CONNECTOR_MAP.get(pid)
        if cls is None:
            results.append({"provider_id": pid, "status": "unknown_provider"})
            continue

        connector = cls()
        sig = inspect.signature(connector.discover)
        disc_kwargs: dict[str, Any] = {}
        if "conn" in sig.parameters:
            disc_kwargs["conn"] = None  # injected inside `with get_db_connection()` below
        if "limit" in sig.parameters:
            disc_kwargs["limit"] = max(1, min(100, int(limit)))

        with get_db_connection() as conn:
            if "conn" in disc_kwargs:
                disc_kwargs["conn"] = conn
            res = await connector.discover(**disc_kwargs)
            conn.commit()

        ingest_summary: dict[str, Any] = {}
        if res.jobs or res.boards:
            ingest_summary = await orch.ingest_connector_result(
                res,
                live_verify_forms=False,
                register_active_boards=True,
            )
            total_jobs_created += int(ingest_summary.get("jobs_created", 0))

        results.append({
            "provider_id": pid,
            "status": res.status,
            "message": res.message,
            "records_consumed": res.records_consumed,
            "ingest": ingest_summary,
        })

    return {
        "api": "paid_apis",
        "providers_checked": len(results),
        "jobs_created": total_jobs_created,
        "results": results,
    }


def list_paid_api_jobs(
    *,
    provider: str = "",
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Query canonical jobs discovered via paid/external API providers."""
    init_db()
    paid_ids = sorted(CONNECTOR_MAP.keys())
    if provider:
        paid_ids = [provider.strip()]

    placeholders = ",".join("?" * len(paid_ids))
    where = [f"cjs.source_id IN ({placeholders})", "cj.job_status = 'OPEN'"]
    params: list[Any] = list(paid_ids)
    if q:
        like_q = f"%{q.lower()}%"
        where.append("(LOWER(cj.title) LIKE ? OR LOWER(c.canonical_name) LIKE ? OR LOWER(cj.location) LIKE ?)")
        params.extend([like_q, like_q, like_q])

    where_sql = " AND ".join(where)
    with get_db_connection() as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(DISTINCT cj.job_id)
            FROM canonical_jobs cj
            JOIN canonical_job_sources cjs ON cjs.job_id = cj.job_id
            LEFT JOIN companies c ON c.id = cj.company_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT DISTINCT cj.job_id, cj.title, c.canonical_name AS company, cj.ats_provider,
                   cj.location, cj.country, cj.workplace_type, cj.job_url, cj.apply_url,
                   cj.application_status, cj.posted_at, cjs.source_id
            FROM canonical_jobs cj
            JOIN canonical_job_sources cjs ON cjs.job_id = cj.job_id
            LEFT JOIN companies c ON c.id = cj.company_id
            WHERE {where_sql}
            ORDER BY cj.posted_at DESC, cj.job_id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return {
        "api": "paid_apis",
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
        "jobs": [dict(r) for r in rows],
    }
