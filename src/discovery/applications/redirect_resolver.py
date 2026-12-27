"""
SSRF-safe HTTP redirect resolver and LinkedIn/aggregator link decoder.
"""

from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin

import aiohttp

from src.browser.linkedin_apply_extractor import decode_linkedin_apply_url
from src.discovery.security import SSRFValidationError
from src.discovery.verification.link_security import validate_public_http_url


@dataclass(frozen=True)
class RedirectResolution:
    final_url: str
    hops: tuple[str, ...]
    http_status: int
    blocked_reason: str = ""


async def resolve_redirects_safely(
    start_url: str,
    *,
    session: Optional[aiohttp.ClientSession] = None,
    max_hops: int = 5,
    fetch_html: bool = False,
) -> tuple[RedirectResolution, str]:
    """
    Validate start_url and follow redirects hop-by-hop with SSRF checks on every target.
    Returns (RedirectResolution, html_body_if_fetched).
    """
    decoded = decode_linkedin_apply_url(start_url) or start_url
    try:
        current = validate_public_http_url(decoded, allow_http=True)
    except SSRFValidationError as exc:
        return RedirectResolution(final_url=decoded, hops=(), http_status=0, blocked_reason=str(exc)), ""

    close_session = session is None
    if session is None:
        session = aiohttp.ClientSession()

    hops: list[str] = [current]
    status = 0
    body = ""
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
    headers = {"User-Agent": "AutoBot/2.4 (+https://github.com/autobot-platform)"}

    try:
        for _ in range(max_hops):
            async with session.get(current, headers=headers, timeout=timeout, allow_redirects=False) as resp:
                status = resp.status
                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location") or resp.headers.get("location") or ""
                    if not loc:
                        break
                    next_url = urljoin(current, loc)
                    next_decoded = decode_linkedin_apply_url(next_url) or next_url
                    try:
                        current = validate_public_http_url(next_decoded, allow_http=True)
                    except SSRFValidationError as exc:
                        return (
                            RedirectResolution(
                                final_url=next_decoded,
                                hops=tuple(hops),
                                http_status=status,
                                blocked_reason=str(exc),
                            ),
                            "",
                        )
                    hops.append(current)
                    continue
                if fetch_html and status == 200:
                    if hasattr(resp, "text") and callable(resp.text):
                        try:
                            text_val = await resp.text(errors="replace")
                            if isinstance(text_val, str):
                                body = text_val[: 2 * 1024 * 1024]
                        except TypeError:
                            text_val = await resp.text()
                            if isinstance(text_val, str):
                                body = text_val[: 2 * 1024 * 1024]
                    if not body and hasattr(resp, "read"):
                        raw = await resp.read()
                        if isinstance(raw, (bytes, bytearray)):
                            body = raw[: 2 * 1024 * 1024].decode("utf-8", errors="replace")
                break
    except SSRFValidationError as exc:
        return RedirectResolution(final_url=current, hops=tuple(hops), http_status=status, blocked_reason=str(exc)), ""
    except Exception as exc:
        return RedirectResolution(final_url=current, hops=tuple(hops), http_status=status, blocked_reason=str(exc)), ""
    finally:
        if close_session and not session.closed:
            await session.close()

    return RedirectResolution(final_url=current, hops=tuple(hops), http_status=status), body
