"""Shared, restart-safe origin embargoes for public reads."""

import math
import time
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from src.storage.db import get_db_connection

# Scheduler sets these in its own task. Direct adapter callers retain the default DB.
request_count = ContextVar("board_requests", default=0)
storage = ContextVar("board_storage", default=None)


def retry_seconds(header, now=None):
    if not isinstance(header, str) or not header.strip():
        return None
    value = header.strip()
    if value.isdecimal() and len(value) <= 12:
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo:
            return max(
                0, math.ceil(when.timestamp() - (time.time() if now is None else now))
            )
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def cooling(url):
    with get_db_connection(storage.get()) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM origin_cooldown WHERE origin=? AND until_ts>unixepoch()",
                (urlsplit(url).netloc.lower(),),
            ).fetchone()
        )


def defer(url, header, default=None):
    delay = retry_seconds(header)
    if delay is None:
        delay = default
    if delay is None:
        return False
    with get_db_connection(storage.get()) as db:
        db.execute(
            """INSERT INTO origin_cooldown VALUES(?,?)
            ON CONFLICT(origin) DO UPDATE SET until_ts=max(until_ts,excluded.until_ts)""",
            (urlsplit(url).netloc.lower(), math.ceil(time.time() + delay)),
        )
    return True
