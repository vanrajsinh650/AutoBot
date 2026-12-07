"""
Web Dashboard Server for AutoBot v2.
"""

import os
from pathlib import Path
from typing import Any

from aiohttp import web

from src.web.routes import (
    add_source_handler,
    approve_application_pack_handler,
    auth_login_handler,
    auth_logout_handler,
    auth_me_handler,
    auth_register_handler,
    configure_browser_handler,
    confirm_linkedin_submission_handler,
    delete_account_handler,
    delete_learned_qa_handler,
    delete_portals_handler,
    discover_jobs_handler,
    download_application_pack_handler,
    evaluate_job_handler,
    get_apply_portals_handler,
    get_audit_logs_handler,
    get_browser_health_handler,
    get_candidate_profile_handler,
    get_candidate_search_history_handler,
    get_candidate_suggested_keywords_handler,
    get_config_handler,
    get_discovered_jobs_handler,
    get_jobs,
    get_learned_qa_handler,
    get_portal_pending_questions_handler,
    get_preferences_handler,
    get_profile_handler,
    get_proof_handler,
    save_learned_qa_handler,
    get_resume_versions_handler,
    get_sources_handler,
    get_sources_health_handler,
    get_sync_runs_handler,
    get_keyword_expansion_handler,
    get_matching_benchmark_handler,
    get_personalized_jobs_handler,
    get_stats_handler,
    get_status,
    get_tracker_handler,
    import_job_handler,
    logout_handler,
    open_job_form_handler,
    prepare_application_handler,
    resolve_apply_url_handler,
    save_config_handler,
    search_live_handler,
    sse_logs_stream,
    stop_run,
    update_application_status_handler,
    update_candidate_profile_handler,
    update_preferences_handler,
    upload_resume_handler,
)
from src.utils.logger import console, logger


STATIC_DIR = Path(__file__).parent / "static"

PUBLIC_EXACT_PATHS = {
    "/",
    "/api/status",
    "/api/browser/health",
    "/api/auth/register",
    "/api/auth/login",
}


# Typed aiohttp keys to prevent NotAppKeyWarning
SCHEDULER_KEY: Any = web.AppKey("discovery_scheduler", object) if hasattr(web, "AppKey") else "discovery_scheduler"
STORAGE_CONN_FACTORY_KEY: Any = web.AppKey("storage_conn_factory", object) if hasattr(web, "AppKey") else "storage_conn_factory"
USER_ID_KEY: Any = web.RequestKey("user_id", object) if hasattr(web, "RequestKey") else "user_id"
USER_EMAIL_KEY: Any = web.RequestKey("user_email", object) if hasattr(web, "RequestKey") else "user_email"
SESSION_KEY: Any = web.RequestKey("session", object) if hasattr(web, "RequestKey") else "session"


@web.middleware
async def cache_control_middleware(request: web.Request, handler):
    """Ensure static assets and dashboard HTML are never stuck in stale browser cache."""
    response = await handler(request)
    path = request.path
    if path == "/" or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


@web.middleware
async def auth_middleware(request: web.Request, handler):
    """
    Fail-Closed Authentication Middleware for AutoBot v2.1.
    - Validates Bearer token / auth cookies whenever provided or under strict auth.
    - In standalone local mode (without strict auth and without token), operates as local admin user (user_id=1).
    """
    path = request.path

    # Public exact paths and static assets are accessible anonymously
    if path in PUBLIC_EXACT_PATHS or path.startswith("/static/"):
        return await handler(request)

    strict_auth = os.environ.get("AUTOBOT_STRICT_AUTH") == "1"

    # Extract authorization token
    auth_header = request.headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        token = request.cookies.get("auth_token") or request.query.get("token")

    if token:
        from src.storage.auth import validate_session
        session = validate_session(token)
        if not session:
            return web.json_response(
                {"error": "Authentication required. Invalid, expired, or revoked session token."},
                status=401,
            )
        request[USER_ID_KEY] = session["user_id"]
        request[USER_EMAIL_KEY] = session.get("email")
        request[SESSION_KEY] = session
        return await handler(request)

    if strict_auth:
        return web.json_response(
            {"error": "Authentication required. Missing Bearer token or auth cookie."},
            status=401,
        )

    # Standalone open-source default (local admin)
    request[USER_ID_KEY] = 1
    request[USER_EMAIL_KEY] = "local@autobot"
    request[SESSION_KEY] = {"user_id": 1, "role": "admin", "email": "local@autobot"}
    return await handler(request)


async def index_handler(request: web.Request) -> web.FileResponse:
    """Serve the single-page application dashboard with strict cache busting."""
    index_file = STATIC_DIR / "index.html"
    res = web.FileResponse(index_file)
    res.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    res.headers["Pragma"] = "no-cache"
    res.headers["Expires"] = "0"
    return res


async def _start_scheduler(app: web.Application) -> None:
    """Initialize and start the background recurring job discovery scheduler."""
    import os
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("AUTOBOT_DISABLE_SCHEDULER") == "1"
        or os.environ.get("AUTOBOT_FRONTEND_ONLY") == "1"
    ):
        return
    from src.discovery.scheduler import DiscoveryScheduler
    scheduler = DiscoveryScheduler()
    scheduler.start()
    app[SCHEDULER_KEY] = scheduler


