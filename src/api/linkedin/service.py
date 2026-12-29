"""
LinkedIn API Service.

Encapsulates all LinkedIn-specific scraping and job-listing logic independently
from Free ATS boards and Paid APIs:
  1. One-call `scrape_with_resume`: parses uploaded/stored resume -> extracts
     skills & search keywords -> scrapes LinkedIn -> scores against threshold.
  2. `list_linkedin_jobs`: queries only LinkedIn-sourced postings.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from typing import Any

from src.matching.evaluator import evaluate_scraped_job_fit
from src.matching.keyword_expansion import resolve_search_keywords
from src.storage.db import (
    get_candidate_profile,
    get_db_connection,
    get_job_preferences,
    init_db,
    save_job_preferences,
)


def _parse_job_types(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [x.strip() for x in raw.split(",") if x.strip()]
    return ["full-time", "internship"]


async def run_linkedin_scrape(
    *,
    user_id: int,
    keywords: Any = None,
    location: str | None = None,
    job_types: list[str] | None = None,
    num_browsers: int = 2,
    min_score: float = 0.60,
    max_pages: int = 1,
    headless: bool = True,
    target: str = "linkedin",
    progress_callback: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Execute LinkedIn-only keyword search and return matched LinkedIn postings."""
    resolved_keywords, origin = resolve_search_keywords(
        user_provided=keywords,
        user_id=user_id,
    )
    keyword = resolved_keywords[0] if resolved_keywords else "Python Developer"

    if os.environ.get("AUTOBOT_FRONTEND_ONLY") == "1":
        if progress_callback:
            progress_callback(
                "info",
                f"Dynamic UI Mode: Simulating LinkedIn search for {', '.join(resolved_keywords)} ({origin})...",
            )
        await asyncio.sleep(0.2)
        return {
            "keywords": resolved_keywords,
            "origin": origin,
            "jobs_found": 0,
            "matched_jobs": [],
            "simulated": True,
        }

    from src.browser.live_search import (
        run_direct_chrome_search,
        run_direct_google_keyword_search,
    )

    if str(target).lower().strip() == "google_only":
        results = await run_direct_google_keyword_search(
            keyword=keyword,
            location=location,
            headless=headless,
            progress_callback=progress_callback,
            user_id=user_id,
            keep_open=not headless,
        )
        raw_jobs = results or []
    else:
        raw_jobs = await run_direct_chrome_search(
            keywords=resolved_keywords,
            location=location,
            job_types=job_types or ["full-time", "internship"],
            num_browsers=max(1, min(6, int(num_browsers or 2))),
            min_score=min_score,
            max_pages=max(1, int(max_pages or 1)),
            headless=headless,
            progress_callback=progress_callback,
            user_id=user_id,
            keep_open=not headless,
        ) or []

    matched: list[dict[str, Any]] = []
    for item in raw_jobs:
        if isinstance(item, dict):
            score = float(item.get("match_score") or 0.0)
            entry = item
        else:
            score = float(getattr(item, "match_score", 0.0) or 0.0)
            entry = {
                "job_id": getattr(item, "job_id", ""),
                "title": getattr(item, "title", ""),
                "company": getattr(item, "company", ""),
                "location": getattr(item, "location", ""),
                "url": getattr(item, "url", ""),
                "apply_type": getattr(item, "apply_type", "external"),
                "match_score": score,
            }
        if score >= min_score or score == 0.0:
            matched.append(entry)

    return {
        "keywords": resolved_keywords,
        "origin": origin,
        "jobs_found": len(raw_jobs),
        "matched_jobs": matched,
        "simulated": False,
    }


