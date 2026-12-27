"""
Paid & Key-Gated External APIs Route Handlers (`/api/v1/paid-apis/*` + legacy `/api/discovery/credentials*`).
"""

from __future__ import annotations

import asyncio

from aiohttp import web

from src.api.paid_apis.service import (
    get_paid_usage_summary,
    list_paid_api_jobs,
    list_paid_providers,
    sync_paid_apis,
)
from src.api.shared import get_current_user_id
from src.discovery.sources.external_apis.credentials import (
    list_api_credentials_status,
    save_api_credential,
    test_api_connection,
)
from src.storage.db import is_admin_user


async def v1_paid_providers_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    return web.json_response(await asyncio.to_thread(list_paid_providers))


async def v1_paid_usage_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    return web.json_response(await asyncio.to_thread(get_paid_usage_summary))


async def v1_paid_sync_handler(request: web.Request) -> web.Response:
    if not is_admin_user(get_current_user_id(request)):
        return web.json_response({"error": "Only an administrator can manage provider keys or run paid syncs."}, status=403)
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        body = await request.json() if request.can_read_body else {}
    except (ValueError, TypeError):
        body = {}

    providers = body.get("providers")
    if isinstance(providers, str):
        providers = [p.strip() for p in providers.split(",") if p.strip()]
    limit = int(body.get("limit", 25))
    res = await sync_paid_apis(providers=providers, limit=limit)
    return web.json_response({"success": True, **res})


async def v1_paid_jobs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    data = await asyncio.to_thread(
        list_paid_api_jobs,
        provider=request.query.get("provider", "").strip(),
        q=request.query.get("q", "").strip(),
        limit=min(int(request.query.get("limit", "50") or "50"), 200),
        offset=max(0, int(request.query.get("offset", "0") or "0")),
    )
    return web.json_response(data)


async def get_api_credentials_handler(request: web.Request) -> web.Response:
    if not is_admin_user(get_current_user_id(request)):
        return web.json_response({"error": "Only an administrator can manage provider keys or run paid syncs."}, status=403)
    providers = await asyncio.to_thread(list_api_credentials_status)
    return web.json_response({"providers": providers})


async def save_api_credential_handler(request: web.Request) -> web.Response:
    if not is_admin_user(get_current_user_id(request)):
        return web.json_response({"error": "Only an administrator can manage provider keys or run paid syncs."}, status=403)
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    provider_id = str(data.get("provider_id") or "").strip()
    api_key = str(data.get("api_key") or "").strip()
    secondary_value = str(data.get("secondary_value") or "").strip()
    if not provider_id:
        return web.json_response({"error": "Missing provider_id"}, status=400)
    try:
        res = save_api_credential(provider_id, api_key, secondary_value=secondary_value)
        return web.json_response(res)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def test_api_credential_handler(request: web.Request) -> web.Response:
    if not is_admin_user(get_current_user_id(request)):
        return web.json_response({"error": "Only an administrator can manage provider keys or run paid syncs."}, status=403)
    provider_id = request.match_info.get("provider_id", "").strip()
    if not provider_id:
        return web.json_response({"error": "Missing provider_id"}, status=400)
    res = await test_api_connection(provider_id)
    return web.json_response(res)


def register_routes(app: web.Application) -> None:
    """Register dedicated v1 Paid APIs routes and legacy credential endpoints."""
    app.router.add_get("/api/v1/paid-apis/providers", v1_paid_providers_handler)
    app.router.add_post("/api/v1/paid-apis/credentials", save_api_credential_handler)
    app.router.add_post("/api/v1/paid-apis/credentials/{provider_id}/test", test_api_credential_handler)
    app.router.add_post("/api/v1/paid-apis/sync", v1_paid_sync_handler)
    app.router.add_get("/api/v1/paid-apis/jobs", v1_paid_jobs_handler)
    app.router.add_get("/api/v1/paid-apis/usage", v1_paid_usage_handler)

    # Legacy endpoints preserved
    app.router.add_get("/api/discovery/credentials", get_api_credentials_handler)
    app.router.add_post("/api/discovery/credentials", save_api_credential_handler)
    app.router.add_post("/api/discovery/credentials/{provider_id}/test", test_api_credential_handler)