async def _stop_scheduler(app: web.Application) -> None:
    """Gracefully shutdown the background discovery scheduler."""
    scheduler = app.get(SCHEDULER_KEY)
    if scheduler:
        await scheduler.stop()


async def review_only_handler(_request: web.Request) -> web.Response:
    """Legacy application endpoints cannot run browser automation."""
    return web.json_response(
        {
            "error": "Auto-apply is disabled. Prepare a draft, then open the employer form and submit it yourself.",
            "code": "REVIEW_ONLY",
        },
        status=409,
    )


# ── Staging vertical slice (opt-in Postgres backend) ───────────────
# These routes exist only when AUTOBOT_STORAGE_BACKEND=postgres. They are
# review-only: they enqueue/read durable draft queue items and never contact
# employers, browsers, or LLM providers.

async def _init_staging_storage(app: web.Application) -> None:
    """Validate staging connectivity and apply versioned migrations at startup."""
    from src.storage.staging import staging_enabled

    if not staging_enabled():
        return

    from src.storage.staging import get_pg_connection, init_staging_schema

    conn = get_pg_connection()
    try:
        init_staging_schema(conn)
    finally:
        conn.close()
    app[STORAGE_CONN_FACTORY_KEY] = get_pg_connection
    logger.info("Staging storage backend active (Postgres); staging draft routes enabled.")


def _staging_conn_factory(request: web.Request):
    factory = request.app.get(STORAGE_CONN_FACTORY_KEY)
    if factory is None:
        raise web.HTTPServiceUnavailable(
            reason="Staging storage backend is not active (set AUTOBOT_STORAGE_BACKEND=postgres)."
        )
    return factory()


async def staging_enqueue_draft_handler(request: web.Request) -> web.Response:
    """
    Enqueue a durable draft request for the authenticated candidate.

    The user context is derived server-side by the auth middleware (session
    token), never from the request body. Idempotent on
    (user, job, profile version, draft type).
    """
    from src.storage.draft_queue import enqueue_draft

    user_id = request[USER_ID_KEY]
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body."}, status=400)

    job_stable_id = str(body.get("job_stable_id") or "").strip()
    if not job_stable_id:
        return web.json_response({"error": "job_stable_id is required."}, status=400)

    draft_type = str(body.get("draft_type") or "cover_letter").strip() or "cover_letter"
    profile_version = str(body.get("profile_version") or "1").strip() or "1"
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}

    conn = _staging_conn_factory(request)
    try:
        result = enqueue_draft(
            conn,
            user_id=user_id,
            job_stable_id=job_stable_id,
            draft_type=draft_type,
            profile_version=profile_version,
            request_payload=payload,
        )
    finally:
        conn.close()

    status = 201 if result["status"] == "queued" else 200
    return web.json_response(result, status=status)


async def staging_list_drafts_handler(request: web.Request) -> web.Response:
    """List the authenticated candidate's own queue items (never others')."""
    from src.storage.draft_queue import list_user_queue

    user_id = request[USER_ID_KEY]
    conn = _staging_conn_factory(request)
    try:
        items = list_user_queue(conn, user_id)
    finally:
        conn.close()
    return web.json_response({"items": items})


async def staging_get_draft_handler(request: web.Request) -> web.Response:
    """Read one of the authenticated candidate's drafts back (user-scoped)."""
    from src.storage.draft_queue import get_draft_result

    user_id = request[USER_ID_KEY]
    try:
        queue_id = int(request.match_info["queue_id"])
    except (KeyError, ValueError):
        return web.json_response({"error": "queue_id must be an integer."}, status=400)

    conn = _staging_conn_factory(request)
    try:
        result = get_draft_result(conn, user_id=user_id, queue_id=queue_id)
    finally:
        conn.close()

    if result is None:
        # Not found OR belongs to another candidate — same response (no oracle).
        return web.json_response({"error": "Draft not found."}, status=404)
    return web.json_response(result)


