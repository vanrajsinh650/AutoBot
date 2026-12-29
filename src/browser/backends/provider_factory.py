"""Unified browser provider factory across Chromium, Cloudflare Browser Run, Obscura, and Browserbase."""

from __future__ import annotations

import os
from typing import Any

from src.browser.backends.browserbase_backend import BrowserbaseBackend
from src.browser.backends.chromium_backend import ChromiumBackend
from src.browser.backends.cloudflare_backend import CloudflareBrowserBackend
from src.browser.backends.obscura_backend import ObscuraBackend
from src.browser.base_backend import BrowserBackend


def get_browser_backend(provider: str | None = None, **kwargs: Any) -> BrowserBackend:
    name = (provider or os.environ.get("AUTOBOT_BROWSER_PROVIDER") or os.environ.get("BROWSER_BACKEND") or "chromium").strip().lower()
    if name == "cloudflare":
        return CloudflareBrowserBackend(**kwargs)
    if name == "browserbase":
        return BrowserbaseBackend(**kwargs)
    if name == "obscura":
        return ObscuraBackend(**kwargs)
    return ChromiumBackend(**kwargs)


def browser_usage_summary(user_id: int | None = None) -> dict[str, Any]:
    """Return measured browser session count, duration, and failure telemetry."""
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
                    COALESCE(ROUND(AVG(NULLIF(duration_ms, 0))), 0) AS avg_duration_ms
                FROM browser_usage_logs {where}
                """,
                params,
            ).fetchone()
            return dict(row) if row else {}
    except Exception:  # noqa: BLE001
        return {"sessions": 0, "successes": 0, "total_duration_ms": 0, "avg_duration_ms": 0}
