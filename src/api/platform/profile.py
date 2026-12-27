"""Candidate profile, preferences, and multi-format resume upload route handlers."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp import web

from src.api.shared import (
    MAX_RESUME_BYTES,
    execution_manager,
    get_active_config,
    get_current_user_id,
    resolve_path,
    save_and_parse_resume_bytes,
)
from src.matching.keyword_expansion import resolve_search_keywords
from src.matching.pipeline import enqueue
from src.storage.db import (
    get_candidate_profile,
    get_db_connection,
    get_job_preferences,
    get_resume_versions,
    save_candidate_profile,
    save_job_preferences,
)
from src.utils.logger import logger


async def get_profile_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    profile = get_candidate_profile(user_id)

    versions = [v for v in get_resume_versions(user_id) if v["is_active"]]
    resume_path = None
    if versions:
        cand_path = Path(versions[0]["file_path"])
        if cand_path.exists():
            resume_path = cand_path

    if resume_path is None and user_id == 1:
        cfg = get_active_config()
        legacy_path = resolve_path(cfg.profile.resume_path)
        if legacy_path.exists():
            resume_path = legacy_path

    sections_grouped: dict[str, list[str]] = {}
    total_chunks = 0

    if resume_path and resume_path.exists():
        from src.ingestion.resume_parser import parse_resume
        try:
            chunks = await asyncio.to_thread(parse_resume, resume_path)
            total_chunks = len(chunks)
            for c in chunks:
                sections_grouped.setdefault(c.section.value, []).append(c.content)
        except (ValueError, OSError):
            logger.warning("Stored resume text unavailable for user %s", user_id)

    return web.json_response({
        "found": (resume_path is not None and resume_path.exists()) or (profile is not None),
        "path": str(resume_path or ""),
        "total_chunks": total_chunks,
        "sections": sections_grouped,
        "candidate_profile": profile or {},
    })


async def upload_resume_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        reader = await request.multipart()
        field = await reader.next()
        if not field or field.name != "file":
            return web.json_response({"error": "No file field uploaded in form data"}, status=400)

        content_bytes = bytearray()
        while True:
            chunk = await field.read_chunk()
            if not chunk:
                break
            content_bytes.extend(chunk)
            if len(content_bytes) > MAX_RESUME_BYTES:
                return web.json_response(
                    {"error": f"Resume file exceeds maximum allowed size of {MAX_RESUME_BYTES // (1024 * 1024)}MB."},
                    status=400,
                )

        try:
            result = await asyncio.to_thread(
                save_and_parse_resume_bytes,
                discover=request.query.get("discover", "1") != "0",
                user_id=user_id,
                raw_filename=field.filename or "resume.pdf",
                content_bytes=bytes(content_bytes),
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        execution_manager.broadcast("log", {
            "level": "warning" if result.get("warning") else "success",
            "message": f"Candidate resume uploaded: '{result['filename']}' ({result['size_bytes']} bytes, {result['chunks_count']} chunks extracted)",
            "user_id": user_id,
        })

        return web.json_response({
            "success": True,
            **result,
            "message": result.get("warning", "Resume parsed. Matching queued."),
        })
    except OSError:
        logger.exception("Resume storage failed")
        return web.json_response({"error": "Upload failed. Please try again."}, status=500)


async def get_candidate_profile_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    profile = get_candidate_profile(user_id) or {}
    return web.json_response(profile)


async def get_candidate_suggested_keywords_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)

    keywords, origin = resolve_search_keywords(user_provided=None, user_id=user_id, max_keywords=10)
    profile = get_candidate_profile(user_id) or {}
    prefs = get_job_preferences(user_id) or {}

    primary_skills = profile.get("primary_skills") or profile.get("technical_skills") or []
    target_roles = prefs.get("target_roles") or ["Software Engineer"]

    return web.json_response({
        "suggested_keywords": keywords,
        "origin": origin,
        "primary_skills": primary_skills[:12],
        "target_roles": target_roles,
        "headline": profile.get("headline", ""),
        "full_name": profile.get("full_name", ""),
    })


async def update_candidate_profile_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        save_candidate_profile(user_id, data)
        with get_db_connection() as conn:
            enqueue(conn, user_id)
        return web.json_response({"success": True, "message": "Candidate profile updated."})
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)


async def get_preferences_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    return web.json_response(get_job_preferences(user_id))


async def update_preferences_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        previous = get_job_preferences(user_id)
        prefs = {**previous, **data}
        if not 0 <= float(prefs["min_fit_threshold"]) <= 100:
            raise ValueError("Fit must be between 0 and 100")
        save_job_preferences(user_id, prefs)
        if any(previous.get(k) != v for k, v in data.items() if k != "min_fit_threshold"):
            with get_db_connection() as conn:
                enqueue(conn, user_id)
        return web.json_response({"success": True, "message": "Job preferences saved."})
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)


async def get_resume_versions_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    return web.json_response({"versions": get_resume_versions(user_id)})


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/v1/profile", get_profile_handler)
    app.router.add_post("/api/v1/profile/resume", upload_resume_handler)
    app.router.add_get("/api/v1/profile/candidate", get_candidate_profile_handler)
    app.router.add_put("/api/v1/profile/candidate", update_candidate_profile_handler)
    app.router.add_get("/api/v1/profile/preferences", get_preferences_handler)
    app.router.add_put("/api/v1/profile/preferences", update_preferences_handler)
    app.router.add_get("/api/v1/profile/suggested-keywords", get_candidate_suggested_keywords_handler)
    app.router.add_get("/api/v1/profile/resumes", get_resume_versions_handler)

    # Legacy endpoints preserved
    app.router.add_get("/api/profile", get_profile_handler)
    app.router.add_post("/api/upload", upload_resume_handler)
    app.router.add_post("/api/upload-resume", upload_resume_handler)
    app.router.add_get("/api/candidate/profile", get_candidate_profile_handler)
    app.router.add_get("/api/candidate/suggested-keywords", get_candidate_suggested_keywords_handler)
    app.router.add_put("/api/candidate/profile", update_candidate_profile_handler)
    app.router.add_get("/api/candidate/preferences", get_preferences_handler)
    app.router.add_put("/api/candidate/preferences", update_preferences_handler)
    app.router.add_get("/api/candidate/resumes", get_resume_versions_handler)
