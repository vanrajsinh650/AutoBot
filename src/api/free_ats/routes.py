"""
Unified Free ATS API Route Handlers (`/api/v1/free-ats/*` + legacy `/api/discovery/*`).
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from aiohttp import web

from src.api.free_ats.service import (
    list_free_ats_providers,
    query_free_ats_jobs,
    sync_free_ats,
)
from src.api.shared import get_current_user_id
from src.application.workflows import LinkedInWorkflowManager
from src.discovery.board_registry import BoardRegistry
from src.discovery.models import JobSourceConfig
from src.discovery.orchestrator import DiscoveryOrchestrator
from src.discovery.registry import JobDiscoveryEngine
from src.discovery.sources.manifest import (
    load_ats_providers,
    load_discovery_policy,
    load_source_manifest,
)
from src.matching.pipeline import refresh_matches
from src.storage.db import (
    get_db_connection,
    get_job_preferences,
    init_db,
    is_admin_user,
)

# ── Unified v1 Free ATS Endpoints ─────────────────────────────────

async def v1_free_ats_providers_handler(request: web.Request) -> web.Response:
    from src.application.providers import capability_matrix

    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    data = await asyncio.to_thread(list_free_ats_providers)
    return web.json_response({**data, "capabilities": capability_matrix()})


async def v1_free_ats_jobs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    try:
        raw = request.query.get("min_score")
        min_score = float(raw) if raw else get_job_preferences(user_id)["min_fit_threshold"] / 100
        if min_score > 1:
            min_score /= 100
        if not 0 <= min_score <= 1:
            raise ValueError
        limit = max(1, min(int(request.query.get("limit","50")),200))
        offset = max(0,int(request.query.get("offset","0")))
    except ValueError:
        return web.json_response({"error":"Invalid min_score, limit or offset."},status=400)

    providers_raw = request.query.get("providers", "").strip()
    providers = [p.strip() for p in providers_raw.split(",") if p.strip()] if providers_raw else None

    data = await asyncio.to_thread(
        query_free_ats_jobs,
        user_id=user_id,
        provider=request.query.get("provider", "").strip(),
        providers=providers,
        freshness=request.query.get("freshness", "7d").strip() or "7d",
        country=request.query.get("country", "").strip(),
        workplace=request.query.get("workplace", "").strip(),
        visa=request.query.get("visa", "").strip(),
        intl=request.query.get("intl", "").strip(),
        q=request.query.get("q", "").strip(),
        exclude_auth_required=request.query.get("exclude_auth_required", "false").lower() in ("1", "true", "yes"),
        min_score=min_score,
        limit=limit,
        offset=offset,
    )
    return web.json_response(data)


async def v1_free_ats_sync_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, TypeError):
        body = {}

    keywords = body.get("keywords")
    if isinstance(keywords, str):
        keywords = [k.strip() for k in keywords.split(",") if k.strip()]
    providers = body.get("providers")
    if isinstance(providers, str):
        providers = [p.strip() for p in providers.split(",") if p.strip()]

    res = await sync_free_ats(
        keywords=keywords,
        providers=providers,
        max_boards=int(body.get("max_boards", 25)),
        include_fast_feeds=bool(body.get("include_fast_feeds", True)),
        include_sweden=bool(body.get("include_sweden", True)),
        exclude_auth_required=bool(body.get("exclude_auth_required", True)),
    )
    refresh_matches(user_id)
    return web.json_response({"success": True, **res})


# ── Legacy Discovery / ATS Handlers (Preserved) ───────────────────

async def get_sources_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    limit = int(request.query.get("limit", "100") or "100")

    def _load_sources():
        engine = JobDiscoveryEngine()
        srcs = engine.get_sources(limit=limit or 500, offset=int(request.query.get("offset", "0")))
        return [s.model_dump() for s in srcs]

    return web.json_response({"sources": await asyncio.to_thread(_load_sources)})


async def add_source_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    if not is_admin_user(user_id):
        return web.json_response(
            {"error": "Forbidden: Administrator privileges required to configure job sources."},
            status=403,
        )

    try:
        data = await request.json()
        src = JobSourceConfig(**data)
        engine = JobDiscoveryEngine()
        engine.register_source(src)
        return web.json_response({"success": True, "source": src.model_dump()})
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)


async def discover_jobs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    try:
        engine = JobDiscoveryEngine()
        body = {}
        try:
            body = await request.json() if request.can_read_body else {}
        except (ValueError, TypeError):
            return web.json_response({"error":"Invalid request body."},status=400)
        keywords = body.get("keywords") or get_job_preferences(user_id).get("target_roles")
        jobs = await engine.discover_jobs(keywords=keywords)
        refresh_matches(user_id)
        return web.json_response({
            "success": True,
            "discovered_count": len(jobs),
            "jobs": [j.model_dump() for j in jobs[:100]],
            "failed_sources": getattr(engine, "failed_sources", 0),
        })
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def import_job_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        title = data.get("title", "").strip()
        company = data.get("company", "").strip()
        description = data.get("description", "").strip()
        app_url = data.get("application_url", "").strip()

        if not title or not company or not description:
            return web.json_response({"error": "Title, company, and description are required."}, status=400)
        if app_url and not app_url.lower().startswith(("http://", "https://")):
            return web.json_response({"error": "application_url must be an http(s) URL."}, status=400)

        manager = LinkedInWorkflowManager()
        job = manager.import_job(
            user_id=user_id,
            title=title,
            company=company,
            description=description,
            application_url=app_url,
            location=data.get("location", ""),
            salary_info=data.get("salary_info", ""),
        )

        refresh_matches(user_id)
        return web.json_response({
            "success": True,
            "job": job.model_dump(),
            "message": "Job imported successfully without automated scraping.",
        })
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)


async def get_discovered_jobs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    init_db()
    limit = int(request.query.get("limit", "50"))
    offset = int(request.query.get("offset", "0"))
    query = request.query.get("q", "").strip().lower()
    source = request.query.get("source", "").strip().lower()
    status = request.query.get("status", "active").strip().lower()
    employment_type = request.query.get("employment_type", "").strip().lower()
    workplace_type = request.query.get("workplace_type", "").strip().lower()
    country = request.query.get("country", "").strip().lower()

    with get_db_connection() as conn:
        sql = (
            "SELECT j.*, me.overall_score as fit_score, me.eligibility_status "
            "FROM jobs j "
            "LEFT JOIN match_evaluations me ON me.id = ("
            "SELECT MAX(ev.id) FROM match_evaluations ev WHERE ev.user_id = ? AND ev.job_id = j.id) "
            "WHERE (j.owner_user_id IS NULL OR j.owner_user_id = ?) AND j.status != 'private_unassigned'"
        )
        params: list[Any] = [user_id, user_id]

        if status != "all":
            sql += " AND j.status = ?"
            params.append(status)
        if query:
            sql += " AND (LOWER(j.title) LIKE ? OR LOWER(j.company) LIKE ?)"
            params.extend([f"%{query}%", f"%{query}%"])
        if source:
            sql += " AND LOWER(j.source_name) = ?"
            params.append(source)
        if employment_type:
            sql += " AND LOWER(j.employment_type) = ?"
            params.append(employment_type)
        if workplace_type:
            sql += " AND (LOWER(j.workplace_type) = ? OR (? = 'remote' AND j.is_remote = 1))"
            params.extend([workplace_type, workplace_type])
        if country:
            sql += " AND (LOWER(j.country) = ? OR j.country = '')"
            params.append(country)

        min_score_str = request.query.get("min_score", "").strip()
        if min_score_str:
            try:
                min_score = float(min_score_str)
                sql += " AND me.overall_score >= ?"
                params.append(min_score * 100 if min_score <= 1 else min_score)
            except ValueError:
                pass

        sql += " ORDER BY j.id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        rows = conn.execute(sql, params).fetchall()

    jobs = [dict(r) for r in rows]
    for job in jobs:
        # Provider payloads and importer identifiers are not dashboard fields.
        job.pop("raw_data", None)
        job.pop("owner_user_id", None)

    matching_only = request.query.get("matching_only", "").lower() in ("true", "1")
    if matching_only:
        from src.matching.evaluator import is_job_matching_resume
        filtered_jobs = []
        for row_dict in jobs:
            is_ok, _ = is_job_matching_resume(
                title=row_dict.get("title", ""),
                description=row_dict.get("description", ""),
                user_id=user_id,
            )
            if is_ok:
                filtered_jobs.append(row_dict)
        return web.json_response({"jobs": filtered_jobs})

    return web.json_response({"jobs": jobs})


async def get_sources_health_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    limit = min(max(1, int(request.query.get("limit", "100") or "100")), 500)

    def _load_health():
        init_db()
        registry = BoardRegistry()
        sliced = registry.get_boards(limit=limit, health=True, offset=int(request.query.get("offset", "0")))
        with get_db_connection() as conn:
            health_list = []
            for b in sliced:
                source_prefix = f"{b.source_type.value}:{b.board_token_or_slug}:"
                prefix_end = source_prefix + "\uffff"
                row = conn.execute(
                    """
                    SELECT
                        COUNT(CASE WHEN status = 'active' THEN 1 END) as active_jobs,
                        COUNT(CASE WHEN status = 'expired' THEN 1 END) as expired_jobs,
                        MAX(last_verified_at) as latest_verification
                    FROM jobs
                    WHERE stable_id >= ? AND stable_id < ?
                    """,
                    (source_prefix, prefix_end),
                ).fetchone()
                active_count = row["active_jobs"] if row else 0
                expired_count = row["expired_jobs"] if row else 0
                latest_ver = row["latest_verification"] if row else None

                health_list.append({
                    "name": b.name,
                    "source_type": b.source_type.value,
                    "board_slug": b.board_token_or_slug,
                    "status": b.status,
                    "is_active": b.is_active,
                    "refresh_interval": b.refresh_interval,
                    "concurrency_limit": b.concurrency_limit,
                    "last_synced_at": b.last_synced_at or latest_ver or "Never",
                    "last_success_at": getattr(b, "last_success_at", None) or b.last_synced_at or latest_ver or "Never",
                    "last_failure_at": getattr(b, "last_failure_at", None),
                    "next_sync_at": getattr(b, "next_sync_at", None),
                    "last_sync_complete": getattr(b, "last_sync_complete", False),
                    "last_retrieved_count": getattr(b, "last_retrieved_count", 0),
                    "last_expired_count": getattr(b, "last_expired_count", 0),
                    "failure_count": b.failure_count,
                    "last_error": b.last_error,
                    "active_jobs_count": active_count,
                    "expired_jobs_count": expired_count,
                })
            total = conn.execute("SELECT count(*) FROM job_sources").fetchone()[0]
        return health_list, total

    health_list, total_boards = await asyncio.to_thread(_load_health)
    return web.json_response({"sources": health_list, "total_boards": total_boards})


async def get_sync_runs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    registry = BoardRegistry()
    limit = int(request.query.get("limit", "50"))
    return web.json_response({"sync_runs": registry.get_sync_runs(limit=limit)})


async def get_personalized_jobs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    status_filter = request.query.get("status", "active")
    limit = int(request.query.get("limit", "50"))
    from src.matching.keyword_expansion import search_personalized_jobs
    res = search_personalized_jobs(user_id=user_id, status_filter=status_filter, limit=limit)
    return web.json_response(res)


async def get_canonical_jobs_handler(request: web.Request) -> web.Response:
    freshness = request.query.get("freshness", "7d").strip()
    freshness_hours = {
        "1h": 1, "appeared_1h": 1, "6h": 6, "24h": 24, "appeared_24h": 24,
        "3d": 72, "7d": 168, "14d": 336, "30d": 720,
    }.get(freshness)
    include_stale = freshness in ("older", "all")
    include_auth = request.query.get("include_auth", "1") not in ("0", "false", "no")
    limit = min(int(request.query.get("limit", "50") or 50), 200)
    offset = max(0, int(request.query.get("offset", "0") or 0))

    def _load():
        orch = DiscoveryOrchestrator()
        res = orch.query_canonical_jobs(
            include_auth_required=include_auth,
            freshness_mode=freshness,
            freshness_hours=freshness_hours,
            include_older_than_30d=include_stale,
            country=request.query.get("country", ""),
            ats_provider=request.query.get("provider", ""),
            workplace_type=request.query.get("workplace", ""),
            visa_sponsorship=request.query.get("visa", ""),
            relocation_assistance=request.query.get("relocation", ""),
            international_eligible=request.query.get("intl", ""),
            search=request.query.get("q", ""),
            limit=limit,
            offset=offset,
        )
        return res, orch.get_extended_stats()

    res, stats = await asyncio.to_thread(_load)
    return web.json_response({
        "jobs": res["jobs"],
        "total": res["total"],
        "limit": res["limit"],
        "offset": res["offset"],
        "freshness": freshness,
        "providers": sorted(load_ats_providers()),
        "stats": stats,
    })


async def get_discovery_manifest_handler(request: web.Request) -> web.Response:
    policy = load_discovery_policy()
    manifest_spec = load_source_manifest()
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT sr.source_id, sr.name, sr.category, sr.license, sr.commercial_allowed,
                   sr.requires_credentials, sr.paid, sr.enabled, sr.frequency, sr.availability,
                   sr.last_run_at, sr.last_status, sr.config_json,
                   COALESCE(su.records_retrieved, 0), COALESCE(su.estimated_cost_usd, 0.0), COALESCE(su.quota_limit, 0),
                   COALESCE(ic.total_processed, 0), COALESCE(ic.imported_count, 0),
                   COALESCE(ic.duplicate_count, 0), COALESCE(ic.rejected_count, 0)
            FROM source_registry sr
            LEFT JOIN source_usage su ON su.source_id = sr.source_id AND su.period_ym = strftime('%Y-%m', 'now')
            LEFT JOIN ingestion_checkpoints ic ON ic.source_id = sr.source_id
            ORDER BY sr.category, sr.source_id
            """
        ).fetchall()

    if not rows and manifest_spec:
        sources = []
        for sid, spec in sorted(manifest_spec.items(), key=lambda kv: (kv[1].get("category", ""), kv[0])):
            cred_env = spec.get("credential_env", "")
            has_creds = bool(os.environ.get(cred_env)) if cred_env else True
            avail = spec.get("availability") or ("missing_credentials" if spec.get("requires_credentials") and not has_creds else "available")
            sources.append({
                "source_id": sid,
                "name": spec.get("name", sid),
                "category": spec.get("category", "dataset"),
                "license": spec.get("license", "Unknown"),
                "commercial_allowed": bool(spec.get("commercial_allowed", True)),
                "requires_credentials": bool(spec.get("requires_credentials", False)),
                "credential_env": cred_env,
                "paid": bool(spec.get("paid", False)),
                "enabled": bool(spec.get("enabled_by_default", False) and avail == "available"),
                "frequency": spec.get("frequency", "daily"),
                "availability": avail,
                "last_run_at": "",
                "last_status": "",
                "records_this_month": 0,
                "spent_usd_this_month": 0.0,
                "free_quota_limit": int(spec.get("free_monthly_records", 0)),
            })
        return web.json_response({"sources": sources, "budget": policy.get("budget", {})})

    sources = []
    for r in rows:
        try:
            cfg_obj = json.loads(r[12] or "{}")
        except (ValueError, TypeError):
            cfg_obj = {}
        sources.append({
            "source_id": r[0],
            "name": r[1],
            "category": r[2],
            "license": r[3],
            "commercial_allowed": bool(r[4]),
            "requires_credentials": bool(r[5]),
            "credential_env": cfg_obj.get("credential_env", ""),
            "paid": bool(r[6]),
            "enabled": bool(r[7]),
            "frequency": r[8],
            "availability": r[9],
            "last_run_at": r[10],
            "last_status": r[11],
            "records_this_month": r[13],
            "spent_usd_this_month": r[14],
            "free_quota_limit": r[15],
            "total_processed": r[16] if len(r) > 16 else 0,
            "boards_imported": r[17] if len(r) > 17 else 0,
            "duplicates_prevented": r[18] if len(r) > 18 else 0,
            "rejected": r[19] if len(r) > 19 else 0,
        })
    return web.json_response({"sources": sources, "budget": policy.get("budget", {})})


