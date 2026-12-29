"""
Playwright Chromium Browser Backend for AutoBot v2.3.
Full anti-detection: canvas noise, WebGL fingerprint randomization,
TLS-aware user-agent rotation, fresh profiles per job, and proxy support.
"""

import asyncio
import os
import random
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import Error as BrowserError

from src.browser.base_backend import BrowserBackend
from src.browser.popup_handler import POPUP_AUTO_DISMISS_SCRIPT
from src.utils.config import PROJECT_ROOT, AppConfig, EnvSettings, get_config, get_env
from src.utils.human_behavior import CURSOR_OVERLAY_SCRIPT
from src.utils.logger import logger

DEFAULT_SESSION_DIR = PROJECT_ROOT / "data" / "session"
DEFAULT_SESSION_FILE = DEFAULT_SESSION_DIR / "browser_state.json"
DEFAULT_USER_DATA_DIR = DEFAULT_SESSION_DIR / "user_data"

# ── Random User-Agent Rotation ────────────────────────────────────
_USER_AGENTS = [
    # Windows Chrome
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    # macOS Chrome
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    # Linux Chrome
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    # Edge (Windows)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0",
    # Firefox Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0",
    # Firefox macOS
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:133.0) Gecko/20100101 Firefox/133.0",
    # Firefox Linux
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
]


def _pick_ua() -> str:
    """Pick a random User-Agent from the rotation list."""
    return random.choice(_USER_AGENTS)


# ── Canvas Noise Script ───────────────────────────────────────────
def _canvas_noise_script(seed: int) -> str:
    """Inject random noise into Canvas2D rendering to produce a different hash each session."""
    noise = f"{seed:x}"
    return f"""(() => {{
      const origGetContext = HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext = function(type, attrs) {{
        const ctx = origGetContext.call(this, type, attrs);
        if (!ctx || type !== '2d') return ctx;
        const origFillText = ctx.fillText;
        const origStrokeText = ctx.strokeText;
        const noise = {noise!r};
        ctx.fillText = function(text, x, y, maxWidth) {{
          if (typeof x === 'number') x += (Math.random() - 0.5) * 0.8;
          if (typeof y === 'number') y += (Math.random() - 0.5) * 0.8;
          return origFillText.call(this, text, x, y, maxWidth);
        }};
        ctx.strokeText = function(text, x, y, maxWidth) {{
          if (typeof x === 'number') x += (Math.random() - 0.5) * 0.8;
          if (typeof y === 'number') y += (Math.random() - 0.5) * 0.8;
          return origStrokeText.call(this, text, x, y, maxWidth);
        }};
        return ctx;
      }};
    }})();"""


# ── WebGL Noise Script ────────────────────────────────────────────
def _webgl_noise_script() -> str:
    """Randomize WebGL renderer and vendor strings to avoid fingerprint consistency."""
    return """(() => {
      // Randomize WebGL renderer to avoid consistent fingerprint
      const origGetParameter = WebGLRenderingContext.prototype.getParameter;
      WebGLRenderingContext.prototype.getParameter = function(param) {
        if (param === 37445) { // UNMASKED_RENDERER_WEBGL
          return 'Intel Inc. (Intel Corporation)';
        }
        if (param === 37446) { // UNMASKED_VENDOR_WEBGL
          return 'Intel Inc.';
        }
        return origGetParameter.call(this, param);
      };
      // Same for WebGl2
      const origGetParameter2 = WebGL2RenderingContext.prototype.getParameter;
      WebGL2RenderingContext.prototype.getParameter = function(param) {
        if (param === 37445) {
          return 'Intel Inc. (Intel Corporation)';
        }
        if (param === 37446) {
          return 'Intel Inc.';
        }
        return origGetParameter2.call(this, param);
      };
    })();"""


