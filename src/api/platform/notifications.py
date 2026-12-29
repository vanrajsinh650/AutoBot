"""Job alerts & transactional email notification endpoints."""

from __future__ import annotations

from aiohttp import web

from src.api.shared import get_current_user_id
from src.discovery.alerts import (
    create_job_alert,
    evaluate_alerts,
    list_alerts_and_notifications,
)
from src.storage.db import get_db_connection


async def get_job_alerts_handler(request: web.Request) -> web.Response:
    return web.json_response(list_alerts_and_notifications(user_id=get_current_user_id(request)))


async def create_job_alert_handler(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    keywords = str(data.get("keywords") or "").strip()
    country = str(data.get("country") or "").strip()
    ats_provider = str(data.get("ats_provider") or "").strip()
    if not keywords and not country and not ats_provider:
        return web.json_response({"error": "Enter keywords or a country before creating an alert."}, status=400)
    res = create_job_alert(
        user_id=get_current_user_id(request),
        name=str(data.get("name") or ""),
        keywords=keywords,
        country=country,
        ats_provider=ats_provider,
        visa_sponsorship=str(data.get("visa_sponsorship") or ""),
        international_eligible=str(data.get("international_eligible") or ""),
        workplace_type=str(data.get("workplace_type") or ""),
        max_age_hours=int(data.get("max_age_hours") or 168),
    )
    return web.json_response(res)


async def evaluate_job_alerts_handler(request: web.Request) -> web.Response:
    with get_db_connection() as conn:
        added = evaluate_alerts(conn, user_id=get_current_user_id(request))
        conn.commit()
    res = list_alerts_and_notifications(user_id=get_current_user_id(request))
    res["new_notifications"] = added
    return web.json_response(res)


async def get_email_status_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    from src.notifications.email_service import EmailConfig

    config = EmailConfig.from_env()
    return web.json_response({"enabled": config.enabled, "configured": config.is_configured})


async def send_test_email_handler(request: web.Request) -> web.Response:
    return web.json_response({"error":"Direct email is disabled."}, status=409)


def register_routes(app: web.Application) -> None:
    app.router.add_get("/api/v1/notifications/alerts", get_job_alerts_handler)
    app.router.add_post("/api/v1/notifications/alerts", create_job_alert_handler)
    app.router.add_post("/api/v1/notifications/alerts/evaluate", evaluate_job_alerts_handler)
    app.router.add_get("/api/v1/notifications/email-status", get_email_status_handler)
    app.router.add_post("/api/v1/notifications/test-email", send_test_email_handler)

    # Legacy endpoints preserved
    app.router.add_get("/api/discovery/alerts", get_job_alerts_handler)
    app.router.add_post("/api/discovery/alerts", create_job_alert_handler)
    app.router.add_post("/api/discovery/alerts/evaluate", evaluate_job_alerts_handler)