async def get_canonical_companies_handler(request: web.Request) -> web.Response:
    def _load():
        with get_db_connection() as conn:
            top_rows = conn.execute(
                """
                SELECT c.id, c.canonical_name, c.primary_domain, c.website_url, c.metadata_json,
                       c.industry, c.hq_country, c.company_size, c.career_page_url, c.ats_provider, c.last_synced_at,
                       jc.job_count
                FROM (
                    SELECT company_id, COUNT(*) AS job_count
                    FROM canonical_jobs
                    WHERE job_status = 'OPEN'
                    GROUP BY company_id
                    ORDER BY job_count DESC
                    LIMIT 200
                ) jc
                JOIN companies c ON c.id = jc.company_id
                ORDER BY jc.job_count DESC, c.canonical_name ASC
                """
            ).fetchall()
            rows = list(top_rows)
            if len(rows) < 200:
                existing_ids = {r[0] for r in rows}
                extra = conn.execute(
                    """
                    SELECT c.id, c.canonical_name, c.primary_domain, c.website_url, c.metadata_json,
                           c.industry, c.hq_country, c.company_size, c.career_page_url, c.ats_provider, c.last_synced_at,
                           0 AS job_count
                    FROM companies c
                    ORDER BY c.canonical_name ASC
                    LIMIT ?
                    """,
                    (200 + len(existing_ids),),
                ).fetchall()
                for r in extra:
                    if r[0] not in existing_ids:
                        rows.append(r)
                        existing_ids.add(r[0])
                        if len(rows) >= 200:
                            break
            board_counts: dict[str, int] = {}
            cids = [r[0] for r in rows]
            if cids:
                placeholders = ",".join("?" * len(cids))
                for bid_row in conn.execute(
                    f"SELECT company_id, COUNT(*) FROM ats_boards WHERE company_id IN ({placeholders}) GROUP BY company_id",
                    cids,
                ).fetchall():
                    board_counts[bid_row[0]] = int(bid_row[1])
            return rows, board_counts

    rows, board_counts = await asyncio.to_thread(_load)
    return web.json_response({
        "companies": [
            {
                "id": r[0], "name": r[1], "domain": r[2], "website_url": r[3],
                "industry": r[5], "hq_country": r[6], "company_size": r[7],
                "career_page_url": r[8], "ats_provider": r[9], "last_synced_at": r[10],
                "board_count": board_counts.get(r[0], 0), "job_count": r[11],
            }
            for r in rows
        ]
    })


