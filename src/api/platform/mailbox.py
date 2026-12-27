"""Short-lived, opt-in Gmail arrival indicators for the signed-in candidate."""

import asyncio
import base64
import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass
from email.utils import parseaddr
from urllib.parse import urlencode, urlsplit

import httpx
from aiohttp import web

SCOPE = "https://www.googleapis.com/auth/gmail.metadata"
GOOGLE = "https://oauth2.googleapis.com"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALLBACK = "/static/mail-callback.html"
PROVIDERS = {
    "greenhouse.io": "Greenhouse",
    "greenhouse-mail.io": "Greenhouse",
    "lever.co": "Lever",
    "ashbyhq.com": "Ashby",
    "smartrecruiters.com": "SmartRecruiters",
    "personio.de": "Personio",
    "personio.com": "Personio",
    "workable.com": "Workable",
    "teamtailor.com": "Teamtailor",
    "recruitee.com": "Recruitee",
    "breezy.hr": "Breezy",
    "bamboohr.com": "BambooHR",
    "applytojob.com": "JazzHR",
}


@dataclass(repr=False)
class Connection:
    expires: float
    state: str = ""
    verifier: str = ""
    token: str = ""
    checked: float = 0


CONNECTIONS = web.AppKey("mailbox_connections", dict)


def forget(request):
    cookie = request.cookies.get("auth_token", "")
    return request.app[CONNECTIONS].pop(hashlib.sha256(cookie.encode()).digest(), None)


async def expire(app):
    async def prune():
        while True:
            await asyncio.sleep(30)
            for key, c in list(app[CONNECTIONS].items()):
                if c.expires <= time.monotonic():
                    app[CONNECTIONS].pop(key, None)

    task = asyncio.create_task(prune())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    app[CONNECTIONS].clear()


def settings(request):
    origin = os.environ.get("AUTOBOT_GMAIL_ORIGIN", "").rstrip("/")
    client = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if (
        not client
        or not secret
        or origin != f"{request.scheme}://{request.host}"
        or os.getenv("AUTOBOT_STRICT_AUTH") != "1"
    ):
        return None
    if not request.secure and urlsplit(origin).hostname not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
        return None
    return origin, client, secret


async def fetch(client, url, *, token=None, params=None, data=None):
    response = await client.request(
        "POST" if data else "GET",
        url,
        headers={"Authorization": "Bearer " + token} if token else {},
        params=params,
        data=data,
    )
    response.raise_for_status()
    value = response.json()
    if not isinstance(value, dict):
        raise TypeError("Invalid provider response")
    return value


async def arrivals(client, token):
    result = await fetch(
        client,
        GMAIL + "/messages",
        token=token,
        params={"labelIds": "INBOX", "maxResults": 8, "fields": "messages(id)"},
    )

    async def summarize(message):
        mid = message["id"]
        if not re.fullmatch("[a-zA-Z0-9_-]{1,100}", mid):
            return None
        metadata = await fetch(
            client,
            GMAIL + "/messages/" + mid,
            token=token,
            params={
                "format": "metadata",
                "metadataHeaders": "From",
                "fields": "internalDate,payload(headers)",
            },
        )
        stamp = int(metadata["internalDate"]) // 1000
        if not 0 <= time.time() - stamp <= 900:
            return None
        headers = metadata.get("payload", {}).get("headers", [])
        sender = next((h["value"] for h in headers if h["name"].lower() == "from"), "")
        domain = parseaddr(sender)[1].lower().rpartition("@")[2]
        for suffix, provider in PROVIDERS.items():
            if domain == suffix or domain.endswith("." + suffix):
                return {"provider": provider, "received": stamp}
        return None

    messages = await asyncio.gather(
        *(summarize(m) for m in result.get("messages", [])[:8])
    )
    return [m for m in messages if m]


def error(message, status=400):
    return web.json_response({"error": message}, status=status)