# ── Enhanced Stealth Script ───────────────────────────────────────
STEALTH_EVASION_SCRIPT = """
(() => {
  // 1. Remove navigator.webdriver cleanly from prototype without own-property tell
  try {
    const proto = Object.getPrototypeOf(navigator);
    delete proto.webdriver;
    Object.defineProperty(proto, 'webdriver', {
      get: () => undefined,
      enumerable: true,
      configurable: true
    });
  } catch (e) {}

  // 2. Realistic window.chrome object
  if (!window.chrome) {
    window.chrome = {};
  }
  if (!window.chrome.runtime) {
    window.chrome.runtime = { connect: () => {}, sendMessage: () => {}, id: undefined };
  }
  if (!window.chrome.loadTimes) {
    window.chrome.loadTimes = () => ({
      commitLoadTime: Date.now() / 1000,
      connectionInfo: 'h2',
      finishDocumentLoadTime: Date.now() / 1000,
      finishLoadTime: Date.now() / 1000,
      firstPaintAfterLoadTime: 0,
      firstPaintTime: Date.now() / 1000,
      navigationType: 'Other',
      npnNegotiatedProtocol: 'h2',
      requestTime: (Date.now() - 300) / 1000,
      startLoadTime: (Date.now() - 300) / 1000,
      wasAlternateProtocolAvailable: false,
      wasFetchedViaSpdy: true,
      wasNpnNegotiated: true
    });
  }
  if (!window.chrome.csi) {
    window.chrome.csi = () => ({ onloadT: Date.now(), pageT: 200, startE: Date.now() - 200, tran: 15 });
  }
  if (!window.chrome.app) {
    window.chrome.app = {
      isInstalled: false,
      InstallState: { DISABLED: 'disabled', INSTALLED: 'installed', NOT_INSTALLED: 'not_installed' },
      RunningState: { CANNOT_RUN: 'cannot_run', READY_TO_RUN: 'ready_to_run', RUNNING: 'running' }
    };
  }

  // 3. Permissions query spoofing
  try {
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = (parameters) => (
      parameters.name === 'notifications' ?
        Promise.resolve({ state: Notification.permission }) :
        originalQuery(parameters)
    );
  } catch (e) {}

  // 4. Default standard Chrome plugins
  try {
    if (!navigator.plugins || navigator.plugins.length === 0) {
      const makePlugin = (name, description, filename) => {
        const p = Object.create(Plugin.prototype);
        Object.defineProperties(p, {
          name: { value: name, enumerable: true },
          description: { value: description, enumerable: true },
          filename: { value: filename, enumerable: true },
          length: { value: 0, enumerable: true }
        });
        return p;
      };
      const plugins = [
        makePlugin('PDF Viewer', 'Portable Document Format', 'internal-pdf-viewer'),
        makePlugin('Chrome PDF Viewer', 'Portable Document Format', 'internal-pdf-viewer'),
        makePlugin('Chromium PDF Viewer', 'Portable Document Format', 'internal-pdf-viewer'),
        makePlugin('Microsoft Edge PDF Viewer', 'Portable Document Format', 'internal-pdf-viewer'),
        makePlugin('WebKit built-in PDF', 'Portable Document Format', 'internal-pdf-viewer')
      ];
      Object.defineProperty(navigator, 'plugins', {
        get: () => plugins,
        enumerable: true,
        configurable: true
      });
    }
  } catch (e) {}

  // 5. Default natural languages
  try {
    Object.defineProperty(navigator, 'languages', {
      get: () => ['en-US', 'en'],
      enumerable: true,
      configurable: true
    });
  } catch (e) {}

  // 6. Spoof hardwareConcurrency (real desktops have 8-16 cores, headless shows 2)
  try {
    Object.defineProperty(navigator, 'hardwareConcurrency', {
      get: () => 8,
      enumerable: true,
      configurable: true
    });
  } catch (e) {}

  // 7. Spoof platform string
  try {
    const platforms = ['Win32', 'MacIntel', 'Linux x86_64'];
    Object.defineProperty(navigator, 'platform', {
      get: () => platforms[Math.floor(Math.random() * platforms.length)],
      enumerable: true,
      configurable: true
    });
  } catch (e) {}

  // 8. Spoof vendor
  try {
    Object.defineProperty(navigator, 'vendor', {
      get: () => 'Google Inc.',
      enumerable: true,
      configurable: true
    });
  } catch (e) {}

  // 9. Spoof connection information (real browsers report downlink/rtt)
  try {
    if (!navigator.connection) {
      Object.defineProperty(navigator, 'connection', {
        get: () => ({
          downlink: (Math.random() * 15 + 5).toFixed(1),
          effectiveType: '4g',
          rtt: Math.floor(Math.random() * 80 + 20),
          saveData: false,
          onchange: null,
          addEventListener: () => {},
          removeEventListener: () => {},
          dispatchEvent: () => {}
        }),
        enumerable: true,
        configurable: true
      });
    }
  } catch (e) {}

  // 10. Spoof security policy / privacy-sandbox
  try {
    if (!window.navigator?.permissions) {
      window.navigator.permissions = window.navigator.permissions || {};
    }
    const origQuery2 = window.navigator.permissions?.query;
    if (origQuery2) {
      window.navigator.permissions.query = (parameters) => (
        parameters.name === 'notifications' ?
          Promise.resolve({ state: Notification.permission }) :
          origQuery2(parameters)
      );
    }
  } catch (e) {}

  // 11. Remove automation-related properties that Cloudflare checks
  try {
    delete window.chrome?.cws;
    delete window.chrome?.runtime?.connect;
    // Clear any CDP-related globals
    if (window.navigator?.serviceWorker) {
      const origRegister = window.navigator.serviceWorker.register;
      window.navigator.serviceWorker.register = async () => ({
        update: () => Promise.resolve(),
        unregister: () => Promise.resolve(),
        onupdatefound: null,
      });
    }
  } catch (e) {}
})();
"""