async def get_canonical_boards_handler(request: web.Request) -> web.Response:
    def _load():
        with get_db_connection() as conn:
            return conn.execute(
                """
                SELECT b.id, c.canonical_name, b.provider, b.tenant_key, b.career_site_key,
                       b.board_url, b.api_url, b.status, b.last_verified_at
                FROM ats_boards b
                LEFT JOIN companies c ON c.id = b.company_id
                ORDER BY b.provider, b.tenant_key
                LIMIT 200
                """
            ).fetchall()

    rows = await asyncio.to_thread(_load)
    return web.json_response({
        "boards": [
            {
                "id": r[0], "company": r[1], "provider": r[2], "tenant_key": r[3],
                "career_site_key": r[4], "board_url": r[5], "api_url": r[6],
                "status": r[7], "last_verified_at": r[8],
            }
            for r in rows
        ]
    })


async def get_merge_history_handler(request: web.Request) -> web.Response:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, source_job_id, target_job_id, merge_reason, similarity_score, status, created_at, reverted_at
            FROM job_merge_history
            ORDER BY id DESC
            LIMIT 100
            """
        ).fetchall()
    return web.json_response({
        "merges": [
            {
                "id": r[0], "source_job_id": r[1], "target_job_id": r[2],
                "reason": r[3], "similarity_score": r[4], "status": r[5],
                "created_at": r[6], "reverted_at": r[7],
            }
            for r in rows
        ]
    })


async def revert_merge_handler(request: web.Request) -> web.Response:
    from src.discovery.identity.deduplicator import CanonicalDeduplicator
    raw_id = request.match_info.get("id", "")
    if not raw_id.isdigit():
        return web.json_response({"error": "Invalid merge ID"}, status=400)
    dedup = CanonicalDeduplicator()
    with get_db_connection() as conn:
        ok = dedup.revert_merge(conn, int(raw_id))
    if not ok:
        return web.json_response({"error": "Merge record not found or not revertible"}, status=404)
    return web.json_response({"success": True})


async def get_verification_queue_handler(request: web.Request) -> web.Response:
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT cj.job_id, c.canonical_name, cj.title, cj.ats_provider, cj.job_url, cj.apply_url, cj.application_status
            FROM canonical_jobs cj
            LEFT JOIN companies c ON c.id = cj.company_id
            WHERE cj.job_status = 'OPEN' AND cj.application_status NOT IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
            ORDER BY cj.updated_at DESC
            LIMIT 100
            """
        ).fetchall()
    return web.json_response({
        "queue": [
            {
                "job_id": r[0], "company": r[1], "title": r[2], "provider": r[3],
                "job_url": r[4], "apply_url": r[5], "application_status": r[6],
            }
            for r in rows
        ]
    })