async def mailbox(request):
    from src.web.server import USER_EMAIL_KEY

    config = settings(request)
    cookie = request.cookies.get("auth_token", "")
    email = request.get(USER_EMAIL_KEY)
    action = request.match_info.get("action", "status")
    if not config or not cookie or not email or "Authorization" in request.headers:
        if action == "status":
            return web.json_response({"available": False, "connected": False})
        return error("Gmail requires a configured, signed-in browser session.", 403)
    origin, client_id, secret = config
    connections = request.app[CONNECTIONS]
    key = hashlib.sha256(cookie.encode()).digest()
    now = time.monotonic()
    current = connections.get(key)
    if current and current.expires <= now:
        forget(request)
        current = None
    if action == "status":
        return web.json_response(
            {"available": True, "connected": bool(current and current.token)}
        )
    if (
        request.headers.get("Origin") != origin
        or request.content_type != "application/json"
    ):
        return error("Use the signed-in dashboard.", 403)
    redirect = origin + CALLBACK
    if action == "connect":
        if len(connections) >= 256 and key not in connections:
            return error("Try connecting later.", 429)
        if current and current.token:
            return error("Disconnect the current mailbox first.", 409)
        current = Connection(
            now + 300, secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        )
        connections[key] = current
        digest = hashlib.sha256(current.verifier.encode()).digest()
        query = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect,
                "state": current.state,
                "response_type": "code",
                "scope": SCOPE,
                "access_type": "online",
                "prompt": "select_account consent",
                "include_granted_scopes": "false",
                "code_challenge_method": "S256",
                "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
            }
        )
        return web.json_response(
            {"url": "https://accounts.google.com/o/oauth2/v2/auth?" + query}
        )
    if action == "disconnect":
        removed = forget(request)
        revoked = False
        if removed and removed.token:
            try:
                async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                    response = await client.post(
                        GOOGLE + "/revoke", data={"token": removed.token}
                    )
                    revoked = response.status_code == 200
            except httpx.HTTPError:
                pass
        return web.json_response({"connected": False, "revoked": revoked})
    if not current:
        return error("Connect Gmail again.", 409)
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
            if action == "complete":
                payload = await request.json()
                if not isinstance(payload, dict):
                    return error("Invalid authorization.")
                code = payload.get("code")
                state = payload.get("state")
                if (
                    not current.state
                    or not isinstance(state, str)
                    or not state.isascii()
                    or not secrets.compare_digest(current.state, state)
                    or not isinstance(code, str)
                    or not 1 <= len(code) <= 2048
                ):
                    return error("Expired or invalid authorization.")
                current.state = ""  # Single use, even during the token exchange.
                result = await fetch(
                    client,
                    GOOGLE + "/token",
                    data={
                        "client_id": client_id,
                        "client_secret": secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect,
                        "code_verifier": current.verifier,
                    },
                )
                if (
                    result.get("scope", "").split() != [SCOPE]
                    or result.get("token_type", "").lower() != "bearer"
                ):
                    return error("Only Gmail metadata access is supported.", 403)
                token = result["access_token"]
                profile = await fetch(
                    client,
                    GMAIL + "/profile",
                    token=token,
                    params={"fields": "emailAddress"},
                )
                if profile["emailAddress"].casefold() != email.casefold():
                    return error(
                        "Choose the same Google address you used to sign in to AutoBot.",
                        403,
                    )
                if (
                    connections.get(key) is not current
                    or current.expires <= time.monotonic()
                ):
                    return error("Session expired. Reconnect Gmail.", 409)
                duration = min(3600, int(result["expires_in"])) - 30
                if duration <= 0 or not token:
                    return error("Authorization expired.")
                connections[key] = Connection(time.monotonic() + duration, token=token)
                return web.json_response({"connected": True})
            if action == "check" and current.token:
                if current.checked and now - current.checked < 15:
                    return error("Wait 15 seconds between checks.", 429)
                current.checked = now
                messages = await arrivals(client, current.token)
                if (
                    connections.get(key) is not current
                    or current.expires <= time.monotonic()
                ):
                    return error("Session expired. Reconnect Gmail.", 409)
                return web.json_response({"arrivals": messages})
            return error("Connect Gmail again.", 409)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if (
            isinstance(exc, httpx.HTTPStatusError)
            and exc.response.status_code == 401
            and connections.get(key) is current
        ):
            forget(request)
            return error("Gmail access expired. Reconnect Gmail.", 409)
        return error(
            "Could not check Gmail. Open your inbox directly or reconnect.", 502
        )


def register_routes(app):
    app[CONNECTIONS] = {}
    app.cleanup_ctx.append(expire)
    app.router.add_get("/api/v1/mailbox", mailbox)
    app.router.add_post(
        "/api/v1/mailbox/{action:connect|complete|check|disconnect}", mailbox
    )
