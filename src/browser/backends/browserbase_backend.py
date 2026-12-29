"""Browserbase CDP adapter implementing BrowserBackend and per-task session lifecycle."""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
import time
import uuid
from pathlib import Path
from typing import Optional, Union

import httpx
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from src.browser.base_backend import BrowserBackend
from src.utils.config import get_env


class BrowserbaseBackend(BrowserBackend):
    """Browserbase provider sharing the BrowserBackend and reviewed_browser lifecycle contract."""

    def __init__(
        self,
        *,
        api_key: str = "",
        project_id: str = "",
        connect_url: str = "",
        user_id: int | None = None,
        timeout_ms: int = 30_000,
    ):
        env = get_env()
        self._api_key = (api_key or os.environ.get("BROWSERBASE_API_KEY") or env.browserbase_api_key or "").strip()
        self._project_id = (project_id or os.environ.get("BROWSERBASE_PROJECT_ID") or env.browserbase_project_id or "").strip()
        self._connect_url = connect_url.strip()
        self._user_id = user_id
        self._timeout_ms = timeout_ms
        self._session_id = uuid.uuid4().hex[:16]
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._started_at: float | None = None

    @property
    def backend_name(self) -> str:
        return "browserbase"

    def is_configured(self) -> bool:
        return bool(self._connect_url or (self._api_key and self._project_id))

    async def _provision_connect_url(self) -> str:
        if self._connect_url:
            return self._connect_url
        if not (self._api_key and self._project_id):
            raise ValueError("Browserbase requires BROWSERBASE_API_KEY and BROWSERBASE_PROJECT_ID.")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.browserbase.com/v1/sessions",
                headers={"x-bb-api-key": self._api_key, "Content-Type": "application/json"},
                json={"projectId": self._project_id, "keepAlive": False},
            )
            if resp.status_code not in (200, 201):
                raise ValueError(f"Browserbase session creation failed ({resp.status_code}).")
            data = resp.json()
            self._session_id = str(data.get("id") or self._session_id)
            connect_url = str(data.get("connectUrl") or "").strip()
            if not connect_url:
                raise ValueError("Browserbase response omitted connectUrl.")
            return connect_url

    async def start(self) -> None:
        self._started_at = time.monotonic()
        try:
            endpoint = await self._provision_connect_url()
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(endpoint, timeout=self._timeout_ms)
            self._context = await self._browser.new_context(service_workers="block", accept_downloads=False)
            self._page = await self._context.new_page()
            self._page.set_default_timeout(min(self._timeout_ms, 15_000))
        except Exception as exc:
            from src.browser.backends.provider_factory import record_browser_usage

            record_browser_usage(
                user_id=self._user_id,
                provider=self.backend_name,
                action="connect",
                session_id=self._session_id,
                duration_ms=round((time.monotonic() - self._started_at) * 1000),
                success=False,
                error_detail=type(exc).__name__,
            )
            await self.close()
            raise

    @asynccontextmanager
    async def reviewed_browser(self):
        if not self.is_configured():
            raise ValueError("Browserbase requires BROWSERBASE_API_KEY and BROWSERBASE_PROJECT_ID.")
        from src.browser.backends.provider_factory import RemoteReviewedBrowser

        mgr = RemoteReviewedBrowser(
            lambda: BrowserbaseBackend(
                api_key=self._api_key,
                project_id=self._project_id,
                connect_url=self._connect_url,
                user_id=self._user_id,
                timeout_ms=self._timeout_ms,
            ),
            self.backend_name,
        )
        async with mgr.session_scope() as browser:
            yield browser

    async def is_healthy(self) -> bool:
        return bool(self._browser and self._browser.is_connected())

    async def close(self) -> None:
        duration_ms = round((time.monotonic() - self._started_at) * 1000) if self._started_at else 0
        try:
            if self._context:
                await self._context.close()
        except Exception:
            pass
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        finally:
            self._context = None
            self._browser = None
            self._page = None
            self._pw = None
            if self._started_at is not None:
                from src.browser.backends.provider_factory import record_browser_usage

                record_browser_usage(
                    user_id=self._user_id,
                    provider=self.backend_name,
                    action="session",
                    session_id=self._session_id,
                    duration_ms=duration_ms,
                    success=True,
                )
                self._started_at = None

    @property
    def context(self) -> Optional[BrowserContext]:
        return self._context

    @property
    def page(self) -> Optional[Page]:
        return self._page

    @property
    def browser(self) -> Optional[Browser]:
        return self._browser

    @property
    def playwright(self) -> Optional[Playwright]:
        return self._pw

    async def upload_file(self, page: Page, selector: str, file_path: Union[str, Path]) -> bool:
        path = Path(file_path)
        if not path.is_file():
            return False
        await page.locator(selector).first.set_input_files(str(path))
        return True