async def resolve_discovery_url_handler(request: web.Request) -> web.Response:
    from src.discovery.applications.form_resolver import ApplicationFormResolver
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    url = str(data.get("url") or "").strip()
    if not url:
        return web.json_response({"error": "url is required"}, status=400)

    res = await ApplicationFormResolver().resolve(
        job_url=url,
        apply_url_hint=str(data.get("apply_url_hint") or "").strip(),
        expected_company_name=str(data.get("company") or "").strip(),
        expected_job_id=str(data.get("job_id") or "").strip(),
        live_fetch=bool(data.get("live_fetch", False)),
    )
    return web.json_response({
        "form_url": res.form_url,
        "normalized_form_url": res.normalized_form_url,
        "provider": res.provider,
        "form_kind": res.form_kind,
        "verification_status": res.verification_status,
        "employer_verified": res.employer_verified,
        "job_id_verified": res.job_id_verified,
        "reason": res.reason,
    })


async def get_scheduler_status_handler(request: web.Request) -> web.Response:
    from src.discovery.scheduler import DiscoveryScheduler
    for v in request.app.values():
        if isinstance(v, DiscoveryScheduler):
            return web.json_response(v.get_status())
    return web.json_response(DiscoveryScheduler().get_status())


async def pause_scheduler_handler(request: web.Request) -> web.Response:
    from src.discovery.scheduler import DiscoveryScheduler
    for v in request.app.values():
        if isinstance(v, DiscoveryScheduler):
            v.pause()
            return web.json_response(v.get_status())
    return web.json_response({"running": False, "paused": True})


