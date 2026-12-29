"""Authentication & session route handlers (`/api/v1/auth/*` + `/api/auth/*`)."""

from __future__ import annotations

import asyncio
import os
import shutil

from aiohttp import web

from src.api.shared import get_current_user_id, resolve_path
from src.storage.auth import (
    authenticate_user,
    create_session,
    create_user,
    revoke_session,
)
from src.storage.db import get_candidate_profile, get_db_connection, is_admin_user
from src.web.protection import BUDGETS


async def auth_logout_handler(request: web.Request) -> web.Response:
    token = request.headers.get("Authorization", "").removeprefix(
        "Bearer "
    ) or request.cookies.get("auth_token")
    if token:
        from src.api.platform.mailbox import forget

        forget(request)
        revoke_session(token)
    response = web.json_response({"success": True})
    response.del_cookie("auth_token")
    return response


async def _authenticate(request: web.Request, *, register: bool) -> web.Response:
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "Expected an object."}, status=400)
    email, password = body.get("email"), body.get("password")
    if (
        not isinstance(email, str)
        or len(email) > 320
        or not isinstance(password, str)
        or len(password) > 1024
    ):
        return web.json_response({"error": "Invalid email or password."}, status=400)
    email = email.strip().lower()
    async with request.app[BUDGETS].auth_lock:
        if register:
            success, uid, msg = await asyncio.to_thread(create_user, email, password)
            if not success:
                return web.json_response({"error": msg}, status=400)
            user = {"id": uid, "email": email}
        else:
            success, user, msg = await asyncio.to_thread(
                authenticate_user, email, password
            )
            if not success or not user:
                return web.json_response({"error": msg}, status=401)
        token = await asyncio.to_thread(create_session, user["id"], user["email"])
    data = {"success": True, "user": user, "message": msg}
    if body.get("browser") is not True or request.content_type != "application/json":
        return web.json_response({**data, "token": token})
    response = web.json_response(data)
    response.set_cookie(
        "auth_token",
        token,
        httponly=True,
        samesite="Strict",
        secure=request.secure
        or request.url.host not in ("127.0.0.1", "localhost", "::1"),
    )
    return response


async def auth_register_handler(request: web.Request) -> web.Response:
    return await _authenticate(request, register=True)


async def auth_login_handler(request: web.Request) -> web.Response:
    return await _authenticate(request, register=False)


async def auth_me_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response(
            {"authenticated": False, "user_id": None, "error": "Not authenticated"},
            status=401,
        )

    profile = get_candidate_profile(user_id) or {}
    email = request.get("user_email")
    if not email:
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT email FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            if row:
                email = row["email"]

    return web.json_response(
        {
            "authenticated": True,
            "strict": os.getenv("AUTOBOT_STRICT_AUTH") != "0",
            "user_id": user_id,
            "email": email or "local@autobot",
            "is_admin": is_admin_user(user_id),
            "profile": profile,
        }
    )


async def logout_handler(request: web.Request) -> web.Response:
    if os.getenv("AUTOBOT_STRICT_AUTH") != "0" or get_current_user_id(request) != 1:
        return await auth_logout_handler(request)
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if token:
        revoke_session(token)

    session_file = resolve_path("data/session/linkedin_state.json")
    user_data_dir = resolve_path("data/session/user_data")

    cleared = False
    if session_file.exists():
        session_file.unlink()
        cleared = True
    if user_data_dir.exists():
        shutil.rmtree(user_data_dir, ignore_errors=True)
        cleared = True

    return web.json_response(
        {
            "success": True,
            "cleared": cleared,
            "message": "Session cleared successfully.",
        }
    )


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/v1/auth/register", auth_register_handler)
    app.router.add_post("/api/v1/auth/login", auth_login_handler)
    app.router.add_post("/api/v1/auth/logout", auth_logout_handler)
    app.router.add_get("/api/v1/auth/me", auth_me_handler)

    app.router.add_post("/api/auth/register", auth_register_handler)
    app.router.add_post("/api/auth/login", auth_login_handler)
    app.router.add_post("/api/auth/logout", auth_logout_handler)
    app.router.add_get("/api/auth/me", auth_me_handler)
    app.router.add_post("/api/logout", logout_handler)
