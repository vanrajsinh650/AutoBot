"""Cloudflare Browser Rendering / Browser Run CDP backend implementing BrowserBackend."""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
import time
import uuid
from pathlib import Path
from typing import Optional, Union

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from src.browser.base_backend import BrowserBackend
from src.utils.config import get_env
from src.utils.logger import logger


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
    from src.browser.backends.provider_factory import record_browser_usage as _record

    _record(
        user_id=user_id,
        provider=provider,
        action=action,
        session_id=session_id,
        duration_ms=duration_ms,
        success=success,
        error_detail=error_detail,
    )


class CloudflareBrowserBackend(BrowserBackend):
    """
    Managed remote browser via Cloudflare Browser Run / Rendering CDP.
    Creates strictly isolated per-task BrowserContexts and closes sessions promptly
    so paid browser minutes are never held idle while awaiting user input.
    """

    def __init__(
        self,
        *,
        account_id: str = "",
        api_token: str = "",
        cdp_url: str = "",
        user_id: int | None = None,
        timeout_ms: int = 30_000,
    ):
        env = get_env()
        self._account_id = (account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or env.cloudflare_account_id or "").strip()
        self._api_token = (api_token or os.environ.get("CLOUDFLARE_API_TOKEN") or env.cloudflare_api_token or "").strip()
        self._explicit_cdp = (cdp_url or os.environ.get("CLOUDFLARE_BROWSER_RUN_URL") or env.cloudflare_browser_run_url or "").strip()
        self._user_id = user_id
        self._timeout_ms = timeout_ms
        self._session_id = uuid.uuid4().hex[:16]
        self._started_at: float | None = None
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    @property
    def backend_name(self) -> str:
        return "cloudflare"

    def is_configured(self) -> bool:
        return bool(self._explicit_cdp or (self._account_id and self._api_token))

    def _cdp_endpoint(self) -> tuple[str, dict[str, str]]:
        if self._explicit_cdp:
            headers = {"Authorization": f"Bearer {self._api_token}"} if self._api_token else {}
            return self._explicit_cdp, headers
        if not self._account_id or not self._api_token:
            raise ValueError("Cloudflare Browser Run requires CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.")
        url = f"wss://api.cloudflare.com/client/v4/accounts/{self._account_id}/browser-rendering/cdp"
        return url, {"Authorization": f"Bearer {self._api_token}"}

    async def start(self) -> None:
        endpoint, headers = self._cdp_endpoint()
        self._started_at = time.monotonic()
        self._pw = await async_playwright().start()
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(
                endpoint,
                headers=headers or None,
                timeout=self._timeout_ms,
            )
            self._context = await self._browser.new_context(
                service_workers="block",
                accept_downloads=False,
            )
            self._page = await self._context.new_page()
            self._page.set_default_timeout(min(self._timeout_ms, 15_000))
            logger.info("[cloudflare-browser] Connected remote Browser Run session %s", self._session_id)
        except Exception as exc:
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

    async def is_healthy(self) -> bool:
        return bool(self._browser and self._browser.is_connected())

    @asynccontextmanager
    async def reviewed_browser(self):
        """Yield a lazy remote CDP browser handle that only acquires Cloudflare Browser Run per claimed task."""
        if not self.is_configured():
            raise ValueError("Cloudflare Browser Run requires CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN.")
        from src.browser.backends.provider_factory import RemoteReviewedBrowser

        mgr = RemoteReviewedBrowser(
            lambda: CloudflareBrowserBackend(
                account_id=self._account_id,
                api_token=self._api_token,
                cdp_url=self._explicit_cdp,
                user_id=self._user_id,
                timeout_ms=self._timeout_ms,
            ),
            self.backend_name,
        )
        async with mgr.session_scope() as browser:
            yield browser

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
