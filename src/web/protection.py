"""Request budgets for the single-process dashboard. Never trust proxy headers."""

import asyncio
import base64
import hashlib
import math
import os
import re
import time
from collections import OrderedDict
from pathlib import Path

from aiohttp import web

AUTH_PATHS = {
    f"{prefix}/auth/{action}"
    for prefix in ("/api", "/api/v1")
    for action in ("login", "register")
}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
EXT_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}$")
EXT_CORS_PREFIXES = (
    "/api/v1/extension/",
    "/api/v1/auth/login",
    "/api/v1/auth/me",
    "/api/v1/applications/attention",
)


def is_extension_cors_request(request) -> str | None:
    origin = request.headers.get("Origin") or ""
    if EXT_ORIGIN_RE.fullmatch(origin) and any(
        request.path.startswith(prefix) for prefix in EXT_CORS_PREFIXES
    ):
        return origin
    return None


class Budgets:
    """Per-event-loop token buckets. Bound memory even for rotating clients."""

    def __init__(self, max_keys=8192):
        self.auth_lock = asyncio.Lock()
        self.entries = OrderedDict()
        self.max_keys = max_keys

    def take(self, key, capacity, seconds, cost=1):
        now = time.monotonic()
        tokens, last = self.entries.pop(key, (capacity, now))
        rate = capacity / seconds
        available = min(capacity, tokens + (now - last) * rate)
        retry = 0
        if available < cost:
            retry = math.ceil((cost - available) / rate)
        else:
            available -= cost
        self.entries[key] = (available, now)
        if len(self.entries) > self.max_keys:
            self.entries.popitem(last=False)
        return retry


BUDGETS = web.AppKey("budgets", Budgets)


def limited(seconds):
    return web.json_response(
        {"error": "Too many requests. Please try again shortly."},
        status=429,
        headers={"Retry-After": str(seconds)},
    )


def local_request(request):
    return (
        request.remote in {"127.0.0.1", "::1"}
        and request.url.host in LOCAL_HOSTS
        and not any(
            h in request.headers
            for h in ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host")
        )
    )


@web.middleware
async def guard(request, handler):
    path = request.path
    peer = request.remote or "unknown"
    budgets = request.app[BUDGETS]
    retry = budgets.take(("peer", peer), 240, 60)
    if retry:
        return limited(retry)
    if not path.startswith("/api/"):
        return await handler(request)
    origin = request.headers.get("Origin")
    ext_origin = is_extension_cors_request(request)
    if ext_origin and request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers={
                "Access-Control-Allow-Origin": ext_origin,
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Vary": "Origin",
            },
        )
    if not ext_origin and (
        request.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}
        or (origin and origin != f"{request.scheme}://{request.host}")
    ):
        return web.json_response({"error": "Cross-origin request refused."}, status=403)
    if "token" in request.query:
        return web.json_response(
            {"error": "Use a session cookie or bearer header."}, status=401
        )
    if path in AUTH_PATHS and request.method == "POST":
        if (request.content_length or 0) > 16384:
            return web.json_response(
                {"error": "Credentials are too large."}, status=413
            )
        if (
            path.endswith("/register")
            and not local_request(request)
            and os.getenv("AUTOBOT_REMOTE_REGISTRATION") != "1"
        ):
            return web.json_response(
                {"error": "Remote registration is disabled."}, status=403
            )
        retry = budgets.take(("auth", peer), 10, 900) or budgets.take(
            "auth-total", 30, 60
        )
        if retry:
            return limited(retry)
    for key, minimum, maximum in (
        ("limit", 0 if path == "/api/apply-portals" else 1, 200),
        ("offset", 0, 1_000_000),
    ):
        if key in request.query:
            values = request.query.getall(key)
            if (
                len(values) != 1
                or not re.fullmatch("[0-9]{1,7}", values[0])
                or not minimum <= int(values[0]) <= maximum
            ):
                return web.json_response(
                    {"error": f"Invalid {key}. Use {minimum} to {maximum}."}, status=400
                )
    return await handler(request)


def account_limit(request, uid):
    if not request.path.startswith("/api/"):
        return 0
    budgets = request.app[BUDGETS]
    retry = budgets.take(("account", uid), 120, 60)
    if retry:
        return retry
    resource = request.path.rsplit("/", 1)[-1]
    if resource in {
        "jobs",
        "apply-portals",
        "portals",
        "merges",
        "verification-queue",
        "canonical-jobs",
        "boards",
        "companies",
        "personalized",
        "sources",
    }:
        # Charge by page size across legacy and versioned routes.
        fixed = {"companies": 200, "merges": 100, "verification-queue": 100}
        default = 100 if resource in {"boards", "sources"} else 50
        size = fixed.get(resource, int(request.query.get("limit", default)) or default)
        return budgets.take(("catalog", uid), 30, 60, math.ceil(size / 50))
    return 0


def content_policy():
    html = (
        Path(__file__)
        .with_name("static")
        .joinpath("index.html")
        .read_text(encoding="utf-8")
    )
    import_map = html.split('<script type="importmap">', 1)[1].split("</script>", 1)[0]
    digest = base64.b64encode(hashlib.sha256(import_map.encode()).digest()).decode()
    return (
        f"default-src 'self'; script-src 'self' 'sha256-{digest}'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' blob:; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )


CSP = content_policy()


async def secure_headers(request, response):
    """Also runs for early rejections, router errors, files and prepared streams."""
    headers = response.headers
    headers["Content-Security-Policy"] = CSP
    headers["Referrer-Policy"] = "no-referrer"
    headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Frame-Options"] = "DENY"
    headers["Cross-Origin-Resource-Policy"] = "same-origin"
    headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    ext_origin = is_extension_cors_request(request)
    if ext_origin:
        headers["Access-Control-Allow-Origin"] = ext_origin
        headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        headers["Cross-Origin-Resource-Policy"] = "cross-origin"
        headers["Vary"] = "Origin"
    if request.secure:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    if (
        request.path.startswith(("/static/vendor/", "/static/assets/"))
        and response.status == 200
    ):
        headers["Cache-Control"] = "private, max-age=3600"
    else:
        headers["Cache-Control"] = "private, no-store"
