"""Short-lived Greenhouse application verification for the private desktop worker."""

import asyncio
import imaplib
import os
import re
import ssl
import time
from contextlib import contextmanager
from datetime import UTC
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from uuid import uuid4

from src.storage.db import get_db_connection

CODE = re.compile(r"[A-Za-z0-9]{8}")
WAIT_SECONDS = 180
# The desktop API and worker share one event loop. Never persist codes to SQLite.
_pending = {}


@contextmanager
def pending_code(uid, key):
    token = uuid4().hex
    future = asyncio.get_running_loop().create_future()
    _pending[uid, key] = (token, time.monotonic() + WAIT_SECONDS, future)
    try:
        yield future
    finally:
        _pending.pop((uid, key), None)
        future.cancel()


def challenge(uid, key):
    item = _pending.get((uid, key))
    if item and item[1] > time.monotonic() and not item[2].done():
        return item[0]
    return None


def accept_code(uid, key, token, code):
    if not all(isinstance(x, str) for x in (key, token, code)) or not CODE.fullmatch(
        code
    ):
        raise ValueError(
            "Enter the eight letters or digits from the application email."
        )
    if challenge(uid, key) != token:
        return False
    _pending[uid, key][2].set_result(code)
    return True


def imap_account(task, job):
    """Bind optional Gmail access to one local account and its reviewed address."""
    if os.getenv("AUTOBOT_IMAP_USER_ID") != str(task["user_id"]):
        return None
    address = os.getenv("AUTOBOT_IMAP_EMAIL", "").strip().casefold()
    password = os.getenv("AUTOBOT_IMAP_APP_PASSWORD", "")
    sender = os.getenv("AUTOBOT_IMAP_SENDER", "").strip().casefold()
    if (
        not address
        or not password
        or (job["email"] or "").strip().casefold() != address
        or not re.fullmatch(
            r"[a-z0-9._+-]+@(?:[a-z0-9-]+\.)*greenhouse(?:-mail)?\.io", sender
        )
    ):
        return None
    with get_db_connection() as db:
        row = db.execute(
            "SELECT email FROM users WHERE id=? AND is_active=1", (task["user_id"],)
        ).fetchone()
    if row and row[0].strip().casefold() == address:
        return address, password, sender
    return None


def application_code(raw, address, sender, job, since):
    """Only fresh, unambiguous application-specific plain text is eligible."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    for header, expected in (("From", sender), ("To", address)):
        if len(message.get_all(header, [])) != 1:
            return None
        if [a.addr_spec.casefold() for a in message[header].addresses] != [expected]:
            return None
    # Gmail prepends its authentication verdict. Never trust From alone.
    verdicts = message.get_all("Authentication-Results", [])
    domain = re.escape(sender.rsplit("@", 1)[-1])
    if not verdicts or not re.search(
        rf"^mx\.google\.com;.*?\bdmarc=pass\b[^;]*\bheader\.from={domain}(?:[;\s]|$)",
        str(verdicts[0]),
        re.IGNORECASE | re.DOTALL,
    ):
        return None
    if not message.get("Date"):
        return None
    date = parsedate_to_datetime(str(message["Date"]))
    if date.tzinfo is None and str(message["Date"]).endswith("-0000"):
        date = date.replace(tzinfo=UTC)
    if not date.tzinfo or not since - 5 <= date.timestamp() <= time.time() + 5:
        return None
    part = message.get_body(preferencelist=("plain",))
    if not part or part.get_content_type() != "text/plain":
        return None
    text = str(message["Subject"]) + "\n" + part.get_content()
    if (
        re.search(
            r"sign[ -]?in|log[ -]?in|password|account recovery", text, re.IGNORECASE
        )
        or not re.search(r"\bapplication\b", text, re.IGNORECASE)
        or not all(
            x and x.casefold() in text.casefold()
            for x in (job["title"], job["company"])
        )
    ):
        return None
    codes = re.findall(
        r"(?i:\b(?:verification|security) code(?: is)?[\s:]+)([A-Za-z0-9]{8})\b", text
    )
    return codes[0] if len(codes) == 1 else None


def poll_inbox(account, job, since):
    address, password, sender = account
    with imaplib.IMAP4_SSL(
        "imap.gmail.com", ssl_context=ssl.create_default_context(), timeout=8
    ) as client:
        client.login(address, password)
        status, _ = client.select("INBOX", readonly=True)
        if status != "OK":
            return None
        status, ids = client.uid(
            "search",
            None,
            "SINCE",
            imaplib.Time2Internaldate(since - 86400)[1:12].strip(),
            "FROM",
            f'"{sender}"',
            "SMALLER",
            "131072",
        )
        if status != "OK" or not ids or not ids[0]:
            return None
        matches = []
        for uid in ids[0].split()[-5:]:
            status, parts = client.uid(
                "fetch", uid, "(INTERNALDATE BODY.PEEK[]<0.131072>)"
            )
            if status != "OK":
                continue
            for part in parts:
                if not isinstance(part, tuple):
                    continue
                received = imaplib.Internaldate2tuple(part[0])
                if not received or time.mktime(received) < since - 5:
                    continue
                code = application_code(part[1], address, sender, job, since)
                if code:
                    matches.append(code)
        return matches[0] if len(matches) == 1 else None


async def watch_inbox(account, job, since, future):
    while not future.done():
        try:
            code = await asyncio.to_thread(poll_inbox, account, job, since)
        except (OSError, ValueError, TypeError, LookupError, imaplib.IMAP4.error):
            # An unavailable mailbox leaves manual entry available. Do not log mail.
            return
        if code and not future.done():
            future.set_result(code)
            return
        await asyncio.sleep(12)
