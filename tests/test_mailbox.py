"""Only in-memory Google fixtures. No mailbox access during tests."""

import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer
from playwright.async_api import async_playwright, expect

from src.api.platform import mailbox
from src.web.server import create_app

BASE = "/api/v1/mailbox"
LOGIN = {
    "browser": True,
    "email": "student@example.org",
    "password": "Example-password-1234!",
}


def provider(monkeypatch, origin, account=LOGIN["email"], scope=mailbox.SCOPE):
    monkeypatch.setenv("AUTOBOT_GMAIL_ORIGIN", origin)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "example-client")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "private-client")
    calls = []

    async def fake(client, url, *, token=None, params=None, data=None):
        calls.append((url, params, data))
        if url == mailbox.GOOGLE + "/token":
            return {
                "access_token": "private-grant",
                "expires_in": 3600,
                "scope": scope,
                "token_type": "Bearer",
            }
        assert token == "private-grant"
        if url.endswith("/profile"):
            return {"emailAddress": account}
        if url.endswith("/messages"):
            assert params == {
                "labelIds": "INBOX",
                "maxResults": 8,
                "fields": "messages(id)",
            }
            return {"messages": [{"id": str(i)} for i in range(4)]}
        assert params == {
            "format": "metadata",
            "metadataHeaders": "From",
            "fields": "internalDate,payload(headers)",
        }
        i = int(url[-1])
        domain = ["greenhouse.io", "lever.co", "notgreenhouse.io", "other.invalid"][i]
        return {
            "internalDate": int(time.time() - 1000 * (i == 1)) * 1000,
            "payload": {
                "headers": [{"name": "From", "value": f"Hiring <sender@{domain}>"}]
            },
            "snippet": "never display",
        }

    monkeypatch.setattr(mailbox, "fetch", fake)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["ok", "mismatch", "scope", "logout", "expiry"])
async def test_consent_and_privacy(monkeypatch, case):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    app = create_app()
    async with TestClient(TestServer(app)) as client:
        origin = str(client.make_url("/")).rstrip("/")
        calls = provider(
            monkeypatch,
            origin,
            "another@example.org" if case == "mismatch" else LOGIN["email"],
            mailbox.SCOPE + (" more" if case == "scope" else ""),
        )
        headers = {"Origin": origin}
        assert (await client.get(BASE)).status == 401
        assert (await client.post("/api/auth/register", json=LOGIN)).status == 200
        assert (await client.post(BASE + "/connect", json={})).status == 403
        auth = await (
            await client.post(BASE + "/connect", json={}, headers=headers)
        ).json()
        query = parse_qs(urlsplit(auth["url"]).query)
        assert query["scope"] == [mailbox.SCOPE] and query["access_type"] == ["online"]
        assert query["redirect_uri"] == [origin + mailbox.CALLBACK]
        assert "private-client" not in auth["url"]

        async def complete(state):
            return await client.post(
                BASE + "/complete",
                headers=headers,
                json={"state": state, "code": "temporary"},
            )

        assert (await complete("wrong")).status == 400
        assert not calls
        async with TestClient(TestServer(create_app())) as other:
            assert (await other.get(BASE)).status == 401
        result = await complete(query["state"][0])
        if case in ("mismatch", "scope"):
            assert (
                result.status == 403
                and not (await (await client.get(BASE)).json())["connected"]
            )
            return
        assert (await result.json()) == {"connected": True}
        verifier = calls[0][2]["code_verifier"]
        assert query["code_challenge"] == [
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        ]
        assert (await complete(query["state"][0])).status == 400
        first_cookie = client.session.cookie_jar.filter_cookies(client.make_url("/"))[
            "auth_token"
        ].value
        if case == "expiry":
            next(iter(app[mailbox.CONNECTIONS].values())).expires = 0
            assert not (await (await client.get(BASE)).json())["connected"]
            assert not app[mailbox.CONNECTIONS]
            return
        if case == "logout":
            await client.post("/api/auth/logout", headers=headers, json={})
            assert not app[mailbox.CONNECTIONS]
            return
        response = await client.post(BASE + "/check", headers=headers, json={})
        assert response.headers["Cache-Control"] == "private, no-store"
        payload = await response.json()
        assert len(payload["arrivals"]) == 1
        assert payload["arrivals"][0]["provider"] == "Greenhouse"
        assert set(payload["arrivals"][0]) == {"provider", "received"}
        assert (
            await client.post(BASE + "/check", headers=headers, json={})
        ).status == 429
        await client.post(
            "/api/auth/register", json={**LOGIN, "email": "other@example.org"}
        )
        assert not (await (await client.get(BASE)).json())["connected"]
        assert (
            await client.post(BASE + "/check", headers=headers, json={})
        ).status == 409
        client.session.cookie_jar.update_cookies(
            {"auth_token": first_cookie}, response_url=client.make_url("/")
        )

        async def revoke(_client, url, *, data):
            assert url == mailbox.GOOGLE + "/revoke" and data == {
                "token": "private-grant"
            }
            return httpx.Response(200)

        monkeypatch.setattr(httpx.AsyncClient, "post", revoke)
        assert (
            await (
                await client.post(BASE + "/disconnect", headers=headers, json={})
            ).json()
        )["revoked"]
        assert not app[mailbox.CONNECTIONS]


@pytest.mark.asyncio
async def test_gmail_browser_callback(monkeypatch):
    monkeypatch.setenv("AUTOBOT_STRICT_AUTH", "1")
    async with TestServer(create_app()) as server, async_playwright() as pw:
        origin = str(server.make_url("/")).rstrip("/")
        provider(monkeypatch, origin)
        browser = await pw.chromium.launch(
            args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"]
        )
        page = await browser.new_page(viewport={"width": 1280, "height": 820})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        async def google(route):
            if not route.request.url.startswith("https://accounts.google.com/"):
                return await route.abort()
            state = parse_qs(urlsplit(route.request.url).query)["state"][0]
            await route.fulfill(
                content_type="text/html",
                body=f'<a href="{origin}{mailbox.CALLBACK}?state={state}&code=simulated">Allow</a>',
            )

        await page.context.route(re.compile(r"^https://"), google)
        page.set_default_timeout(9000)
        await page.goto(origin)
        await page.fill("#account-email", LOGIN["email"])
        await page.fill("#account-password", LOGIN["password"])
        async with page.expect_navigation():
            await page.click("#account-form button[value=register]")
        await page.click("#nav-apply-portals")
        await page.click("#mail-connect")
        await page.click("text=Allow")
        await page.click("#mail-check")
        await page.set_viewport_size({"width": 360, "height": 820})
        await expect(page.locator("#mail-result")).to_contain_text("Greenhouse")
        assert "code=" not in page.url
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        await browser.close()
