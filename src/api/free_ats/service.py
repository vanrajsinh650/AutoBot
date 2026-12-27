"""
Unified Free ATS Service.

Consolidates all 60+ permanently-free ATS providers (Greenhouse, Lever, Ashby,
SmartRecruiters, Workable, Personio, Pinpoint, BambooHR, Teamtailor, Breezy,
Recruitee, Rippling, Workday, etc.), keyless fast feeds, and CC0 national job
streams behind one bounded, unified service.
"""

from __future__ import annotations

import asyncio
from typing import Any

from src.discovery.board_registry import BoardRegistry
from src.discovery.models import JobSourceConfig, NormalizedJob
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.sources.fast_feeds import FastFeedsConnector
from src.discovery.sources.manifest import load_ats_providers
from src.discovery.sources.national_feeds import JobTechSwedenConnector
from src.matching.evaluator import evaluate_scraped_job_fit
from src.storage.db import get_candidate_profile, get_db_connection, init_db


def list_free_ats_providers() -> dict[str, Any]:
    """Return all configured ATS providers with live board counts and open verified job counts."""
    init_db()
    providers_spec = load_ats_providers()
    with get_db_connection() as conn:
        board_rows = conn.execute(
            """
            SELECT source_type,
                   SUM(CASE WHEN is_active = 1 AND status != 'paused' THEN 1 ELSE 0 END) AS active_boards,
                   COUNT(*) AS total_boards
            FROM job_sources
            GROUP BY source_type
            """
        ).fetchall()
        job_rows = conn.execute(
            """
            SELECT ats_provider,
                   COUNT(*) AS total_jobs,
                   SUM(CASE WHEN job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED') THEN 1 ELSE 0 END) AS verified_open_jobs
            FROM canonical_jobs
            GROUP BY ats_provider
            """
        ).fetchall()

    boards_map = {str(r[0]).lower(): {"active": int(r[1] or 0), "total": int(r[2] or 0)} for r in board_rows}
    jobs_map = {str(r[0]).lower(): {"total": int(r[1] or 0), "verified_open": int(r[2] or 0)} for r in job_rows}

    result: list[dict[str, Any]] = []
    seen = set()
    for key, spec in providers_spec.items():
        k = key.lower()
        seen.add(k)
        b_info = boards_map.get(k, {"active": 0, "total": 0})
        j_info = jobs_map.get(k, {"total": 0, "verified_open": 0})
        result.append({
            "provider_id": k,
            "label": spec.get("label", key),
            "category": spec.get("category", "career_board"),
            "auth_required": bool(spec.get("auth_required", False)),
            "apply_strategy": spec.get("apply_strategy", ""),
            "active_boards": b_info["active"],
            "total_boards": b_info["total"],
            "total_jobs": j_info["total"],
            "verified_open_jobs": j_info["verified_open"],
        })

    for k, j_info in jobs_map.items():
        if k not in seen:
            b_info = boards_map.get(k, {"active": 0, "total": 0})
            result.append({
                "provider_id": k,
                "label": k.replace("_", " ").title(),
                "category": "public_feed",
                "auth_required": False,
                "apply_strategy": "direct_url",
                "active_boards": b_info["active"],
                "total_boards": b_info["total"],
                "total_jobs": j_info["total"],
                "verified_open_jobs": j_info["verified_open"],
            })

    result.sort(key=lambda x: (-x["verified_open_jobs"], -x["active_boards"], x["provider_id"]))
    return {
        "api": "free_ats",
        "total_providers": len(result),
        "active_providers_with_jobs": sum(1 for r in result if r["verified_open_jobs"] > 0),
        "providers": result,
    }


