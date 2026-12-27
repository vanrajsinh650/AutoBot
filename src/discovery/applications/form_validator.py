"""
Strict application-form validation rules:
- Rejects generic career homepages (BOARD_ONLY)
- Rejects third-party job aggregators
- Rejects mismatched job IDs
- Enforces strict publication gating
"""

import re
from urllib.parse import parse_qs, urlparse

from src.discovery.verification.employer_verification import is_aggregator_url, verify_employer_ownership

PUBLISHABLE_STRICT_STATES = {"FORM_VERIFIED", "FORM_EMBEDDED"}
SEPARATE_AUTH_STATES = {"AUTH_REQUIRED", "SESSION_REQUIRED"}
HIDDEN_STATES = {"JOB_PAGE_ONLY", "BOARD_ONLY", "EXPIRED", "BLOCKED", "UNVERIFIED", "EMAIL_ONLY"}

GENERIC_CAREER_PATHS = {
    "",
    "/",
    "/careers",
    "/jobs",
    "/vacancies",
    "/career",
    "/work-with-us",
    "/join-us",
    "/recruitment",
    "/open-positions",
    "/karriere",
    "/emploi",
    "/trabaja-con-nosotros",
}


def is_generic_career_homepage(url: str) -> bool:
    """Return True if URL points to a generic company careers homepage or bare ATS board root."""
    if not url:
        return True
    parsed = urlparse(url.strip())
    qs = parse_qs(parsed.query)
    if any(k in qs for k in ("gh_jid", "jobId", "job_id", "ashby_jid", "postingId", "requisitionId", "rid", "jk")):
        return False
    path = (parsed.path or "/").rstrip("/").lower() or "/"
    if path in GENERIC_CAREER_PATHS:
        return True
    # Bare ATS tenant root like https://boards.greenhouse.io/acme or https://jobs.lever.co/acme
    host = (parsed.hostname or "").lower()
    segments = [p for p in path.split("/") if p]
    if host in ("boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "apply.workable.com", "jobs.smartrecruiters.com"):
        if len(segments) <= 1 and not parsed.query:
            return True
    if host.endswith(".bamboohr.com") and path in ("/careers", "/careers/"):
        return True
    if host.endswith(".pinpointhq.com") and path in ("/", "/postings.json"):
        return True
    return False


def extract_url_job_ids(url: str) -> set[str]:
    """Extract plausible numeric or UUID/slug job IDs present in a URL path or query."""
    parsed = urlparse(str(url or ""))
    ids: set[str] = set()
    qs = parse_qs(parsed.query)
    for key in ("jobId", "job_id", "gh_jid", "postingId", "requisitionId", "rid", "id", "jk"):
        for v in qs.get(key, []):
            if v:
                ids.add(v.strip())
    for seg in parsed.path.split("/"):
        s = seg.strip()
        if re.fullmatch(r"\d{4,}", s) or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f\-]{12,}", s, re.I):
            ids.add(s.lower())
    return ids


def validate_resolved_form(
    *,
    form_url: str,
    proposed_status: str,
    expected_company_name: str = "",
    expected_company_domain: str = "",
    expected_job_id: str = "",
    extra_valid_job_ids: tuple[str, ...] = (),
) -> tuple[str, bool, bool, str]:
    """
    Validate a resolved application form candidate.
    Returns (final_status, employer_verified, job_id_verified, reason).
    """
    if not form_url:
        return "UNVERIFIED", False, False, "missing_form_url"

    if form_url.lower().startswith("mailto:"):
        return "EMAIL_ONLY", True, False, "email_only_application"

    if is_aggregator_url(form_url):
        return "JOB_PAGE_ONLY", False, False, "aggregator_url_rejected"

    if is_generic_career_homepage(form_url):
        return "BOARD_ONLY", False, False, "generic_career_homepage_rejected"

    emp_ok = verify_employer_ownership(
        form_url,
        expected_company_name=expected_company_name,
        expected_company_domain=expected_company_domain,
    )
    if not emp_ok:
        return "UNVERIFIED", False, False, "employer_mismatch"

    job_id_ok = True
    if expected_job_id:
        found_ids = extract_url_job_ids(form_url)
        valid_candidates = {str(expected_job_id).strip().lower()} | {str(x).strip().lower() for x in extra_valid_job_ids if x}
        # Also allow Pinpoint UUID URLs when expected_job_id is Pinpoint's numeric internal ID
        is_pinpoint_uuid_app = "/postings/" in form_url.lower() and "/applications/new" in form_url.lower() and any(
            re.fullmatch(r"[0-9a-f]{8}-[0-9a-f\-]{12,}", fid, re.I) for fid in found_ids
        )
        if not is_pinpoint_uuid_app and found_ids and not any(vc in {i.lower() for i in found_ids} or vc in form_url.lower() for vc in valid_candidates):
            return "UNVERIFIED", emp_ok, False, f"mismatched_job_id:{expected_job_id}"
        job_id_ok = is_pinpoint_uuid_app or any(vc in {i.lower() for i in found_ids} or vc in form_url.lower() for vc in valid_candidates) or (not found_ids)

    return proposed_status, emp_ok, job_id_ok, "validated"
