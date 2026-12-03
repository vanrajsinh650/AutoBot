"""Sequential content negotiation for authorized HTTPS origins."""

import html as markup
import json
import logging
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Protocol

import httpx
from protego import Protego

from .policy import Settings, detect_challenge
from .store import origin_state

AGENT = "AutoBotFetcher"
LIMIT = 2 * 1024 * 1024
log = logging.getLogger("autobot.scraping")


# Dependency debug logs can include complete URLs or response headers. Filter only
# records emitted by the current fetch, including in multithreaded applications.
_in_fetch = ContextVar("autobot_authorized_fetch", default=False)


def _outside_fetch(record):
    return not _in_fetch.get()


for _logger in (
    "httpx",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.connection",
    "httpcore.proxy",
    "protego._protego",
    "protego._ruleset",
):
    logging.getLogger(_logger).addFilter(_outside_fetch)


@dataclass
class Result:
    html: str = ""
    cookies: dict = field(default_factory=dict)
    status: int = 0
    strategyUsed: str = "policy"
    error: str | None = None


class CaptchaStrategy(Protocol):
    def fetch(self, url: str, options: dict | None = None) -> Result: ...


class _HtmlRepresentation:
    name = "html"
    accept = "text/html"

    def render(self, response):
        if "json" in response.headers.get("content-type", ""):
            return None
        return response.text


class _JobFeedRepresentation:
    name = "job_feed"
    accept = "application/json"

    def render(self, response):
        try:
            data = response.json()
        except (ValueError, RecursionError):
            return None
        if isinstance(data, (dict, list)):
            return (
                "<pre>" + markup.escape(json.dumps(data, ensure_ascii=False)) + "</pre>"
            )
        return None