async def resume_scheduler_handler(request: web.Request) -> web.Response:
    from src.discovery.scheduler import DiscoveryScheduler
    for v in request.app.values():
        if isinstance(v, DiscoveryScheduler):
            v.resume()
            return web.json_response(v.get_status())
    return web.json_response({"running": False, "paused": False})


async def promote_fast_tier_handler(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except (ValueError, TypeError):
        data = {}
    keywords = data.get("keywords") or []
    if isinstance(keywords, str):
        keywords = [k.strip() for k in keywords.split(",") if k.strip()]
    promoted = BoardRegistry().promote_boards_for_keywords(keywords, limit=int(data.get("limit") or 150))
    return web.json_response({"status": "ok", "boards_promoted_tier_s": promoted, "keywords": keywords})


async def sync_fast_feeds_handler(request: web.Request) -> web.Response:
    from src.discovery.sources.fast_feeds import FastFeedsConnector
    from src.discovery.sources.national_feeds import JobTechSwedenConnector

    try:
        data = await request.json()
    except (ValueError, TypeError):
        data = {}
    feeds = data.get("feeds") if isinstance(data, dict) else None
    include_sweden = bool(data.get("include_sweden", True)) if isinstance(data, dict) else True
    ff_res = await FastFeedsConnector().discover(feeds=feeds)
    orch = DiscoveryOrchestrator()
    summary = await orch.ingest_connector_result(ff_res, live_verify_forms=False, register_active_boards=True)
    sweden_summary: dict[str, Any] = {}
    if include_sweden:
        jt_res = await JobTechSwedenConnector().discover(lookback_minutes=int(data.get("lookback_minutes") or 45))
        if jt_res.jobs or jt_res.boards:
            sweden_summary = await orch.ingest_connector_result(jt_res, live_verify_forms=False, register_active_boards=True)
        all_boards = list(ff_res.boards) + list(jt_res.boards)
    else:
        all_boards = list(ff_res.boards)
    if all_boards:
        BoardRegistry().promote_boards_to_tier_s(
            [(b.provider, b.tenant_key) for b in all_boards if b.provider and b.tenant_key],
            refresh_interval=600,
        )
    return web.json_response({
        "status": "ok",
        "summary": summary,
        "sweden_stream": sweden_summary,
        "feed_details": json.loads(ff_res.message or "{}"),
    })


def register_routes(app: web.Application) -> None:
    """Register unified v1 Free ATS routes and legacy `/api/discovery/*` aliases."""
    app.router.add_get("/api/v1/free-ats/providers", v1_free_ats_providers_handler)
    app.router.add_get("/api/v1/free-ats/jobs", v1_free_ats_jobs_handler)
    app.router.add_post("/api/v1/free-ats/sync", v1_free_ats_sync_handler)
    app.router.add_get("/api/v1/free-ats/boards", get_canonical_boards_handler)
    app.router.add_post("/api/v1/free-ats/boards", add_source_handler)
    app.router.add_get("/api/v1/free-ats/health", get_sources_health_handler)
    app.router.add_get("/api/v1/free-ats/scheduler", get_scheduler_status_handler)
    app.router.add_post("/api/v1/free-ats/resolve-form", resolve_discovery_url_handler)

    # Legacy endpoints preserved
    app.router.add_get("/api/discovery/sources", get_sources_handler)
    app.router.add_get("/api/discovery/sources/health", get_sources_health_handler)
    app.router.add_get("/api/discovery/sync-runs", get_sync_runs_handler)
    app.router.add_post("/api/discovery/sources", add_source_handler)
    app.router.add_post("/api/discovery/run", discover_jobs_handler)
    app.router.add_post("/api/discovery/import", import_job_handler)
    app.router.add_get("/api/discovery/jobs", get_discovered_jobs_handler)
    app.router.add_get("/api/discovery/personalized", get_personalized_jobs_handler)
    app.router.add_get("/api/discovery/canonical-jobs", get_canonical_jobs_handler)
    app.router.add_get("/api/discovery/manifest", get_discovery_manifest_handler)
    app.router.add_get("/api/discovery/companies", get_canonical_companies_handler)
    app.router.add_get("/api/discovery/boards", get_canonical_boards_handler)
    app.router.add_get("/api/discovery/merges", get_merge_history_handler)
    app.router.add_post("/api/discovery/merges/{id}/revert", revert_merge_handler)
    app.router.add_get("/api/discovery/verification-queue", get_verification_queue_handler)
    app.router.add_post("/api/discovery/resolve-url", resolve_discovery_url_handler)
    app.router.add_get("/api/discovery/scheduler/status", get_scheduler_status_handler)
    app.router.add_post("/api/discovery/scheduler/pause", pause_scheduler_handler)
    app.router.add_post("/api/discovery/scheduler/resume", resume_scheduler_handler)
    app.router.add_post("/api/discovery/scheduler/promote-keywords", promote_fast_tier_handler)
    app.router.add_post("/api/discovery/fast-feeds/sync", sync_fast_feeds_handler)
