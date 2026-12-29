"""Browserbase CDP adapter stub implementing BrowserBackend for seamless future plug-in."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional, Union

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from src.browser.base_backend import BrowserBackend
from src.utils.config import get_env


class BrowserbaseBackend(BrowserBackend):
    """Drop-in Browserbase provider sharing the BrowserBackend contract."""

    def __init__(self, *, api_key: str = "", project_id: str = "", connect_url: str = ""):
        env = get_env()
        self._api_key = (api_key or os.environ.get("BROWSERBASE_API_KEY") or env.browserbase_api_key or "").strip()
        self._project_id = (project_id or os.environ.get("BROWSERBASE_PROJECT_ID") or env.browserbase_project_id or "").strip()
        self._connect_url = connect_url.strip()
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

    async def start(self) -> None:
        if not self._connect_url:
            raise ValueError("Browserbase session connect_url or provisioning is not enabled.")
        self._started_at = time.monotonic()
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.connect_over_cdp(self._connect_url, timeout=30_000)
        self._context = await self._browser.new_context(service_workers="block", accept_downloads=False)
        self._page = await self._context.new_page()

    async def is_healthy(self) -> bool:
        return bool(self._browser and self._browser.is_connected())

    async def close(self) -> None:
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