def retry_seconds(value, default):
    try:
        return max(default, int(value))
    except (TypeError, ValueError):
        try:
            return max(default, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return default


class AutoStrategy:
    def __init__(self, settings: Settings, transport=None):
        self.cfg = settings
        self.transport = transport
        self.slots = threading.BoundedSemaphore(settings.concurrency)
        self.adapters = {
            a.name: a for a in (_HtmlRepresentation(), _JobFeedRepresentation())
        }

    def fetch(self, url: str, options: dict | None = None) -> Result:
        request_id = uuid.uuid4().hex
        token = _in_fetch.set(True)
        try:
            target = httpx.URL(url)
            origin = str(target.copy_with(path="/", query=None, fragment=None)).rstrip(
                "/"
            )
            if (
                target.scheme != "https"
                or target.userinfo
                or origin not in self.cfg.origins
            ):
                result = Result(error="unauthorized_origin")
            elif not self.slots.acquire(blocking=False):
                result = Result(error="busy")
            else:
                try:
                    with origin_state(self.cfg.cookie_dir, origin) as state:
                        result = self._fetch(
                            target, state, (options or {}).get("strategy", "auto")
                        )
                finally:
                    self.slots.release()
        except BlockingIOError:
            result = Result(error="busy")
        except httpx.InvalidURL:
            result = Result(error="invalid_url")
        except (OSError, ValueError):
            result = Result(error="invalid_local_state")
        finally:
            _in_fetch.reset(token)
        log.info(
            json.dumps(
                {
                    "request_id": request_id,
                    "status": result.status,
                    "strategy": result.strategyUsed,
                    "error": result.error,
                }
            )
        )
        return result

    def _get(self, client, url, accept, state, delay):
        interval = max(60 / self.cfg.rate, delay)
        wait = (
            state.values.get("last", 0)
            + max(interval, state.values.get("delay", 0))
            - time.time()
        )
        if wait > self.cfg.timeout_ms / 1000:
            return None, "rate_wait"
        if wait > 0:
            time.sleep(wait)
        state.update(last=time.time(), delay=delay)
        client.cookies.clear()
        client.cookies.update(httpx.Cookies(state.jar))
        try:
            with client.stream("GET", url, headers={"Accept": accept}) as res:
                if (
                    res.headers.get("content-encoding", "identity").lower()
                    != "identity"
                ):
                    return res, "unsupported_encoding"
                body = bytearray()
                end = time.monotonic() + self.cfg.timeout_ms / 1000
                for chunk in res.iter_bytes(chunk_size=65536):
                    if time.monotonic() > end:
                        return res, "timeout"
                    if len(body) + len(chunk) > LIMIT:
                        return res, "response_too_large"
                    body.extend(chunk)
                return httpx.Response(
                    res.status_code,
                    headers=res.headers,
                    request=res.request,
                    content=bytes(body),
                ), None
        except httpx.RequestError:
            return None, "transport_error"

    def _request(self, client, url, accept, state, delay, strategy):
        for attempt in range(self.cfg.retries + 1):
            response, error = self._get(client, url, accept, state, delay)
            status = response.status_code if response is not None else 0
            headers = response.headers if response is not None else {}
            challenge = detect_challenge(
                status,
                headers,
                response.text if response is not None and not error else "",
            )
            if status == 429 or "retry-after" in headers:
                seconds = retry_seconds(headers.get("retry-after"), self.cfg.cooldown)
                state.update(until=time.time() + seconds)
                return None, Result(
                    status=status,
                    strategyUsed=strategy,
                    error=challenge or "retry_later",
                )
            if challenge:
                return None, Result(
                    status=status, strategyUsed=strategy, error=challenge
                )
            if error not in (None, "transport_error"):
                break
            if error != "transport_error" and status not in (502, 503, 504):
                break
            failures = state.values.get("failures", 0) + 1
            state.update(failures=failures)
            if failures >= self.cfg.failure_limit:
                state.update(until=time.time() + self.cfg.cooldown, failures=0)
                break
            if attempt == self.cfg.retries:
                break
        if error or 300 <= status < 400 or status >= 500:
            return None, Result(
                status=status, strategyUsed=strategy, error=error or "http_error"
            )
        return response, None

    def _fetch(self, target, state, selection):
        order = self.cfg.order if selection == "auto" else (selection,)
        if any(name not in self.cfg.order for name in order):
            return Result(error="invalid_strategy")
        if state.values.get("until", 0) > time.time():
            return Result(error="circuit_open")
        with httpx.Client(
            transport=self.transport,
            trust_env=False,
            timeout=self.cfg.timeout_ms / 1000,
            headers={"User-Agent": AGENT, "Accept-Encoding": "identity"},
        ) as client:
            robots, failure = self._request(
                client,
                target.copy_with(path="/robots.txt", query=None, fragment=None),
                "text/plain",
                state,
                0,
                "policy",
            )
            if failure:
                return failure
            delay = 0
            if robots.status_code == 200:
                if "<html" in robots.text.lower() or "<!doctype" in robots.text.lower():
                    return Result(status=200, error="robots_unavailable")
                rules = Protego.parse(robots.text)
                if not rules.can_fetch(str(target), AGENT):
                    return Result(status=200, error="robots_denied")
                rate = rules.request_rate(AGENT)
                delay = max(
                    rules.crawl_delay(AGENT) or 0,
                    rate.seconds / rate.requests if rate and rate.requests else 0,
                )
            elif robots.status_code not in (404, 410):
                return Result(status=robots.status_code, error="robots_unavailable")
            state.load_cookies(self.cfg.cookie_names, target.host)
            for name in order:
                adapter = self.adapters[name]
                response, failure = self._request(
                    client, target, adapter.accept, state, delay, name
                )
                if failure:
                    return failure
                status = response.status_code
                if status == 406:
                    continue
                if not 200 <= status < 300:
                    return Result(status=status, strategyUsed=name, error="http_error")
                content = adapter.render(response)
                if content is not None:
                    httpx.Cookies(state.jar).extract_cookies(response)
                    state.filter_cookies(self.cfg.cookie_names, target.host)
                    state.save_cookies()
                    state.update(failures=0)
                    scoped = httpx.Request("GET", target)
                    httpx.Cookies(state.jar).set_cookie_header(scoped)
                    names = {c.name for c in state.jar}
                    cookies = {
                        k: v
                        for pair in scoped.headers.get("cookie", "").split("; ")
                        for k, _, v in [pair.partition("=")]
                        if k in names
                    }
                    return Result(content, cookies, status, name)
            return Result(
                status=status, strategyUsed=name, error="unsupported_representation"
            )


class HtmlStrategy(AutoStrategy):
    def fetch(self, url: str, options: dict | None = None) -> Result:
        return super().fetch(url, {"strategy": "html"})


class JobScraperStrategy(AutoStrategy):
    def fetch(self, url: str, options: dict | None = None) -> Result:
        return super().fetch(url, {"strategy": "job_feed"})