def query_free_ats_jobs(
    *,
    user_id: int = 1,
    provider: str = "",
    providers: list[str] | None = None,
    freshness: str = "7d",
    country: str = "",
    workplace: str = "",
    visa: str = "",
    intl: str = "",
    q: str = "",
    exclude_auth_required: bool = False,
    min_score: float = 0.0,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Unified query across all free ATS jobs with optional resume match threshold filtering."""
    init_db()
    orch = DiscoveryOrchestrator()
    freshness_hours = {
        "1h": 1, "appeared_1h": 1, "6h": 6, "24h": 24, "appeared_24h": 24,
        "3d": 72, "7d": 168, "14d": 336, "30d": 720,
    }.get(freshness)
    include_stale = freshness in ("older", "all")

    # Use the complete per-resume index. Apply every filter before SQL pagination.
    with get_db_connection() as conn:
        ranked = min_score > 0 and conn.execute(
            "SELECT 1 FROM search_runs WHERE user_id=?", (user_id,)
        ).fetchone() is not None
    res = orch.query_canonical_jobs(
        providers=providers, match_user=user_id if ranked else None, minimum_score=min_score,
        include_auth_required=not exclude_auth_required,
        freshness_mode=freshness,
        freshness_hours=freshness_hours,
        include_older_than_30d=include_stale,
        country=country,
        ats_provider=provider,
        workplace_type=workplace,
        visa_sponsorship=visa,
        international_eligible=intl,
        search=q,
        limit=500 if min_score > 0 and not ranked else limit,
        offset=0 if min_score > 0 and not ranked else offset,
    )
    jobs = res.get("jobs", [])

    if min_score > 0 and not ranked:
        # Small profile-only catalogs can be scored immediately. Larger ones
        # need the durable index so an HTTP request never scans the catalog.
        if res["total"] > len(jobs):
            from src.matching.pipeline import enqueue_profile
            with get_db_connection() as conn:
                enqueue_profile(conn, user_id)
            return {"api":"free_ats", "jobs":[], "total":0, "state":"queued",
                    "limit":limit, "offset":offset, "min_score":min_score}
        profile = get_candidate_profile(user_id) or {}
        job_ids = [str(j.get("job_id") or "") for j in jobs if j.get("job_id")]
        desc_map: dict[str, str] = {}
        if job_ids:
            placeholders = ",".join("?" for _ in job_ids)
            with get_db_connection() as conn:
                for r in conn.execute(
                    f"SELECT job_id, description FROM canonical_jobs WHERE job_id IN ({placeholders})",
                    job_ids,
                ).fetchall():
                    desc_map[str(r[0])] = str(r[1] or "")

        scored_jobs: list[dict[str, Any]] = []
        for j in jobs:
            try:
                jid = str(j.get("job_id") or "")
                fit_res = evaluate_scraped_job_fit(
                    j.get("title") or "",
                    j.get("company") or j.get("ats_tenant") or "",
                    j.get("description") or desc_map.get(jid, "") or "",
                    user_id=user_id,
                    profile=profile,
                )
                fit = float(fit_res.get("match_score", 0.0))
            except (ValueError, TypeError):
                fit = 0.0
            if fit >= min_score:
                j["match_score"] = round(fit, 4)
                scored_jobs.append(j)
        total = len(scored_jobs)
        jobs = scored_jobs[offset : offset + limit] if limit > 0 else scored_jobs
    else:
        total = res.get("total", len(jobs))

    return {
        "api": "free_ats",
        "jobs": jobs,
        "total": total,
        "limit": limit,
        "offset": offset,
        "freshness": freshness,
        "min_score": min_score,
        "stats": orch.get_extended_stats(),
    }


async def sync_free_ats(
    *,
    keywords: list[str] | None = None,
    providers: list[str] | None = None,
    max_boards: int = 25,
    include_fast_feeds: bool = True,
    include_sweden: bool = True,
    exclude_auth_required: bool = True,
) -> dict[str, Any]:
    """
    Bounded unified sync across free ATS boards and keyless public fast feeds.
    Prevents launching 100k+ concurrent board requests in a single API call.
    """
    init_db()
    bounded_limit = max(0, min(200, int(max_boards)))
    providers_spec = load_ats_providers()
    auth_providers = {
        k.lower() for k, v in providers_spec.items() if bool(v.get("auth_required", False))
    }

    board_configs: list[JobSourceConfig] = []
    if bounded_limit > 0:
        registry = BoardRegistry()
        allowed = {p.strip().lower() for p in providers} if providers else set(providers_spec)
        if exclude_auth_required:
            allowed -= auth_providers
        board_configs = await asyncio.to_thread(
            registry.get_boards, active_only=True, limit=bounded_limit,
            providers=sorted(allowed), due_only=True,
        )

    board_jobs: list[NormalizedJob] = []
    failed_sources = 0
    if board_configs:
        engine = JobDiscoveryEngine()
        board_jobs = await engine.discover_jobs(sources=board_configs, keywords=keywords)
        failed_sources = getattr(engine, "failed_sources", 0)

    orch = DiscoveryOrchestrator()
    fast_feed_summary: dict[str, Any] = {}
    sweden_summary: dict[str, Any] = {}
    if include_fast_feeds:
        ff_res = await FastFeedsConnector().discover()
        fast_feed_summary = await orch.ingest_connector_result(
            ff_res,
            live_verify_forms=False,
            register_active_boards=True,
        )
    if include_sweden:
        jt_res = await JobTechSwedenConnector().discover(lookback_minutes=45)
        if jt_res.jobs or jt_res.boards:
            sweden_summary = await orch.ingest_connector_result(
                jt_res,
                live_verify_forms=False,
                register_active_boards=True,
            )

    return {
        "api": "free_ats",
        "boards_polled": len(board_configs),
        "board_jobs_discovered": len(board_jobs),
        "failed_sources": failed_sources,
        "fast_feeds": fast_feed_summary,
        "sweden_stream": sweden_summary,
    }
