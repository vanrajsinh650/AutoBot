"""Operator settings and terminal access-control signals."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    origins: tuple[str, ...] = ()
    order: tuple[str, ...] = ("html", "job_feed")
    rate: int = 6
    timeout_ms: int = 10000
    retries: int = 1
    concurrency: int = 2
    failure_limit: int = 3
    cooldown: int = 60
    cookie_dir: Path = Path("data/session/authorized-fetch")
    cookie_names: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.order or set(self.order) - {"html", "job_feed"}:
            raise ValueError("invalid strategy")
        if min(self.rate, self.timeout_ms, self.failure_limit, self.cooldown) < 1:
            raise ValueError("invalid positive limit")
        if not 0 <= self.retries <= 5 or not 1 <= self.concurrency <= 16:
            raise ValueError("invalid retry or concurrency limit")

    @classmethod
    def from_env(cls):
        def items(key, default=""):
            return tuple(
                x.strip() for x in os.getenv(key, default).split(",") if x.strip()
            )

        strategy = os.getenv("CAPTCHA_STRATEGY", "auto")
        return cls(
            origins=items("SCRAPING_ORIGINS"),
            order=items("SCRAPING_ORDER", "html,job_feed")
            if strategy == "auto"
            else (strategy,),
            rate=int(os.getenv("RATE_LIMIT_PER_MIN", "6")),
            timeout_ms=int(os.getenv("TIMEOUT_MS", "10000")),
            retries=int(os.getenv("MAX_RETRIES", "1")),
            concurrency=int(os.getenv("SCRAPING_CONCURRENCY", "2")),
            failure_limit=int(os.getenv("SCRAPING_FAILURE_LIMIT", "3")),
            cooldown=int(os.getenv("SCRAPING_COOLDOWN_SECONDS", "60")),
            cookie_dir=Path(
                os.getenv("COOKIE_STORE_PATH", "data/session/authorized-fetch")
            ),
            cookie_names=items("SCRAPING_SESSION_COOKIES"),
        )


def detect_challenge(status, headers, html):
    body = html.lower()
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return "cloudflare"
    for kind, markers in (
        ("turnstile", ("cf-turnstile", "challenges.cloudflare.com/turnstile")),
        ("recaptcha", ("g-recaptcha", "/recaptcha/")),
        ("geetest", ("geetest",)),
        ("cloudflare", ("cf-chl-", "/cdn-cgi/challenge-platform", "_cf_chl_opt")),
    ):
        if any(marker in body for marker in markers):
            return kind
    return {401: "authentication_required", 403: "forbidden", 429: "rate_limited"}.get(
        status
    )
