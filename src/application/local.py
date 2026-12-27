"""Opt in to the signed-in dashboard and reviewed worker on one private machine."""

import argparse
import asyncio
import os
import shutil
import sys
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv

from src.application.worker import work_once
from src.browser.backends.chromium_backend import ChromiumBackend
from src.notifications.email_service import EmailConfig
from src.web.server import create_app


async def serve(port, check=False):
    if os.getenv("AUTOBOT_STORAGE_BACKEND", "sqlite") != "sqlite":
        raise SystemExit(
            "Reviewed applications require SQLite. Use the staging command for PostgreSQL drafts."
        )
    origin = f"http://127.0.0.1:{port}"
    os.environ.update(
        AUTOBOT_STRICT_AUTH="1", AUTOBOT_REVIEWED_APPLY="1", AUTOBOT_DESKTOP_CODES="1"
    )
    if os.environ.get("AUTOBOT_GMAIL_ORIGIN", "").rstrip("/") not in ("", origin):
        print(
            f"Gmail disabled for this address. Set AUTOBOT_GMAIL_ORIGIN={origin} to use it."
        )
    backend = ChromiumBackend(headless=os.getenv("AUTOBOT_HEADFUL") != "1")
    async with backend.reviewed_browser() as browser:
        if check:
            print("Chromium launch passed. No application queue opened.")
            doc = shutil.which("antiword") or shutil.which(
                str(Path(sys.prefix) / "bin" / "antiword")
            )
            print("Legacy Word reader", "installed" if doc else "missing")
            smtp = EmailConfig.from_env()
            print(
                "SMTP receipts",
                "disabled"
                if not smtp.enabled
                else "configured, delivery untested"
                if smtp.is_configured
                else "enabled, configuration incomplete",
            )
            imap = [
                bool(os.getenv(key))
                for key in (
                    "AUTOBOT_IMAP_USER_ID",
                    "AUTOBOT_IMAP_EMAIL",
                    "AUTOBOT_IMAP_APP_PASSWORD",
                    "AUTOBOT_IMAP_SENDER",
                )
            ]
            print(
                "Application IMAP",
                "settings present, access untested"
                if all(imap)
                else "configuration incomplete"
                if any(imap)
                else "disabled",
            )
            configured = bool(
                os.getenv("GOOGLE_CLIENT_ID")
                and os.getenv("GOOGLE_CLIENT_SECRET")
                and os.getenv("AUTOBOT_GMAIL_ORIGIN", "").rstrip("/") == origin
            )
            print(
                "Gmail settings",
                "present, authorization untested"
                if configured
                else "optional, disabled",
            )
            return
        runner = web.AppRunner(create_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            print(
                f"AutoBot is listening on {origin}. Processing authorized applications.",
                flush=True,
            )
            while browser.is_connected():
                if not await work_once(browser):
                    await asyncio.sleep(2)
            raise SystemExit(
                "Browser disconnected. Restart the local worker and check pending applications."
            )
        finally:
            await runner.cleanup()


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check local prerequisites without processing applications",
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Show the employer browser for manual verification on this desktop",
    )
    options = parser.parse_args()
    if not 1 <= options.port <= 65535:
        parser.error("Choose a port between 1 and 65535")
    if options.headful:
        os.environ["AUTOBOT_HEADFUL"] = "1"
    try:
        asyncio.run(serve(options.port, options.check))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
