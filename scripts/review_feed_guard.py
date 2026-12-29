"""Pytest guard for the three opt-in read-only public ATS checks."""

from urllib.parse import urlsplit

import aiohttp

_original = aiohttp.ClientSession._request
PUBLIC = {"boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com"}


async def _guarded(self, method, url, **kwargs):
    target = urlsplit(url)
    if method != "GET" or target.scheme != "https" or target.netloc not in PUBLIC:
        raise RuntimeError("Only supported public ATS reads allowed")
    kwargs["allow_redirects"] = False
    return await _original(self, method, url, **kwargs)


def pytest_sessionstart(session):
    aiohttp.ClientSession._request = _guarded


def pytest_sessionfinish(session):
    aiohttp.ClientSession._request = _original