def create_app() -> web.Application:
    """Build and configure the aiohttp Application instance with centralized auth middleware."""
    app = web.Application(middlewares=[cache_control_middleware, auth_middleware])
    app.on_startup.append(_start_scheduler)
    app.on_startup.append(_init_staging_storage)
    app.on_cleanup.append(_stop_scheduler)

    # ── Legacy & Telemetry API Routes ─────────────────────────────
    app.router.add_get("/api/status", get_status)
    app.router.add_get("/api/browser/health", get_browser_health_handler)
    app.router.add_post("/api/browser/configure", configure_browser_handler)
    app.router.add_get("/api/stats", get_stats_handler)
    app.router.add_get("/api/jobs", get_jobs)
    app.router.add_get("/api/jobs/{id}/open-form", open_job_form_handler)
    app.router.add_get("/api/jobs/{id}/resolve-apply-url", resolve_apply_url_handler)
    app.router.add_post("/api/jobs/{id}/resolve-apply-url", resolve_apply_url_handler)
    app.router.add_get("/api/apply-portals", get_apply_portals_handler)
    app.router.add_post("/api/apply-portals/delete", delete_portals_handler)
    app.router.add_delete("/api/apply-portals/delete", delete_portals_handler)
    app.router.add_post("/api/portals/apply", review_only_handler)
    app.router.add_post("/api/portals/apply-direct", review_only_handler)
    app.router.add_post("/api/application/direct-apply", review_only_handler)
    app.router.add_get("/api/proofs/{filename}", get_proof_handler)
    app.router.add_get("/api/learned-qa", get_learned_qa_handler)
    app.router.add_post("/api/learned-qa", save_learned_qa_handler)
    app.router.add_delete("/api/learned-qa/{id}", delete_learned_qa_handler)
    app.router.add_get("/api/portals/{id}/pending-questions", get_portal_pending_questions_handler)
    app.router.add_get("/api/config", get_config_handler)
    app.router.add_post("/api/config", save_config_handler)
    app.router.add_get("/api/profile", get_profile_handler)
    app.router.add_post("/api/upload", upload_resume_handler)
    app.router.add_post("/api/upload-resume", upload_resume_handler)
    app.router.add_post("/api/run", review_only_handler)
    app.router.add_post("/api/search/live", search_live_handler)
    app.router.add_post("/api/stop", stop_run)
    app.router.add_post("/api/logout", logout_handler)
    app.router.add_get("/api/events", sse_logs_stream)

    # ── Multi-User Authentication Routes ──────────────────────────
    app.router.add_post("/api/auth/register", auth_register_handler)
    app.router.add_post("/api/auth/login", auth_login_handler)
    app.router.add_post("/api/auth/logout", auth_logout_handler)
    app.router.add_get("/api/auth/me", auth_me_handler)

    # ── Candidate Profile & Preferences Routes ────────────────────
    app.router.add_get("/api/candidate/profile", get_candidate_profile_handler)
    app.router.add_get("/api/candidate/suggested-keywords", get_candidate_suggested_keywords_handler)
    app.router.add_put("/api/candidate/profile", update_candidate_profile_handler)
    app.router.add_get("/api/candidate/preferences", get_preferences_handler)
    app.router.add_put("/api/candidate/preferences", update_preferences_handler)
    app.router.add_get("/api/candidate/resumes", get_resume_versions_handler)
    app.router.add_get("/api/candidate/search-history", get_candidate_search_history_handler)

    # ── Job Discovery Routes ──────────────────────────────────────
    app.router.add_get("/api/discovery/sources", get_sources_handler)
    app.router.add_get("/api/discovery/sources/health", get_sources_health_handler)
    app.router.add_get("/api/discovery/sync-runs", get_sync_runs_handler)
    app.router.add_post("/api/discovery/sources", add_source_handler)
    app.router.add_post("/api/discovery/run", discover_jobs_handler)
    app.router.add_post("/api/discovery/import", import_job_handler)
    app.router.add_get("/api/discovery/jobs", get_discovered_jobs_handler)
    app.router.add_get("/api/discovery/personalized", get_personalized_jobs_handler)

    # ── Matching & Evaluation Routes ──────────────────────────────
    app.router.add_post("/api/matching/evaluate", evaluate_job_handler)
    app.router.add_get("/api/matching/expand-keywords", get_keyword_expansion_handler)
    app.router.add_get("/api/matching/benchmark", get_matching_benchmark_handler)

    # ── Application Preparation & Workflow Routes ─────────────────
    app.router.add_post("/api/application/prepare", prepare_application_handler)
    app.router.add_post("/api/application/approve", approve_application_pack_handler)
    app.router.add_post("/api/application/submit-external", review_only_handler)
    app.router.add_post("/api/application/confirm-linkedin", confirm_linkedin_submission_handler)
    app.router.add_get("/api/application/download/{pack_id}", download_application_pack_handler)

    # ── Tracker & Privacy Routes ──────────────────────────────────
    app.router.add_get("/api/tracker/events", get_tracker_handler)
    app.router.add_post("/api/tracker/status", update_application_status_handler)
    app.router.add_get("/api/privacy/audit-logs", get_audit_logs_handler)
    app.router.add_post("/api/privacy/delete-account", delete_account_handler)

    # ── Staging Vertical Slice (opt-in; registered only when enabled) ──
    from src.storage.staging import staging_enabled

    if staging_enabled():
        app.router.add_post("/api/staging/drafts", staging_enqueue_draft_handler)
        app.router.add_get("/api/staging/drafts", staging_list_drafts_handler)
        app.router.add_get("/api/staging/drafts/{queue_id}", staging_get_draft_handler)

    # ── Static & Frontend Assets ──────────────────────────────────
    app.router.add_get("/", index_handler)
    app.router.add_static("/static/", path=STATIC_DIR, name="static")

    return app


def start_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the web server synchronously."""
    console.print(
        f"\n[bold cyan]🚀 AutoBot v2 Mission Control Dashboard starting at:[/bold cyan] "
        f"[bold underline green]http://{host}:{port}[/bold underline green]\n"
    )
    app = create_app()
    web.run_app(app, host=host, port=port)


if __name__ == "__main__":
    start_server()
