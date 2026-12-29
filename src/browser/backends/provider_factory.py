"""Unified browser provider factory across Chromium, Cloudflare Browser Run, Obscura, and Browserbase."""

from __future__ import annotations

import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Callable

from playwright.async_api import Error as BrowserError

from src.browser.backends.browserbase_backend import BrowserbaseBackend
from src.browser.backends.chromium_backend import ChromiumBackend
from src.browser.backends.cloudflare_backend import CloudflareBrowserBackend
from src.browser.backends.obscura_backend import ObscuraBackend
from src.browser.base_backend import BrowserBackend

# Published list rates per browser-hour used ONLY for measured telemetry accounting
BROWSER_HOURLY_USD: dict[str, float] = {
    "chromium": 0.0,
    "obscura": 0.0,
    "cloudflare": 0.09,   # Cloudflare Browser Rendering paid rate beyond free daily hours
    "browserbase": 0.12,  # Browserbase starter/developer per-hour rate
}


def estimate_browser_cost_usd(provider: str, duration_ms: int) -> float:
    rate = BROWSER_HOURLY_USD.get((provider or "").strip().lower(), 0.0)
    if rate <= 0.0 or duration_ms <= 0:
        return 0.0
    return round((duration_ms / 3_600_000.0) * rate, 6)


def record_browser_usage(
    *,
    user_id: int | None,
    provider: str,
    action: str,
    session_id: str,
    duration_ms: int,
    success: bool,
    error_detail: str = "",
) -> None:
    cost_usd = estimate_browser_cost_usd(provider, duration_ms)
    try:
        from src.storage.db import get_db_connection

        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT INTO browser_usage_logs(
                    user_id, provider, action, session_id, duration_ms, success, error_detail, estimated_cost_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    provider,
                    action,
                    session_id,
                    int(duration_ms),
                    int(success),
                    (error_detail or "")[:300],
                    cost_usd,
                    int(time.time()),
                ),
            )
    except Exception:  # noqa: BLE001
        pass


class _ManagedContextProxy:
    """Wrap an isolated BrowserContext so close() terminates the remote CDP session and records usage."""

    def __init__(self, context: Any, close_cb: Callable[[bool, str], Any]):
        self._ctx = context
        self._close_cb = close_cb
        self._closed = False
        self._error = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx, name)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._close_cb(not self._error, self._error)


class RemoteReviewedBrowser:
    """
    Lazy per-task remote CDP browser lifecycle manager.
    Paid remote sessions are NEVER opened while polling an empty queue;
    each claimed task receives its own isolated session and closes it in finally:.
    """

    def __init__(self, backend_factory: Callable[[], Any], provider_name: str):
        self._factory = backend_factory
        self.provider_name = provider_name
        self._alive = True

    def is_connected(self) -> bool:
        return self._alive

    async def close(self) -> None:
        self._alive = False

    @asynccontextmanager
    async def session_scope(self):
        try:
            yield self
        finally:
            self._alive = False

    async def new_context(self, **options: Any) -> Any:
        backend = self._factory()
        started = time.monotonic()
        session_id = getattr(backend, "_session_id", "") or uuid.uuid4().hex[:16]
        await backend.start()
        ctx = await backend.browser.new_context(**options)

        async def transport(route):
            try:
                response = await route.fetch(max_redirects=0, max_retries=0, timeout=25000)
            except BrowserError:
                return await route.abort()
            try:
                if 300 <= response.status < 400:
                    return await route.abort()
                return await route.fulfill(response=response)
            finally:
                await response.dispose()

        await ctx.route("**/*", transport)
        await ctx.route_web_socket("**/*", lambda socket: socket.close())

        async def _teardown(ok: bool, err: str) -> None:
            try:
                await ctx.close()
            except Exception:
                pass
            try:
                await backend.close()
            except Exception:
                pass
            duration_ms = round((time.monotonic() - started) * 1000)
            record_browser_usage(
                user_id=getattr(backend, "_user_id", None),
                provider=self.provider_name,
                action="task_session",
                session_id=session_id,
                duration_ms=duration_ms,
                success=ok,
                error_detail=err,
            )

        return _ManagedContextProxy(ctx, _teardown)


def get_browser_backend(provider: str | None = None, **kwargs: Any) -> BrowserBackend:
    name = (provider or os.environ.get("AUTOBOT_BROWSER_PROVIDER") or os.environ.get("BROWSER_BACKEND") or "chromium").strip().lower()
    if name == "cloudflare":
        kwargs.pop("headless", None)
        return CloudflareBrowserBackend(**kwargs)
    if name == "browserbase":
        kwargs.pop("headless", None)
        return BrowserbaseBackend(**kwargs)
    if name == "obscura":
        return ObscuraBackend(**kwargs)
    return ChromiumBackend(**kwargs)


def browser_usage_summary(user_id: int | None = None) -> dict[str, Any]:
    """Return measured browser session count, duration, cost, and failure telemetry."""
    try:
        from src.storage.db import get_db_connection

        with get_db_connection() as conn:
            where = "WHERE user_id = ?" if user_id is not None else ""
            params = (user_id,) if user_id is not None else ()
            row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS sessions,
                    COALESCE(SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END), 0) AS successes,
                    COALESCE(SUM(duration_ms), 0) AS total_duration_ms,
                    COALESCE(ROUND(AVG(NULLIF(duration_ms, 0))), 0) AS avg_duration_ms,
                    COALESCE(ROUND(SUM(COALESCE(estimated_cost_usd, 0.0)), 6), 0.0) AS estimated_cost_usd
                FROM browser_usage_logs {where}
                """,
                params,
            ).fetchone()
            return dict(row) if row else {}
    except Exception:  # noqa: BLE001
        return {
            "sessions": 0,
            "successes": 0,
            "total_duration_ms": 0,
            "avg_duration_ms": 0,
            "estimated_cost_usd": 0.0,
        }