class ReviewedBrowser:
    """Isolate each job and stop the browser from replaying POSTs on redirects."""

    def __init__(self, browser: Browser):
        self.browser = browser

    def is_connected(self) -> bool:
        return self.browser.is_connected()

    async def new_context(self, **options) -> BrowserContext:
        import time
        import uuid

        started = time.monotonic()
        sid = uuid.uuid4().hex[:16]
        context = await self.browser.new_context(**options)

        async def transport(route):
            # The worker installs its allowlist last, so it runs before this
            # transport. Playwright does not rerun route handlers on redirects.
            # Apply the redirect policy to scripts and fetches too. A followed
            # redirect would otherwise skip the worker's destination check.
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

        await context.route("**/*", transport)
        await context.route_web_socket("**/*", lambda socket: socket.close())
        orig_close = context.close

        async def _tracked_close():
            try:
                return await orig_close()
            finally:
                from src.browser.backends.provider_factory import record_browser_usage

                record_browser_usage(
                    user_id=None,
                    provider="chromium",
                    action="task_context",
                    session_id=sid,
                    duration_ms=round((time.monotonic() - started) * 1000),
                    success=True,
                )

        context.close = _tracked_close  # type: ignore[method-assign]
        return context


class ChromiumBackend(BrowserBackend):
    """
    Standard Chromium backend powered by Playwright with full anti-detection.
    Supports canvas noise, WebGL fingerprint randomization, user-agent rotation,
    fresh profiles per job, and residential proxy integration.
    """

    def __init__(
        self,
        cfg: AppConfig | None = None,
        env: EnvSettings | None = None,
        session_file: Path | None = None,
        user_data_dir: Path | None = None,
        headless: bool | None = None,
        executable_path: str | Path | None = None,
        fresh_profile: bool = True,
    ):
        self.cfg = cfg or get_config()
        self.env = env or get_env()
        self.session_file = Path(session_file) if session_file else DEFAULT_SESSION_FILE
        self.session_dir = self.session_file.parent
        self.fresh_profile = fresh_profile
        self._owns_temp_profile = False

        if user_data_dir is not None:
            self.user_data_dir: Path | None = Path(user_data_dir)
        elif fresh_profile:
            # Created lazily in start() inside self.session_dir to prevent leaking directories.
            self.user_data_dir = None
        else:
            self.user_data_dir = self.session_dir / "user_data"

        self.custom_executable_path = str(executable_path).strip() if executable_path else None

        if headless is not None:
            self.headless = headless
        else:
            self.headless = bool(self.env.headless)

        if not self.headless and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            uid = os.getuid() if hasattr(os, "getuid") else 1000
            if not os.environ.get("XDG_RUNTIME_DIR"):
                user_run = Path(f"/run/user/{uid}")
                if user_run.exists():
                    os.environ["XDG_RUNTIME_DIR"] = str(user_run)
            if Path("/tmp/.X11-unix/X0").exists():
                os.environ["DISPLAY"] = ":0"
            for wsock in Path(f"/run/user/{uid}").glob("wayland-*"):
                if not wsock.name.endswith(".lock"):
                    os.environ["WAYLAND_DISPLAY"] = wsock.name
                    break
            if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
                logger.info("[browser]No display server detected; running Chromium in headless mode.[/browser]")
                self.headless = True

        # Anti-detection config (supports AntiDetectionConfig, dict, EnvSettings, and env vars)
        def _env_bool(env_name: str, cfg_key: str, env_attr: str, default: bool = True) -> bool:
            raw_env = os.getenv(env_name)
            if raw_env is not None and raw_env.strip() != "":
                return raw_env.strip().lower() not in ("0", "false", "no", "off")
            cfg_ad = getattr(self.cfg, "anti_detection", None)
            if isinstance(cfg_ad, dict) and cfg_key in cfg_ad:
                return bool(cfg_ad[cfg_key])
            if cfg_ad is not None and hasattr(cfg_ad, cfg_key):
                return bool(getattr(cfg_ad, cfg_key))
            return bool(getattr(self.env, env_attr, default))

        def _ad_str(env_name: str, cfg_key: str, env_attr: str) -> str:
            raw_env = os.getenv(env_name, "").strip()
            if raw_env:
                return raw_env
            env_val = str(getattr(self.env, env_attr, "") or "").strip()
            if env_val:
                return env_val
            cfg_ad = getattr(self.cfg, "anti_detection", None)
            if isinstance(cfg_ad, dict):
                return str(cfg_ad.get(cfg_key) or "").strip()
            return str(getattr(cfg_ad, cfg_key, "") or "").strip() if cfg_ad is not None else ""

        self.anti_detection = getattr(self.cfg, "anti_detection", None) or {}
        self.ad_enabled = _env_bool("ANTI_DETECTION_ENABLED", "enabled", "anti_detection_enabled", True)
        self.rotate_ua = _env_bool("ANTI_DETECTION_ROTATE_UA", "rotate_user_agent", "anti_detection_rotate_ua", True)
        self.canvas_noise = _env_bool("ANTI_DETECTION_CANVAS", "canvas_noise", "anti_detection_canvas_noise", True)
        self.webgl_noise = _env_bool("ANTI_DETECTION_WEBGL", "webgl_noise", "anti_detection_webgl_noise", True)
        self.hide_webdriver = _env_bool("ANTI_DETECTION_HIDE_WEBDRIVER", "hide_webdriver", "anti_detection_hide_webdriver", True)
        self.proxy = _ad_str("ANTI_DETECTION_PROXY", "proxy", "anti_detection_proxy")
        self.proxy_user = _ad_str("ANTI_DETECTION_PROXY_USER", "proxy_user", "anti_detection_proxy_user")
        self.proxy_pass = _ad_str("ANTI_DETECTION_PROXY_PASS", "proxy_pass", "anti_detection_proxy_pass")

        cfg_ad = self.anti_detection
        raw_pause = (
            cfg_ad.get("random_pause_range", [2000, 6000])
            if isinstance(cfg_ad, dict)
            else getattr(cfg_ad, "random_pause_range", [2000, 6000])
        )
        lo, hi = int(raw_pause[0]), int(raw_pause[1])
        self.random_pause_range = (min(lo, hi), max(lo, hi))

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self.active_executable_path: str | None = None
        self._session_seed: int = random.randint(0, 0xFFFFFFFF)

    def _resolve_executable_path(self) -> str | None:
        """
        Locate system Google Chrome or custom browser binary if available.
        Prefers real system Google Chrome over testing Chromium for anti-bot evasion and human authenticity.
        Strictly excludes and bans Brave.
        """
        def _is_allowed(p: str | None) -> bool:
            if not p:
                return False
            if "brave" in p.lower():
                return False
            return Path(p).exists() or bool(shutil.which(p))

        if self.custom_executable_path and _is_allowed(self.custom_executable_path):
            return self.custom_executable_path

        env_path = (
            getattr(self.env, "browser_executable_path", None)
            or os.environ.get("BROWSER_EXECUTABLE_PATH", "").strip()
            or getattr(getattr(self.cfg, "browser", None), "executable_path", "").strip()
        )
        if env_path and _is_allowed(env_path):
            return env_path

        use_system_chrome = getattr(self.env, "use_system_chrome", True)
        if os.environ.get("USE_SYSTEM_CHROME", "").lower() in ("false", "0", "no"):
            use_system_chrome = False
        if not use_system_chrome:
            return None

        candidates = [
            "/var/lib/flatpak/app/com.google.Chrome/current/active/files/extra/chrome",
            str(Path.home() / ".local/share/flatpak/app/com.google.Chrome/current/active/files/extra/chrome"),
            shutil.which("google-chrome-stable"),
            shutil.which("google-chrome"),
            "/var/lib/flatpak/exports/bin/com.google.Chrome",
            str(Path.home() / ".local/share/flatpak/exports/bin/com.google.Chrome"),
            shutil.which("chromium-browser"),
            shutil.which("chromium"),
        ]

        for cand in candidates:
            if _is_allowed(cand):
                return cand

        return None

    @property
    def backend_name(self) -> str:
        return "chromium"

    @property
    def context(self) -> BrowserContext | None:
        return self._context

    @property
    def page(self) -> Page | None:
        return self._page

    @property
    def browser(self) -> Browser | None:
        return self._browser

    @property
    def playwright(self) -> Playwright | None:
        return self._playwright

    @asynccontextmanager
    async def reviewed_browser(self):
        """Use configured transport without sharing cookies, profiles or modal handlers."""
        options = {"headless": self.headless}
        if self.proxy:
            proxy = {"server": self.proxy}
            if self.proxy_user:
                proxy.update(username=self.proxy_user, password=self.proxy_pass)
            options["proxy"] = proxy
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(**options)
            try:
                yield ReviewedBrowser(browser)
            finally:
                await browser.close()

    async def start(self) -> None:
        """Launch Playwright Chromium with anti-detection hardening."""
        exec_path = self._resolve_executable_path()
        self.active_executable_path = exec_path

        if exec_path:
            logger.info(
                f"[browser]🌐 Launching real Google Chrome: {exec_path} (headless={self.headless})...[/browser]"
            )
        else:
            logger.info(
                f"[browser]🌐 Launching Playwright Chromium (headless={self.headless})...[/browser]"
            )

        self._playwright = await async_playwright().start()

        # Determine current Chrome version for UA consistency
        chrome_version = "131"
        if exec_path:
            try:
                result = await asyncio.to_thread(
                    subprocess.run, [exec_path, "--version"], capture_output=True,
                    text=True, timeout=5, check=True,
                )
                ver_match = result.stdout.strip()
                if ver_match:
                    import re
                    m = re.search(r"(\d+)\.0\.(\d+)\.(\d+)", ver_match)
                    if m:
                        chrome_version = m.group(1)
            except (OSError, subprocess.SubprocessError, UnicodeError):
                logger.debug("Browser version unavailable.")

        # Pick user-agent (rotate or use consistent with Chrome version)
        current_ua = _pick_ua() if self.rotate_ua else (
            f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_version}.0.0.0 Safari/537.36"
        )

        slow_mo = getattr(self.cfg.browser, "slow_mo", 150) if hasattr(self.cfg, "browser") else 150
        if not self.headless:
            slow_mo = max(slow_mo, 100)

        viewport_w = getattr(self.cfg.browser, "viewport_width", 1440) if hasattr(self.cfg, "browser") else 1440
        viewport_h = getattr(self.cfg.browser, "viewport_height", 900) if hasattr(self.cfg, "browser") else 900

        # ── Launch Args (anti-detection) ──────────────────────────
        # NOTE: --disable-blink-features=AutomationControlled is REMOVED
        # (it's a known detection signal). Use --headless=new for stealth.
        launch_args = [
            "--disable-dev-shm-usage",
            "--disable-infobars",
            "--test-type",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-breakpad",
            "--disable-component-update",
            "--disable-domain-reliability",
            "--disable-sync",
            "--ozone-platform-hint=auto",
            "--js-flags=--max-old-space-size=512",
            "--renderer-process-limit=2",
            "--disable-features=IsolateOrigins,site-per-process",
            "--disable-site-isolation-trials",
        ]

        # Use new headless mode (much harder to detect than old headless)
        if self.headless:
            launch_args.append("--headless=new")

        # Add proxy if configured
        if self.proxy:
            launch_args.append(f"--proxy-server={self.proxy}")

        if self.user_data_dir is None:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            if self.fresh_profile:
                self.user_data_dir = Path(tempfile.mkdtemp(prefix="autobot_profile_", dir=str(self.session_dir)))
                self._owns_temp_profile = True
                logger.info(f"[browser]🔒 Fresh anti-detection profile created: {self.user_data_dir.name}")
            else:
                self.user_data_dir = self.session_dir / "user_data"

        self.user_data_dir.mkdir(parents=True, exist_ok=True)

        # Clean stale locks
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_file = self.user_data_dir / lock_name
            if lock_file.exists() or lock_file.is_symlink():
                try:
                    lock_file.unlink(missing_ok=True)
                except OSError:
                    logger.debug("Could not clear a browser profile lock.")

        persistent_kwargs = {
            "user_data_dir": str(self.user_data_dir),
            "headless": self.headless,
            "slow_mo": slow_mo,
            "args": launch_args,
            "ignore_default_args": ["--enable-automation", "--no-sandbox"],
            "viewport": {"width": viewport_w, "height": viewport_h},
            "locale": "en-US",
            "timezone_id": "Asia/Kolkata",
            "user_agent": current_ua,
        }

        # Add proxy credentials if provided
        if self.proxy and self.proxy_user:
            persistent_kwargs["proxy"] = {
                "server": self.proxy,
                "username": self.proxy_user,
                "password": self.proxy_pass,
            }

        if exec_path:
            persistent_kwargs["executable_path"] = exec_path

        try:
            self._context = await self._playwright.chromium.launch_persistent_context(**persistent_kwargs)
            self._browser = self._context.browser
            self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
            logger.info(f"[browser]✅ Anti-detection profile active: {self.user_data_dir.name} (UA: {chrome_version})[/browser]")
        except (BrowserError, RuntimeError, OSError) as e:
            logger.warning(f"Could not launch persistent context ({type(e).__name__}). Falling back to standard launch.")
            launch_kwargs = {
                "headless": self.headless,
                "slow_mo": slow_mo,
                "args": launch_args,
                "ignore_default_args": ["--enable-automation", "--no-sandbox"],
            }
            if exec_path:
                launch_kwargs["executable_path"] = exec_path
            if self.proxy:
                proxy_cfg = {"server": self.proxy}
                if self.proxy_user:
                    proxy_cfg["username"] = self.proxy_user
                    proxy_cfg["password"] = self.proxy_pass
                launch_kwargs["proxy"] = proxy_cfg
            try:
                self._browser = await self._playwright.chromium.launch(**launch_kwargs)
                self._context = await self._browser.new_context(
                    viewport={"width": viewport_w, "height": viewport_h},
                    locale="en-US",
                    timezone_id="Asia/Kolkata",
                    user_agent=current_ua,
                )
            except (BrowserError, OSError, RuntimeError) as e2:
                if exec_path:
                    logger.warning(f"System browser launch failed ({type(e2).__name__}). Falling back to bundled Chromium.")
                    launch_kwargs.pop("executable_path", None)
                    self._browser = await self._playwright.chromium.launch(**launch_kwargs)
                else:
                    raise
                self._context = await self._browser.new_context(
                    viewport={"width": viewport_w, "height": viewport_h},
                    locale="en-US",
                    timezone_id="Asia/Kolkata",
                    user_agent=current_ua,
                )
            self._page = await self._context.new_page()

        # ── Inject Anti-Detection Scripts ─────────────────────────
        if self.ad_enabled:
            # Stealth evasion (webdriver removal, chrome object, plugins, etc.)
            await self._context.add_init_script(STEALTH_EVASION_SCRIPT)

            # Canvas noise (randomized per session)
            if self.canvas_noise:
                await self._context.add_init_script(_canvas_noise_script(self._session_seed))

            # WebGL noise (randomized renderer string)
            if self.webgl_noise:
                await self._context.add_init_script(_webgl_noise_script())

            logger.debug("[browser]Anti-detection scripts injected (canvas+webgl+stealth)[/browser]")

        # Inject automatic contextual sign-in & guest modal dismiss observer
        await self._context.add_init_script(POPUP_AUTO_DISMISS_SCRIPT)

        # Inject visual cursor overlay (disabled by default, opt-in)
        if os.environ.get("AUTOBOT_VISUAL_CURSOR_OVERLAY") == "1":
            try:
                await self._context.add_init_script(CURSOR_OVERLAY_SCRIPT)
            except (BrowserError, RuntimeError):
                logger.debug("Cursor overlay unavailable.")

        # Policy Gate: Block network requests to LinkedIn ONLY if strict policy mode is requested
        if os.environ.get("AUTOBOT_STRICT_POLICY") == "1":
            async def _block_prohibited_domains(route):
                req_url = route.request.url.lower()
                if "linkedin.com" in req_url or "lnkd.in" in req_url:
                    logger.error(f"[browser]HARD POLICY GATE: Blocked request to prohibited domain '{req_url}'.")
                    await route.abort("blockedbyclient")
                else:
                    await route.continue_()

            await self._context.route("**/*", _block_prohibited_domains)

        logger.info("[browser]✓ Chromium anti-detection backend initialized successfully.[/browser]")

    async def random_pause(self) -> None:
        """Sleep for a random duration within the configured anti-detection pause range."""
        lo, hi = self.random_pause_range
        delay = random.uniform(lo, hi) / 1000  # convert ms to seconds
        await asyncio.sleep(delay)
        logger.debug(f"[browser]Anti-detection pause: {delay:.1f}s[/browser]")

    async def is_healthy(self) -> bool:
        """Check if browser process and page context are alive and responsive."""
        if not self._context or not self._page:
            return False
        try:
            val = await self._page.evaluate("1 + 1")
            return val == 2
        except (BrowserError, RuntimeError):
            return False

    async def upload_file(self, page: Page, selector: str, file_path: str | Path) -> bool:
        """Upload file via Playwright set_input_files, with CDP fallback."""
        path_str = str(Path(file_path).resolve())
        try:
            await page.set_input_files(selector, path_str)
            return True
        except (BrowserError, RuntimeError, OSError) as e:
            logger.debug(f"Standard set_input_files failed ({e}); attempting CDP fallback...")
            try:
                cdp = await page.context.new_cdp_session(page)
                root = await cdp.send("DOM.getDocument")
                node = await cdp.send("DOM.querySelector", {"nodeId": root["root"]["nodeId"], "selector": selector})
                node_id = node.get("nodeId")
                if not node_id:
                    return False
                await cdp.send("DOM.setFileInputFiles", {
                    "files": [path_str],
                    "nodeId": node_id
                })
                await page.evaluate(f"""() => {{
                    const el = document.querySelector('{selector}');
                    if (el) {{
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    }}
                }}""")
                return True
            except (BrowserError, RuntimeError, OSError, KeyError) as cdp_err:
                logger.warning(f"CDP upload fallback failed: {cdp_err}")
                return False

    async def save_session_state(self, only_if_authenticated: bool = False) -> None:
        """Persist current cookies and storage state to disk."""
        if not self._context:
            return

        if only_if_authenticated and os.environ.get("AUTOBOT_STRICT_POLICY") != "1":
            try:
                cookies = await self._context.cookies()
                has_auth = any(c.get("name") == "li_at" and c.get("value") for c in cookies)
                if not has_auth:
                    logger.debug("[browser]Skipping session save: no active li_at authentication cookie present.[/browser]")
                    return
            except (BrowserError, RuntimeError, OSError):
                logger.debug("Could not verify session ownership. Skipping save.")
                return

        try:
            if os.environ.get("AUTOBOT_STRICT_POLICY") == "1":
                cookies = await self._context.cookies()
                for cookie in cookies:
                    if cookie.get("name") == "li_at" or "linkedin.com" in cookie.get("domain", "").lower():
                        await self._context.clear_cookies(name=cookie.get("name"), domain=cookie.get("domain"))

            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            await self._context.storage_state(path=str(self.session_file))
            logger.info(f"[browser]💾 Saved session state to {self.session_file}[/browser]")
        except (BrowserError, RuntimeError, OSError) as e:
            logger.debug(f"Could not save session state: {e}")

    async def close(self) -> None:
        """Gracefully release all browser resources and clean up ephemeral profile."""
        if self._context:
            try:
                await self.save_session_state(only_if_authenticated=True)
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)

        if self._page:
            try:
                await self._page.close()
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)
            self._page = None

        if self._context:
            try:
                await self._context.close()
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)
            self._context = None

        if self._browser:
            try:
                await self._browser.close()
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)
            self._browser = None

        if self._playwright:
            try:
                await self._playwright.stop()
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)
            self._playwright = None

        # Clean up ephemeral fresh profile
        if self._owns_temp_profile and self.user_data_dir and self.user_data_dir.exists():
            try:
                shutil.rmtree(self.user_data_dir, ignore_errors=True)
                logger.debug(f"[browser]Ephemeral profile cleaned: {self.user_data_dir.name}[/browser]")
            except (BrowserError, RuntimeError, OSError) as exc:
                logger.debug("Browser cleanup failed (%s)", type(exc).__name__)

        logger.info("[browser]🌐 Chromium anti-detection backend closed cleanly.[/browser]")
