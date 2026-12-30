"""Deterministic matching, batch threshold evaluation, and keyword expansion routes."""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web

from src.api.shared import get_current_user_id
from src.discovery.models import NormalizedJob, SourceType
from src.matching.evaluator import JobFitEvaluator, evaluate_scraped_job_fit
from src.matching.independent_benchmark import IndependentBenchmarkSuite
from src.matching.keyword_expansion import (
    expand_candidate_keywords,
    search_personalized_jobs,
)
from src.storage.db import (
    get_candidate_profile,
    get_db_connection,
    get_job_preferences,
    init_db,
)


async def evaluate_job_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        job_id = data.get("job_id")
        stable_id = data.get("stable_id")

        with get_db_connection() as conn:
            if stable_id:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE stable_id = ? AND (owner_user_id IS NULL OR owner_user_id = ?) AND status != 'private_unassigned'",
                    (stable_id, user_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ? AND (owner_user_id IS NULL OR owner_user_id = ?) AND status != 'private_unassigned'",
                    (job_id, user_id),
                ).fetchone()

            if not row:
                return web.json_response({"error": "Job not found in database"}, status=404)

            job = NormalizedJob(
                stable_id=row["stable_id"],
                source_name=row["source_name"],
                source_type=SourceType.MANUAL,
                title=row["title"],
                company=row["company"],
                description=row["description"],
                employment_type=row["employment_type"],
                location=row["location"],
                country=row["country"],
                is_remote=bool(row["is_remote"]),
                salary_info=row["salary_info"],
                publication_date=row["publication_date"],
                application_url=row["application_url"],
            )

        evaluator = JobFitEvaluator()
        result = await asyncio.to_thread(evaluator.evaluate_job, user_id=user_id, job=job)
        return web.json_response(result)
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def batch_evaluate_handler(request: web.Request) -> web.Response:
    """Evaluate active jobs (and/or canonical jobs) against the candidate's fit threshold."""
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, TypeError):
        body = {}

    prefs = get_job_preferences(user_id)
    raw_min = body.get("min_score")
    if raw_min is not None and raw_min != "":
        min_score = float(raw_min)
        if min_score > 1.0:
            min_score = min_score / 100.0
    else:
        min_score = float(prefs.get("min_fit_threshold", 60)) / 100.0

    limit = max(1, min(200, int(body.get("limit", 50))))
    source = str(body.get("source", "all")).strip().lower()

    def _run():
        init_db()
        profile = get_candidate_profile(user_id) or {}
        matched: list[dict[str, Any]] = []
        evaluated = 0
        with get_db_connection() as conn:
            if source in ("all", "free_ats", "canonical"):
                rows = conn.execute(
                    """
                    SELECT cj.job_id AS stable_id, cj.title, COALESCE(c.canonical_name, cj.ats_tenant) AS company,
                           cj.location, cj.description, cj.apply_url, cj.ats_provider AS provider
                    FROM canonical_jobs cj
                    LEFT JOIN companies c ON c.id = cj.company_id
                    WHERE cj.job_status = 'OPEN' AND cj.application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                    ORDER BY cj.posted_at DESC, cj.discovered_at DESC, cj.job_id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT stable_id, title, company, location, description, application_url AS apply_url, source_name AS provider
                    FROM jobs
                    WHERE status = 'active' AND (owner_user_id IS NULL OR owner_user_id = ?)
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()

        for r in rows:
            evaluated += 1
            fit_res = evaluate_scraped_job_fit(
                r["title"],
                r["company"] or "",
                r["description"] or "",
                user_id=user_id,
                profile=profile,
            )
            score = float(fit_res.get("match_score", 0.0))
            if score >= min_score:
                matched.append({
                    "stable_id": r["stable_id"],
                    "title": r["title"],
                    "company": r["company"],
                    "location": r["location"],
                    "provider": r["provider"],
                    "apply_url": r["apply_url"],
                    "match_score": round(score, 4),
                    "match_pct": round(score * 100),
                })

        matched.sort(key=lambda item: item["match_score"], reverse=True)
        return evaluated, matched

    evaluated, matched = await asyncio.to_thread(_run)
    return web.json_response({
        "success": True,
        "min_score": min_score,
        "evaluated_count": evaluated,
        "matched_count": len(matched),
        "jobs": matched,
    })


async def get_keyword_expansion_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    return web.json_response(expand_candidate_keywords(user_id).to_dict())


async def get_matching_benchmark_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    return web.json_response(IndependentBenchmarkSuite().run_benchmark().to_dict())


async def get_candidate_search_history_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    res = search_personalized_jobs(user_id=user_id, status_filter="all", limit=25)
    return web.json_response({
        "user_id": user_id,
        "search_history": res.get("jobs", []),
        "expansion": res.get("expansion", {}),
    })


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/v1/matching/evaluate", evaluate_job_handler)
    app.router.add_post("/api/v1/matching/batch-evaluate", batch_evaluate_handler)
    app.router.add_get("/api/v1/matching/expand-keywords", get_keyword_expansion_handler)
    app.router.add_get("/api/v1/matching/benchmark", get_matching_benchmark_handler)

    app.router.add_post("/api/matching/evaluate", evaluate_job_handler)
    app.router.add_get("/api/matching/expand-keywords", get_keyword_expansion_handler)
    app.router.add_get("/api/matching/benchmark", get_matching_benchmark_handler)
    app.router.add_get("/api/candidate/search-history", get_candidate_search_history_handler)
