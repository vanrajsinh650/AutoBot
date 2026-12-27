"""
Authoritative job status classification.
Strictly distinguishes transient provider outages (429/403/5xx) from confirmed closed vacancies.
"""

import re

CLOSED_PATTERNS = (
    r"no longer accepting applications",
    r"this job has expired",
    r"this position has been filled",
    r"this role is no longer open",
    r"position closed",
    r"job posting not found",
    r"sorry,\s+this job is closed",
    r"the job you are looking for is no longer open",
    r"requisition has been closed",
)
_CLOSED_RE = re.compile("|".join(CLOSED_PATTERNS), re.IGNORECASE)

AUTH_PATTERNS = (
    r"sign in to apply",
    r"log in to apply",
    r"create an account to apply",
    r"login required",
    r"workday\s+sign\s+in",
)
_AUTH_RE = re.compile("|".join(AUTH_PATTERNS), re.IGNORECASE)

CHALLENGE_PATTERNS = (
    r"cf-turnstile",
    r"g-recaptcha",
    r"hcaptcha",
    r"verify you are human",
    r"attention required! \| cloudflare",
)
_CHALLENGE_RE = re.compile("|".join(CHALLENGE_PATTERNS), re.IGNORECASE)


INTERSTITIAL_CHALLENGE_RE = re.compile(
    r"(attention required!\s*\|\s*cloudflare|just a moment\.\.\.|checking your browser before accessing|verify you are human)",
    re.IGNORECASE,
)


def is_closed_content(html_or_text: str) -> bool:
    """Return True only when explicit closed-vacancy phrasing appears."""
    return bool(html_or_text and _CLOSED_RE.search(html_or_text))


def is_auth_required_content(html_or_text: str) -> bool:
    return bool(html_or_text and _AUTH_RE.search(html_or_text))


def is_challenge_content(html_or_text: str) -> bool:
    if not html_or_text:
        return False
    lower = html_or_text.lower()
    if "<form" in lower and not INTERSTITIAL_CHALLENGE_RE.search(html_or_text):
        return False
    # If page contains real job posting/apply markup alongside an embedded captcha widget, do not treat as blocked
    if ("jobposting" in lower or "lever" in lower or "ashby" in lower or "greenhouse" in lower) and not INTERSTITIAL_CHALLENGE_RE.search(html_or_text):
        return False
    return bool(_CHALLENGE_RE.search(html_or_text))


def classify_http_status(status_code: int, body_text: str = "") -> str:
    """
    Map HTTP status + content to a safe verification status.
    HTTP 429, 403, and 5xx NEVER mark a job EXPIRED (returns BLOCKED or UNVERIFIED).
    """
    if status_code in (429, 403):
        return "BLOCKED"
    if status_code >= 500 or status_code == 0:
        return "UNVERIFIED"
    if status_code in (404, 410):
        return "EXPIRED"
    if is_challenge_content(body_text):
        return "BLOCKED"
    if is_closed_content(body_text):
        return "EXPIRED"
    return "ACTIVE"
