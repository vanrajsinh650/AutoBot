"""
Web Dashboard Server for AutoBot v2.
"""

import asyncio
import hmac
import os
from pathlib import Path
from typing import Any

from aiohttp import web

from src.api import register_all_routes
from src.utils.logger import console, logger
from src.web.protection import (
    AUTH_PATHS,
    BUDGETS,
    Budgets,
    account_limit,
    guard,
    limited,
    local_request,
    secure_headers,
)

STATIC_DIR = Path(__file__).parent / "static"

PUBLIC_EXACT_PATHS = AUTH_PATHS | {
    "/",
    "/api/v1/architecture",
    "/api/v1/system/health",
    "/api/v1/system/ready",
    "/healthz",
    "/readyz",
}
STATUS_PATHS = {"/api/status", "/api/v1/system/status", "/api/browser/health", "/api/v1/system/browser/health"}


# Typed aiohttp keys to prevent NotAppKeyWarning
SCHEDULER_KEY: Any = web.AppKey("discovery_scheduler", object) if hasattr(web, "AppKey") else "discovery_scheduler"
STORAGE_CONN_FACTORY_KEY: Any = web.AppKey("storage_conn_factory", object) if hasattr(web, "AppKey") else "storage_conn_factory"
USER_ID_KEY: Any = web.RequestKey("user_id", object) if hasattr(web, "RequestKey") else "user_id"
USER_EMAIL_KEY: Any = web.RequestKey("user_email", object) if hasattr(web, "RequestKey") else "user_email"
SESSION_KEY: Any = web.RequestKey("session", object) if hasattr(web, "RequestKey") else "session"


@web.middleware
async def error_boundary(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - do not log untrusted request data
        logger.error("Request failed on %s (%s)", request.method, type(exc).__name__)
        return web.json_response({"error": "The request could not be completed."}, status=500)


def _is_production_runtime() -> bool:
    """Detect managed/public runtime environments where local zero-login must never activate."""
    return bool(
        os.getenv("RENDER")
        or os.getenv("RENDER_SERVICE_ID")
        or os.getenv("OCI_RESOURCE_PRINCIPAL_VERSION")
        or os.getenv("FLY_APP_NAME")
        or os.getenv("AUTOBOT_ENV", "").strip().lower() == "production"
        or os.getenv("AUTOBOT_STORAGE_BACKEND", "").strip().lower() == "postgres"
    )


def _resolve_local_session() -> dict[str, Any]:
    raw_uid = os.getenv("AUTOBOT_LOCAL_USER_ID", "").strip()
    try:
        uid = int(raw_uid) if raw_uid else 1
    except ValueError:
        uid = 1
    if uid <= 0:
        uid = 1
    email = "local@autobot"
    try:
        from src.storage.db import get_db_connection

        with get_db_connection() as conn:
            row = conn.execute("SELECT email FROM users WHERE id = ?", (uid,)).fetchone()
            if row and row["email"]:
                email = row["email"]
    except Exception:  # noqa: BLE001
        pass
    return {"user_id": uid, "role": "admin", "email": email}


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if request.path in PUBLIC_EXACT_PATHS or request.path.startswith("/static/"):
        return await handler(request)

    expected_service_token = os.getenv("AUTOBOT_SERVICE_TOKEN", "").strip()
    if expected_service_token and not local_request(request):
        svc_hdr = (request.headers.get("X-AutoBot-Service-Token") or "").strip()
        if not svc_hdr or not hmac.compare_digest(svc_hdr, expected_service_token):
            return web.json_response({"error": "Invalid service credentials."}, status=403)

    auth = request.headers.get("Authorization")
    token = auth.removeprefix("Bearer ").strip() if auth and auth.startswith("Bearer ") else None
    if auth is None:
        token = request.cookies.get("auth_token")

    if token:
        from src.storage.auth import validate_session
        session = await asyncio.to_thread(validate_session, token)
        if not session:
            return web.json_response({"error": "Authentication required. Invalid or expired session."}, status=401)
    elif auth is not None or "auth_token" in request.cookies:
        return web.json_response({"error": "Invalid credentials."}, status=401)
    elif (
        os.getenv("AUTOBOT_STRICT_AUTH") == "0"
        and local_request(request)
        and not _is_production_runtime()
    ):
        session = await asyncio.to_thread(_resolve_local_session)
    elif request.path in STATUS_PATHS:
        return web.json_response({"status": "idle", "authenticated": False})
    else:
        return web.json_response({"error": "Authentication required."}, status=401)

    uid = session["user_id"]
    retry = account_limit(request, uid)
    if retry:
        return limited(retry)
    request[USER_ID_KEY] = uid
    request[USER_EMAIL_KEY] = session.get("email")
    request[SESSION_KEY] = session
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
    scheduler = DiscoveryScheduler(poll_interval_sec=30.0)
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
    except (ValueError, TypeError):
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
    from src.discovery.sources.external_apis.credentials import load_secure_env
    from src.storage.db import init_db
    load_secure_env()
    init_db()
    app = web.Application(middlewares=[error_boundary, guard, auth_middleware])
    app[BUDGETS] = Budgets()
    app.on_response_prepare.append(secure_headers)
    app.on_startup.append(_start_scheduler)
    app.on_startup.append(_init_staging_storage)
    from src.matching.pipeline import background_search
    app.cleanup_ctx.append(background_search)
    app.on_cleanup.append(_stop_scheduler)

    # ── Separated v1 APIs (LinkedIn, Free ATS, Paid APIs) + Platform APIs ──
    register_all_routes(app)

    # ── Review-Only Gates (OpenCore Captcha Hold) ──────────────────
    app.router.add_post("/api/portals/apply", review_only_handler)
    app.router.add_post("/api/portals/apply-direct", review_only_handler)
    app.router.add_post("/api/application/direct-apply", review_only_handler)
    app.router.add_post("/api/run", review_only_handler)
    app.router.add_post("/api/application/submit-external", review_only_handler)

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


def start_server(host: str | None = None, port: int | None = None) -> None:
    """Run the web server synchronously, binding to configured host/port in production."""
    resolved_host = (host or os.getenv("AUTOBOT_HOST") or ("0.0.0.0" if _is_production_runtime() else "127.0.0.1")).strip()
    if port is None:
        raw_port = (os.getenv("PORT") or os.getenv("AUTOBOT_PORT") or "8000").strip()
        try:
            resolved_port = int(raw_port)
        except ValueError:
            resolved_port = 8000
    else:
        resolved_port = int(port)
    console.print(
        f"\n[bold cyan]🚀 AutoBot v2 Mission Control Dashboard starting at:[/bold cyan] "
        f"[bold underline green]http://{resolved_host}:{resolved_port}[/bold underline green]\n"
    )
    app = create_app()
    web.run_app(app, host=resolved_host, port=resolved_port, access_log=None)  # OAuth callbacks include one-time query parameters.


if __name__ == "__main__":
    start_server()
