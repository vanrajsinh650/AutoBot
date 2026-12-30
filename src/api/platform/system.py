"""System status, config, SSE telemetry, browser engine config, webhooks, and architecture index."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
from datetime import datetime
from typing import Any

import yaml
from aiohttp import web

from src.api.shared import (
    SYSTEM_BROWSER_HEALTH,
    execution_manager,
    get_active_config,
    get_current_browser_health,
    get_current_user_id,
    resolve_path,
)
from src.application.screening import QUESTIONS
from src.discovery.board_registry import BoardRegistry
from src.discovery.crawlers.career_crawler import PersistentCrawlQueue
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.discovery.verification.freshness_intl import utc_now_iso
from src.storage.db import (
    get_db_connection,
    get_job_preferences,
    get_stats,
    is_admin_user,
)
from src.utils.config import AppConfig, get_config, get_env
from src.utils.logger import logger


async def get_architecture_handler(request: web.Request) -> web.Response:
    """Self-describing architectural map of the 3 separated job-source APIs + platform APIs + ATS capability matrix."""
    from src.application.providers import capability_matrix
    from src.application.reviewed import enabled

    return web.json_response({
        "service": "AutoBot",
        "mode": "reviewed_apply" if enabled() else "review_only",
        "captcha_hold": "Manual verification required on challenged forms.",
        "provider_capabilities": capability_matrix(),
        "job_source_apis": {
            "linkedin": {
                "base_path": "/api/v1/linkedin",
                "endpoints": [
                    "POST /api/v1/linkedin/scrape-with-resume",
                    "GET /api/v1/linkedin/jobs",
                    "GET /api/v1/linkedin/status",
                    "POST /api/v1/linkedin/stop",
                    "POST /api/v1/linkedin/confirm-submission",
                ],
            },
            "free_ats": {
                "base_path": "/api/v1/free-ats",
                "endpoints": [
                    "GET /api/v1/free-ats/providers",
                    "GET /api/v1/free-ats/jobs",
                    "POST /api/v1/free-ats/sync",
                    "GET /api/v1/free-ats/boards",
                    "POST /api/v1/free-ats/boards",
                    "GET /api/v1/free-ats/health",
                    "GET /api/v1/free-ats/scheduler",
                    "POST /api/v1/free-ats/resolve-form",
                ],
            },
            "paid_apis": {
                "base_path": "/api/v1/paid-apis",
                "endpoints": [
                    "GET /api/v1/paid-apis/providers",
                    "POST /api/v1/paid-apis/credentials",
                    "POST /api/v1/paid-apis/credentials/{provider_id}/test",
                    "POST /api/v1/paid-apis/sync",
                    "GET /api/v1/paid-apis/jobs",
                    "GET /api/v1/paid-apis/usage",
                ],
            },
        },
        "platform_apis": {
            "auth": "/api/v1/auth/*",
            "profile": "/api/v1/profile/*",
            "matching": "/api/v1/matching/*",
            "applications": "/api/v1/applications/*",
            "notifications": "/api/v1/notifications/*",
            "system": "/api/v1/system/*",
        },
    })


async def get_status(request: web.Request) -> web.Response:
    cfg = get_active_config()
    env = get_env()
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"status":"idle","authenticated":False})
    with get_db_connection() as conn:
        active = conn.execute("SELECT file_path FROM resume_versions WHERE user_id=? AND is_active=1 ORDER BY id DESC LIMIT 1",(user_id,)).fetchone()
    resume_path = active[0] if active else (cfg.profile.resume_path if user_id==1 else "")
    resume_exists = bool(resume_path and resolve_path(resume_path).is_file())
    status = execution_manager.status_for(user_id)
    db_stats = get_stats(user_id=user_id)
    db_stats["total"] = sum(db_stats.values())

    return web.json_response({
        "status": status["state"],
        "current_node": status["node"],
        "resume_found": resume_exists,
        "llm_provider": env.llm_provider,
        "qdrant_collection": env.qdrant_collection,
        "stats": db_stats,
        "user_id": user_id,
        "browser_health": get_current_browser_health(user_id),
    })


async def get_browser_health_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request, allow_fallback=True)
    return web.json_response(get_current_browser_health(user_id))


async def configure_browser_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request, allow_fallback=False)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    if not is_admin_user(user_id):
        return web.json_response(
            {"error": "Forbidden: Experimental browser engine configuration is restricted to system administrators."},
            status=403,
        )
    if execution_manager.is_running:
        return web.json_response(
            {"error": "Safety & Policy Rule: Switching browser engines during an active application run is strictly prohibited."},
            status=400,
        )
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body"}, status=400)

    engine = str(data.get("engine", "chromium")).lower().strip()
    experimental_enabled = bool(data.get("experimental_enabled", SYSTEM_BROWSER_HEALTH["experimental_enabled"]))
    if engine not in ("chromium", "obscura"):
        return web.json_response({"error": f"Unsupported browser engine '{engine}'."}, status=400)
    if engine == "obscura":
        if not experimental_enabled:
            return web.json_response({"error": "Cannot switch to Obscura engine while experimental backend toggle is disabled."}, status=400)
        if not (resolve_path("bin/obscura").exists()):
            return web.json_response({"error": "Obscura binary not found in bin/obscura."}, status=400)

    SYSTEM_BROWSER_HEALTH["experimental_enabled"] = experimental_enabled
    SYSTEM_BROWSER_HEALTH["active_engine"] = engine
    SYSTEM_BROWSER_HEALTH["fallback_active"] = False
    SYSTEM_BROWSER_HEALTH["fallback_status"] = "standby"
    return web.json_response({"success": True, "browser_health": get_current_browser_health(user_id)})


async def get_stats_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    stats = get_stats(user_id=user_id)
    stats["total"] = sum(stats.values())
    return web.json_response(stats)


async def get_config_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    cfg_path = resolve_path("config.yaml")
    if not cfg_path.exists():
        return web.json_response({"error": "config.yaml not found"}, status=404)
    data = yaml.safe_load(await asyncio.to_thread(cfg_path.read_text, encoding="utf-8")) or {}
    prefs = get_job_preferences(user_id)
    data.setdefault("apply", {})["min_match_score"] = prefs["min_fit_threshold"] / 100
    if not is_admin_user(user_id):
        # The candidate dashboard writes /candidate/preferences, never system YAML.
        locations = prefs["target_locations"] or []
        countries = prefs["eligible_countries"] or []
        default_location = countries[0] if len(countries) == 1 else data.get("search", {}).get("location", "")
        data = {
            "personal": True,
            "screening_questions": QUESTIONS,
            "search": {
                "keywords": prefs["target_roles"],
                "location": locations[0] if locations else default_location,
                "job_type": prefs["employment_types"],
            },
            "apply": {
                "min_match_score": prefs["min_fit_threshold"] / 100,
                "answers": prefs.get("screening_answers") or {},
            },
        }
    return web.json_response(data)


async def save_config_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    if not is_admin_user(user_id):
        return web.json_response({"error": "Forbidden: Administrator privileges required to modify system configuration."}, status=403)
    try:
        new_cfg = await request.json()
        if not isinstance(new_cfg, dict):
            return web.json_response({"error": "Invalid JSON object"}, status=400)
        cfg_path = resolve_path("config.yaml")
        existing_cfg: dict[str, Any] = {}
        if cfg_path.exists():
            existing_cfg = yaml.safe_load(await asyncio.to_thread(cfg_path.read_text, encoding="utf-8")) or {}

        def _deep_merge(base: dict[str, Any], upd: dict[str, Any]) -> dict[str, Any]:
            merged = dict(base)
            for k, v in upd.items():
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    merged[k] = _deep_merge(merged[k], v)
                else:
                    merged[k] = v
            return merged

        merged_cfg = _deep_merge(existing_cfg, new_cfg)
        answers = merged_cfg.get("apply", {}).get("answers")
        if isinstance(answers, dict):
            for s_key in ("years_of_experience", "expected_salary", "notice_period", "willing_to_relocate", "work_authorization", "sponsorship_required", "cover_letter"):
                if s_key in answers and answers[s_key] is not None:
                    answers[s_key] = str(answers[s_key])

        AppConfig(**merged_cfg)
        output = yaml.safe_dump(merged_cfg, default_flow_style=False, sort_keys=False)
        await asyncio.to_thread(cfg_path.write_text, output, encoding="utf-8")
        get_config.cache_clear()
        return web.json_response({"success": True})
    except (ValueError, TypeError, yaml.YAMLError) as e:
        logger.warning("Invalid configuration")
        return web.json_response({"error": str(e)}, status=400)


async def start_run(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required to run agent"}, status=401)
    if execution_manager.is_running:
        return web.json_response({"error": "An agent run is already in progress"}, status=409)
    return web.json_response({"error": "Auto-apply is disabled (REVIEW_ONLY).", "code": "REVIEW_ONLY"}, status=409)


async def stop_run(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required to stop agent"}, status=401)
    active_user = execution_manager.user_id
    if active_user is not None and active_user != user_id and not is_admin_user(user_id):
        return web.json_response({"error": "Forbidden: Cannot stop agent execution initiated by another user."}, status=403)
    if execution_manager.active_task and not execution_manager.active_task.done():
        execution_manager.active_task.cancel()
        execution_manager.is_running = False
        execution_manager.current_node = "idle"
        execution_manager.broadcast("log", {"level": "warning", "message": "Agent execution cancelled by user.", "user_id": user_id})
        execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})
        return web.json_response({"success": True, "message": "Agent execution stopped."})
    return web.json_response({"error": "No active execution to stop"}, status=400)


async def sse_logs_stream(request: web.Request) -> web.StreamResponse:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required to stream telemetry events"}, status=401)
    origin = request.headers.get("Origin", "")
    headers = {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "Connection": "keep-alive"}
    if origin == f"{request.scheme}://{request.host}":
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"

    if sum(uid == user_id for uid in execution_manager.subscribers.values()) >= 4:
        return web.json_response({"error": "Too many open streams."}, status=429, headers={"Retry-After":"15"})
    response = web.StreamResponse(status=200, reason="OK", headers=headers)
    execution_manager.subscribers[response] = user_id
    try:
        await response.prepare(request)
        for item in execution_manager.recent_logs[-20:]:
            item_user = item.get("data", {}).get("user_id") if isinstance(item.get("data"), dict) else None
            if item_user is None or item_user == user_id:
                await response.write(f"event: {item['type']}\ndata: {json.dumps(item['data'])}\n\n".encode())
        await response.write(
            f"event: status\ndata: {json.dumps(execution_manager.status_for(user_id))}\n\n".encode()
        )
        while True:
            await asyncio.sleep(15)
            from src.storage.auth import validate_session
            token = request.headers.get("Authorization", "").removeprefix("Bearer ") or request.cookies.get("auth_token")
            if token and not await asyncio.to_thread(validate_session, token):
                break
            await response.write(b": ping\n\n")
    except ConnectionError:
        logger.debug("Telemetry subscriber disconnected")
    finally:
        execution_manager.subscribers.pop(response, None)
    return response


def _verify_webhook_secret(request: web.Request, raw_body: bytes) -> bool:
    secret = os.environ.get("AUTOBOT_WEBHOOK_SECRET", "").strip()
    if not secret:
        return False
    header_secret = (request.headers.get("X-Webhook-Secret") or request.headers.get("X-Changedetection-Secret") or "").strip()
    if header_secret and hmac.compare_digest(header_secret, secret):
        return True
    sig = (request.headers.get("Greenhouse-Signature") or request.headers.get("X-Hub-Signature-256") or "").strip()
    if sig.startswith("sha256="):
        sig = sig.split("=", 1)[1]
    elif " " in sig and sig.startswith("sha256"):
        sig = sig.split()[-1]
    if not sig:
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.lower(), digest.lower())


async def changedetection_webhook_handler(request: web.Request) -> web.Response:
    raw_body = await request.read()
    if not _verify_webhook_secret(request, raw_body):
        return web.json_response({"error": "Invalid webhook signature"}, status=401)
    try:
        data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON webhook payload"}, status=400)

    watch_url = str(data.get("watch_url") or data.get("url") or "").strip()
    text_blob = " ".join(str(data.get(k) or "") for k in ("watch_url", "url", "current_snapshot", "diff", "diff_added", "added_lines", "message"))
    urls = list(dict.fromkeys([u.rstrip(".,;:)\"'") for u in re.findall(r"https?://[^\s<>\"'\)\]]+", text_blob)]))
    if watch_url and watch_url not in urls:
        urls.insert(0, watch_url)

    queue = PersistentCrawlQueue()
    promote_pairs = []
    queued = 0
    with get_db_connection() as conn:
        for u in urls[:50]:
            det = detect_board_from_url(u)
            queue.enqueue_task(conn, task_type="url_verify" if det.provider == "custom_website" else "board_sync", target_key=f"{det.provider}:{det.tenant_key}:{det.career_site_key}", target_url=u, priority=100)
            queued += 1
            if det.provider != "custom_website" and det.tenant_key:
                promote_pairs.append((det.provider, det.tenant_key))
        conn.commit()
    promoted = BoardRegistry().promote_boards_to_tier_s(promote_pairs, refresh_interval=600) if promote_pairs else 0
    return web.json_response({"status": "accepted", "source": "changedetection.io", "urls_detected": len(urls), "high_priority_tasks_queued": queued, "boards_promoted_tier_s": promoted, "received_at": datetime.now().isoformat()})


async def ats_webhook_handler(request: web.Request) -> web.Response:
    raw_body = await request.read()
    if not _verify_webhook_secret(request, raw_body):
        return web.json_response({"error": "Invalid webhook signature"}, status=401)
    try:
        data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON webhook payload"}, status=400)

    provider = (request.match_info.get("provider") or "custom_website").strip().lower()
    action = str(data.get("action") or data.get("event") or "").strip().lower()
    if action == "ping":
        return web.json_response({"status": "ok", "pong": True, "provider": provider})

    payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        tt_data = payload["data"]
        tt_attrs = tt_data.get("attributes") if isinstance(tt_data.get("attributes"), dict) else {}
        job_obj = {**tt_attrs, "id": tt_data.get("id") or tt_attrs.get("id")}
    else:
        job_obj = (payload.get("application", {}).get("job") or payload.get("job") or payload.get("job_post") or payload) if isinstance(payload, dict) else {}

    links_obj = job_obj.get("links") if isinstance(job_obj.get("links"), dict) else {}
    job_url = str(job_obj.get("absolute_url") or job_obj.get("url") or job_obj.get("hostedUrl") or links_obj.get("careersite-job-url") or "").strip()
    apply_url = str(job_obj.get("apply_url") or job_obj.get("applyUrl") or links_obj.get("careersite-job-apply-url") or job_url).strip()
    title = str(job_obj.get("title") or job_obj.get("name") or "").strip()
    company = str(job_obj.get("company") or payload.get("company") or "").strip()
    ats_job_id = str(job_obj.get("id") or payload.get("job_id") or "").strip()
    det = detect_board_from_url(job_url or apply_url) if (job_url or apply_url) else None
    prov = det.provider if (det and det.provider != "custom_website") else provider
    tenant = str(payload.get("tenant") or (det.tenant_key if det else "") or company.lower()).strip()

    now_iso = utc_now_iso()
    if any(k in action for k in ("delete", "close", "unpublish", "archive", "expire", "remove")) and ats_job_id:
        with get_db_connection() as conn:
            cur = conn.execute("UPDATE canonical_jobs SET job_status = 'CLOSED', application_status = 'EXPIRED', closed_at = ?, updated_at = ? WHERE ats_provider = ? AND ats_job_id = ?", (now_iso, now_iso, prov, ats_job_id))
            conn.commit()
        return web.json_response({"status": "closed", "provider": prov, "ats_job_id": ats_job_id, "updated": cur.rowcount})

    if title and (job_url or apply_url):
        dedup = CanonicalDeduplicator()
        with get_db_connection() as conn:
            res = dedup.upsert_canonical_job(
                conn, source_id=f"webhook:{prov}", source_record_id=ats_job_id or job_url,
                company_name=company or tenant or prov.title(), title=title,
                job_url=job_url or apply_url, apply_url=apply_url or job_url,
                ats_provider=prov, ats_tenant=tenant or "webhook", ats_job_id=ats_job_id,
                location=str(job_obj.get("location") or ""),
                application_status="FORM_VERIFIED" if apply_url else "UNVERIFIED",
                posted_at=str(job_obj.get("first_published") or job_obj.get("published_at") or now_iso),
            )
            conn.commit()
        if prov and tenant:
            BoardRegistry().promote_boards_to_tier_s([(prov, tenant)], refresh_interval=600)
        return web.json_response({"status": "ingested", "provider": prov, "job_id": res["job_id"], "created": res["created"]})
    return web.json_response({"status": "ignored", "reason": "No actionable job payload fields"})


async def get_readiness_handler(request: web.Request) -> web.Response:
    """Verify real database connectivity, object storage, browser provider, and worker heartbeat without leaking private ops data."""
    import hmac
    import time

    from src.browser.backends.provider_factory import get_browser_backend
    from src.storage.db import is_admin_user, is_pg_backend
    from src.storage.object_store import get_object_store

    uid = get_current_user_id(request)
    ops_token = os.getenv("AUTOBOT_OPS_TOKEN", "").strip()
    ops_header = (request.headers.get("X-AutoBot-Ops-Token") or "").strip()
    is_ops_caller = bool(
        (ops_token and ops_header and hmac.compare_digest(ops_header, ops_token))
        or (uid and is_admin_user(uid))
    )

    checks: dict[str, Any] = {
        "database": {"ok": False, "backend": "postgres" if is_pg_backend() else "sqlite"},
        "object_store": {"ok": False},
        "browser": {"provider": os.getenv("AUTOBOT_BROWSER_PROVIDER", "chromium"), "configured": False},
        "worker": {"alive": False, "active_workers": 0, "stale_after_seconds": 90},
    }
    now_ts = int(time.time())
    try:
        with get_db_connection() as conn:
            conn.execute("SELECT 1").fetchone()
            checks["database"]["ok"] = True
            hb_rows = conn.execute(
                "SELECT worker_id, lane, provider, status, active_claims, last_seen_at FROM worker_heartbeats WHERE status='running' AND last_seen_at >= ?",
                (now_ts - 90,),
            ).fetchall()
            checks["worker"]["active_workers"] = len(hb_rows)
            checks["worker"]["alive"] = len(hb_rows) > 0
            if is_ops_caller:
                checks["worker"]["workers"] = [dict(r) for r in hb_rows]
                q_row = conn.execute(
                    """
                    SELECT
                        COUNT(*) FILTER (WHERE state='queued') AS queued,
                        COUNT(*) FILTER (WHERE state='review') AS review,
                        COUNT(*) FILTER (WHERE state='uncertain') AS uncertain,
                        COUNT(*) FILTER (WHERE state IN ('inspecting','filling','sending') AND updated < ?) AS stale_leases
                    FROM application_queue
                    """,
                    (now_ts - 600,),
                ).fetchone()
                if q_row:
                    checks["queue"] = {k: int(q_row[k] or 0) for k in ("queued", "review", "uncertain", "stale_leases")}
    except Exception as exc:  # noqa: BLE001
        checks["database"]["error"] = type(exc).__name__

    try:
        checks["object_store"] = get_object_store().health_check()
    except Exception as exc:  # noqa: BLE001
        checks["object_store"] = {"ok": False, "error": type(exc).__name__}

    try:
        backend = get_browser_backend()
        configured = True if backend.backend_name == "chromium" else bool(getattr(backend, "is_configured", lambda: False)())
        checks["browser"] = {"provider": backend.backend_name, "configured": configured}
    except Exception as exc:  # noqa: BLE001
        checks["browser"]["error"] = type(exc).__name__

    require_worker = os.getenv("AUTOBOT_REQUIRE_WORKER_HEARTBEAT") == "1"
    ready = bool(checks["database"]["ok"] and checks["object_store"].get("ok"))
    if require_worker:
        ready = ready and bool(checks["worker"]["alive"] and checks["browser"]["configured"])

    return web.json_response({"ready": ready, "checks": checks}, status=200 if ready else 503)


async def get_metrics_handler(request: web.Request) -> web.Response:
    from src.browser.backends.provider_factory import browser_usage_summary
    from src.utils.groq_client import groq_usage_summary

    uid = get_current_user_id(request)
    return web.json_response({
        "groq": groq_usage_summary(uid),
        "browser": browser_usage_summary(uid),
    })


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/v1/architecture", get_architecture_handler)
    app.router.add_get("/api/v1/system/health", get_readiness_handler)
    app.router.add_get("/api/v1/system/ready", get_readiness_handler)
    app.router.add_get("/healthz", get_readiness_handler)
    app.router.add_get("/readyz", get_readiness_handler)
    app.router.add_get("/api/v1/system/status", get_status)
    app.router.add_get("/api/v1/system/stats", get_stats_handler)
    app.router.add_get("/api/v1/system/metrics", get_metrics_handler)
    app.router.add_get("/api/v1/system/config", get_config_handler)
    app.router.add_post("/api/v1/system/config", save_config_handler)
    app.router.add_get("/api/v1/system/browser/health", get_browser_health_handler)
    app.router.add_post("/api/v1/system/browser/configure", configure_browser_handler)
    app.router.add_get("/api/v1/system/events", sse_logs_stream)

    # Legacy endpoints preserved
    app.router.add_get("/api/status", get_status)
    app.router.add_get("/api/metrics", get_metrics_handler)
    app.router.add_get("/api/browser/health", get_browser_health_handler)
    app.router.add_post("/api/browser/configure", configure_browser_handler)
    app.router.add_get("/api/stats", get_stats_handler)
    app.router.add_get("/api/config", get_config_handler)
    app.router.add_post("/api/config", save_config_handler)
    app.router.add_post("/api/stop", stop_run)
    app.router.add_get("/api/events", sse_logs_stream)
    app.router.add_post("/api/discovery/webhooks/changedetection", changedetection_webhook_handler)
    app.router.add_post("/api/discovery/webhooks/ats/{provider}", ats_webhook_handler)