def list_linkedin_jobs(
    *,
    user_id: int,
    min_score: float = 0.0,
    apply_type: str = "",
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Return LinkedIn-only postings stored in SQLite, filtered by fit threshold."""
    init_db()
    with get_db_connection() as conn:
        sql = """
            SELECT
                j.id,
                j.stable_id,
                j.source_name,
                j.title,
                j.company,
                j.location,
                j.description,
                j.application_url,
                j.raw_data,
                j.created_at,
                a.status AS application_status,
                a.apply_type AS app_apply_type,
                a.match_score AS app_match_score,
                a.proof_screenshot,
                me.overall_score AS eval_score
            FROM jobs j
            LEFT JOIN applications a
                ON (a.job_id = j.stable_id OR a.job_id = CAST(j.id AS TEXT))
               AND a.user_id = ?
            LEFT JOIN match_evaluations me ON me.id = (
                SELECT MAX(ev.id) FROM match_evaluations ev WHERE ev.user_id = ? AND ev.job_id = j.id
            )
            WHERE (j.owner_user_id IS NULL OR j.owner_user_id = ?) AND j.status != 'private_unassigned' AND (
                LOWER(j.source_name) LIKE '%linkedin%'
                OR LOWER(j.application_url) LIKE '%linkedin.com%'
                OR LOWER(j.raw_data) LIKE '%linkedin.com%'
            )
        """
        params: list[Any] = [user_id, user_id, user_id]
        if q:
            like_q = f"%{q.lower()}%"
            sql += " AND (LOWER(j.title) LIKE ? OR LOWER(j.company) LIKE ? OR LOWER(j.location) LIKE ?)"
            params.extend([like_q, like_q, like_q])
        sql += " ORDER BY j.id DESC"
        rows = conn.execute(sql, params).fetchall()

    profile = get_candidate_profile(user_id) or {}
    items: list[dict[str, Any]] = []
    easy_count = 0
    external_count = 0

    for row in rows:
        try:
            raw = json.loads(row["raw_data"] or "{}")
            if not isinstance(raw, dict):
                raw = {}
        except (ValueError, TypeError):
            raw = {}

        is_easy = bool(
            raw.get("is_easy_apply") is True
            or str(row["app_apply_type"] or raw.get("apply_type") or "").lower() in ("easy_apply", "easy apply")
            or "easy apply" in str(row["source_name"] or "").lower()
        )
        kind = "easy_apply" if is_easy else "external"
        if apply_type and apply_type.lower() != "all" and kind != apply_type.lower():
            continue

        score = row["app_match_score"]
        if score is None and row["eval_score"] is not None:
            score = float(row["eval_score"]) / 100.0
        if score is None:
            try:
                fit_res = evaluate_scraped_job_fit(
                    row["title"],
                    row["company"] or "",
                    row["description"] or "",
                    user_id=user_id,
                    profile=profile,
                )
                score = float(fit_res.get("match_score", 0.0))
            except (ValueError, TypeError):
                score = 0.0
        score = float(score or 0.0)
        if min_score > 0 and score < min_score:
            continue

        if is_easy:
            easy_count += 1
        else:
            external_count += 1

        items.append({
            "id": row["id"],
            "stable_id": row["stable_id"],
            "title": row["title"],
            "company": row["company"],
            "location": row["location"],
            "source_name": row["source_name"],
            "application_url": row["application_url"],
            "apply_type": kind,
            "is_easy_apply": is_easy,
            "match_score": round(score, 4),
            "status": row["application_status"] or "discovered",
            "proof_screenshot": row["proof_screenshot"] or "",
            "created_at": row["created_at"],
        })

    total = len(items)
    sliced = items[offset : offset + limit] if limit > 0 else items
    return {
        "api": "linkedin",
        "source": "linkedin",
        "total": total,
        "easy_apply_count": easy_count,
        "external_count": external_count,
        "jobs": sliced,
    }


def persist_linkedin_search_preferences(
    *,
    user_id: int,
    job_types: list[str],
    min_score: float,
    answers: dict[str, Any],
    location: str | None = None,
) -> None:
    """Save preferences per candidate. Never write screening answers into shared YAML."""
    from src.matching.pipeline import enqueue
    from src.storage.db import get_db_connection

    existing = get_job_preferences(user_id)
    prefs = {**existing, "employment_types": job_types, "min_fit_threshold": round(min_score * 100, 2)}
    if answers:
        prefs["screening_answers"] = {**(existing.get("screening_answers") or {}), **answers}
    if location is not None:
        prefs["target_locations"] = [location] if location else []
    save_job_preferences(user_id, prefs)
    if job_types != existing["employment_types"]:
        with get_db_connection() as conn:
            enqueue(conn,user_id)
