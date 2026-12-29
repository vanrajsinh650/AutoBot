"""
LinkedIn API HTTP Route Handlers (`/api/v1/linkedin/*` + legacy `/api/search/live`).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from aiohttp import ClientError, web
from playwright.async_api import Error as BrowserError

from src.api.linkedin.service import (
    _parse_job_types,
    list_linkedin_jobs,
    persist_linkedin_search_preferences,
    run_linkedin_scrape,
)
from src.api.shared import (
    execution_manager,
    get_active_config,
    get_current_user_id,
    save_and_parse_resume_bytes,
)
from src.application.workflows import LinkedInWorkflowManager
from src.matching.keyword_expansion import resolve_search_keywords
from src.storage.db import get_job_preferences, is_admin_user
from src.utils.logger import logger


async def linkedin_scrape_with_resume_handler(request: web.Request) -> web.Response:
    """
    One-call LinkedIn API:
      - Accepts multipart upload (`file` = PDF/DOCX/DOC/TXT resume) OR JSON body
        (using stored candidate resume/profile).
      - Extracts skills & search keywords, scrapes LinkedIn independently, and
        filters/scores jobs against `min_score` (default from preferences).
    """
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    if execution_manager.is_running:
        return web.json_response({"error": "An agent task is already running"}, status=409)

    resume_summary: dict[str, Any] | None = None
    params: dict[str, Any] = {}

    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                chunks = bytearray()
                while True:
                    chunk = await part.read_chunk()
                    if not chunk:
                        break
                    chunks.extend(chunk)
                    if len(chunks) > 15 * 1024 * 1024:
                        return web.json_response({"error": "Resume exceeds 15 MB limit."}, status=400)
                try:
                    resume_summary = await asyncio.to_thread(
                        save_and_parse_resume_bytes,
                        discover=False,
                        user_id=user_id,
                        raw_filename=part.filename or "resume.pdf",
                        content_bytes=bytes(chunks),
                    )
                    if resume_summary.get("warning"):
                        return web.json_response({"error": resume_summary["warning"]},status=422)
                except ValueError as exc:
                    return web.json_response({"error": str(exc)}, status=400)
            elif part.name:
                params[part.name] = (await part.text()).strip()
    else:
        try:
            params = await request.json() if request.can_read_body else {}
        except (ValueError, TypeError):
            params = {}

    prefs = get_job_preferences(user_id)
    raw_min = params.get("min_score")
    if raw_min is not None and raw_min != "":
        min_score = float(raw_min)
        if min_score > 1.0:
            min_score = min_score / 100.0
    else:
        min_score = float(prefs.get("min_fit_threshold", 60)) / 100.0

    if not 0.0 <= min_score <= 1.0:
        return web.json_response({"error": "min_score must be between 0.0 and 1.0 (or 0-100)."}, status=400)

    user_kw = params.get("keywords") or params.get("keyword")
    if isinstance(user_kw, str) and user_kw.startswith("["):
        try:
            user_kw = json.loads(user_kw)
        except (ValueError, TypeError):
            return web.json_response({"error":"Invalid request body."},status=400)

    job_types = _parse_job_types(params.get("job_types"))
    num_browsers = max(1, min(6, int(params.get("num_browsers") or 2)))
    max_pages = max(1, min(10, int(params.get("max_pages") or 1)))
    location = str(params.get("location") or "").strip() or None
    wait_for_result = str(params.get("wait", "true")).lower() in ("true", "1", "yes")
    headless = str(params.get("headless", params.get("background", "true"))).lower() not in ("false", "0", "no")

    resolved_keywords, origin = resolve_search_keywords(user_provided=user_kw, user_id=user_id)

    def _cb(lvl: str, msg: str) -> None:
        execution_manager.broadcast("log", {"level": lvl, "message": msg, "user_id": user_id})

    if execution_manager.is_running:
        return web.json_response({"error": "Another search is in progress. Try again shortly."}, status=409)
    execution_manager.user_id = user_id
    execution_manager.is_running = True
    if wait_for_result:
        execution_manager.current_node = "search"
        try:
            result = await run_linkedin_scrape(
                user_id=user_id,
                keywords=resolved_keywords,
                location=location,
                job_types=job_types,
                num_browsers=num_browsers,
                min_score=min_score,
                max_pages=max_pages,
                headless=headless,
                target="linkedin",
                progress_callback=_cb,
            )
        finally:
            execution_manager.is_running = False
            execution_manager.current_node = "idle"
            execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})

        return web.json_response({
            "success": True,
            "api": "linkedin",
            "mode": "sync",
            "resume": resume_summary,
            "min_score": min_score,
            **result,
        })

    async def _bg() -> None:
        execution_manager.current_node = "search"
        execution_manager.broadcast("status", {"state": "running", "node": "search", "user_id": user_id})
        try:
            await run_linkedin_scrape(
                user_id=user_id,
                keywords=resolved_keywords,
                location=location,
                job_types=job_types,
                num_browsers=num_browsers,
                min_score=min_score,
                max_pages=max_pages,
                headless=headless,
                target="linkedin",
                progress_callback=_cb,
            )
        except (OSError, RuntimeError, ValueError, BrowserError, ClientError) as exc:
            logger.exception("Background search failed")
            execution_manager.broadcast("log", {"level": "error", "message": f"LinkedIn search error: {exc}", "user_id": user_id})
        finally:
            execution_manager.is_running = False
            execution_manager.current_node = "idle"
            execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})

    execution_manager.active_task = asyncio.create_task(_bg())
    return web.json_response({
        "success": True,
        "api": "linkedin",
        "mode": "background",
        "resume": resume_summary,
        "keywords": resolved_keywords,
        "origin": origin,
        "min_score": min_score,
    }, status=202)


async def linkedin_jobs_handler(request: web.Request) -> web.Response:
    """List LinkedIn-only scraped postings with match-score filtering."""
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    min_score_raw = request.query.get("min_score", "0").strip()
    try:
        min_score = float(min_score_raw)
        if min_score > 1.0:
            min_score = min_score / 100.0
    except ValueError:
        min_score = 0.0

    data = await asyncio.to_thread(
        list_linkedin_jobs,
        user_id=user_id,
        min_score=min_score,
        apply_type=request.query.get("apply_type", "").strip(),
        q=request.query.get("q", "").strip(),
        limit=int(request.query.get("limit", "50")),
        offset=int(request.query.get("offset", "0")),
    )
    return web.json_response(data)


async def linkedin_status_handler(request: web.Request) -> web.Response:
    """Return LinkedIn scraper status."""
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    status = execution_manager.status_for(user_id)
    return web.json_response({
        "api": "linkedin",
        "status": status["state"],
        "current_node": status["node"],
        "active_user_id": user_id if status["state"] == "running" else None,
    })


async def linkedin_stop_handler(request: web.Request) -> web.Response:
    """Stop active LinkedIn execution."""
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required to stop agent"}, status=401)
    active_user = execution_manager.user_id
    if active_user is not None and active_user != user_id and not is_admin_user(user_id):
        return web.json_response(
            {"error": "Forbidden: Cannot stop agent execution initiated by another user."},
            status=403,
        )
    if execution_manager.active_task and not execution_manager.active_task.done():
        execution_manager.active_task.cancel()
        execution_manager.is_running = False
        execution_manager.current_node = "idle"
        execution_manager.broadcast("log", {"level": "warning", "message": "LinkedIn execution cancelled by user.", "user_id": user_id})
        execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})
        return web.json_response({"success": True, "message": "LinkedIn execution stopped."})
    return web.json_response({"error": "No active execution to stop"}, status=400)


async def search_live_handler(request: web.Request) -> web.Response:
    """Legacy `/api/search/live` endpoint preserved for the dashboard UI."""
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    body: dict[str, Any] = {}
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, TypeError):
        return web.json_response({"error":"Invalid request body."},status=400)

    if execution_manager.is_running:
        return web.json_response({"error": "Another search is in progress. Try again shortly."}, status=409)
    user_input = body.get("keywords") or body.get("keyword")
    job_types = body.get("job_types") or ["full-time", "internship"]
    num_browsers = max(1, min(6, int(body.get("num_browsers", 2))))
    prefs = get_job_preferences(user_id)
    min_score = float(body.get("min_score", prefs["min_fit_threshold"] / 100))
    if not 0 <= min_score <= 1:
        return web.json_response({"error": "min_score must be between 0 and 1"}, status=400)

    answers = body.get("answers") or {}
    if bool(body.get("save_settings", False)):
        persist_linkedin_search_preferences(
            user_id=user_id,
            job_types=job_types,
            min_score=min_score,
            answers=answers,
            location=body.get("location"),
        )

    resolved_keywords, origin = resolve_search_keywords(user_provided=user_input, user_id=user_id)
    location = body.get("location")
    target = str(body.get("target", "google")).lower().strip()
    background_param = body.get("background")
    if background_param is None:
        background_param = body.get("headless")
    if background_param is None:
        background_param = True
    headless = bool(background_param)
    max_pages_cfg = int(body.get("max_pages") or getattr(getattr(get_active_config(), "agent", None), "max_pages", 3) or 3)

    execution_manager.user_id = user_id

    async def _execute_search():
        execution_manager.current_node = "search"
        execution_manager.broadcast("status", {"state": "running", "node": "search", "user_id": user_id})
        execution_manager.broadcast("log", {
            "level": "info",
            "message": f"Search keywords resolved ({origin}): {', '.join(resolved_keywords)} [Browsers: {num_browsers}, Types: {', '.join(job_types)}]",
            "user_id": user_id,
        })
        try:
            def cb(lvl: str, msg: str):
                execution_manager.broadcast("log", {"level": lvl, "message": msg, "user_id": user_id})
                if any(k in msg for k in ("Matched:", "Discovered", "Resolved direct ATS", "Filtered low-fit", "complete")):
                    execution_manager.broadcast("portal_update", {"job_id": None, "status": "discovered", "user_id": user_id})

            await run_linkedin_scrape(
                user_id=user_id,
                keywords=resolved_keywords,
                location=location,
                job_types=job_types,
                num_browsers=num_browsers,
                min_score=min_score,
                max_pages=max_pages_cfg,
                headless=headless,
                target=target,
                progress_callback=cb,
            )
            from src.matching.pipeline import refresh_matches
            refresh_matches(user_id)
            execution_manager.broadcast("log", {"level": "success", "message": "LinkedIn Chrome search completed.", "user_id": user_id})
        except (OSError, RuntimeError, ValueError, BrowserError, ClientError) as e:
            logger.exception("Search task failed")
            execution_manager.broadcast("log", {"level": "error", "message": f"Search error: {e}", "user_id": user_id})
        finally:
            execution_manager.is_running = False
            execution_manager.current_node = "idle"
            execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})

    execution_manager.is_running = True
    execution_manager.active_task = asyncio.create_task(_execute_search())
    return web.json_response({"success": True, "message": f"Direct Chrome search ({target}) started."})


async def confirm_linkedin_submission_handler(request: web.Request) -> web.Response:
    """Record verified candidate manual submission on LinkedIn."""
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        stable_id = data.get("stable_id", "")
        confirmed = data.get("confirmed") is True
        notes = data.get("notes", "")

        manager = LinkedInWorkflowManager()
        ok = manager.record_submission(
            user_id=user_id,
            job_stable_id=stable_id,
            user_confirmed=confirmed,
            notes=notes,
        )
        if not ok:
            return web.json_response({"error": "Failed to record submission: confirmation required or job missing."}, status=400)

        return web.json_response({"success": True, "message": "Application recorded in tracker as submitted."})
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


def register_routes(app: web.Application) -> None:
    """Register dedicated v1 LinkedIn routes and legacy aliases."""
    app.router.add_post("/api/v1/linkedin/scrape-with-resume", linkedin_scrape_with_resume_handler)
    app.router.add_get("/api/v1/linkedin/jobs", linkedin_jobs_handler)
    app.router.add_get("/api/v1/linkedin/status", linkedin_status_handler)
    app.router.add_post("/api/v1/linkedin/stop", linkedin_stop_handler)
    app.router.add_post("/api/v1/linkedin/confirm-submission", confirm_linkedin_submission_handler)

    # Legacy endpoints preserved
    app.router.add_post("/api/search/live", search_live_handler)
    app.router.add_post("/api/application/confirm-linkedin", confirm_linkedin_submission_handler)
