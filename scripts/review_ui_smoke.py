"""Run the existing read-only UI test on an ephemeral loopback port."""

import asyncio
import os
import socket
import sys
from pathlib import Path

from aiohttp.test_utils import TestServer


async def main():
    if [name for _, name in socket.if_nameindex()] != ["lo"] or Path(
        os.environ["AUTOBOT_DB_PATH"]
    ) != Path.cwd() / "logs" / "isolated.db":
        raise SystemExit("Use scripts/isolated_review.sh ui")
    os.environ.update(
        AUTOBOT_STRICT_AUTH="0",
        AUTOBOT_DISABLE_SCHEDULER="1",
        AUTOBOT_LIVE_SEND="0",
        EMAIL_ENABLED="0",
    )
    from src.storage.db import init_db
    from src.web.server import create_app

    init_db()
    async with TestServer(create_app()) as server:
        os.environ["AUTOBOT_DASHBOARD_URL"] = str(server.make_url("/"))
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rs",
            "--tb=short",
            "tests/test_browser_ui_live.py",
        )
        return await proc.wait()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
