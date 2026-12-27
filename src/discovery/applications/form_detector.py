"""
Deterministic HTML & Embedded ATS Application Form Detector.
Inspects HTML for embedded ATS widgets, candidate application <form> tags,
direct apply links, mailto-only applications, login walls, and closed-job notices.
Never submits any form.
"""

from dataclasses import dataclass
import json
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from src.discovery.verification.job_status import (
    is_auth_required_content,
    is_challenge_content,
    is_closed_content,
)

EMBEDDED_ATS_RE = re.compile(
    r"(boards\.greenhouse\.io/embed|grnhse_app|jobs\.lever\.co/.*/apply|jobs\.ashbyhq\.com/|"
    r"apply\.workable\.com/|applytojob\.com/apply)",
    re.IGNORECASE,
)

CANDIDATE_FIELD_RE = re.compile(r"(resume|cv|cover.?letter|first.?name|last.?name|email|linkedin)", re.IGNORECASE)
APPLY_CTA_RE = re.compile(r"\b(apply(\s+now|\s+for\s+this\s+(job|role|position))?|submit\s+application)\b", re.IGNORECASE)


@dataclass(frozen=True)
class FormDetectionResult:
    status: str  # FORM_VERIFIED, FORM_EMBEDDED, AUTH_REQUIRED, EXPIRED, BLOCKED, EMAIL_ONLY, JOB_PAGE_ONLY
    form_kind: str
    discovered_apply_url: str = ""
    evidence: str = ""


def detect_form_in_html(html: str, page_url: str = "") -> FormDetectionResult:
    """Analyze HTML content of a job posting or application page without interacting/submitting."""
    if not html:
        return FormDetectionResult(status="UNVERIFIED", form_kind="none", evidence="empty_html")

    if is_challenge_content(html):
        return FormDetectionResult(status="BLOCKED", form_kind="challenge", evidence="anti_bot_challenge")

    if is_closed_content(html):
        return FormDetectionResult(status="EXPIRED", form_kind="closed", evidence="closed_vacancy_text")

    if is_auth_required_content(html):
        return FormDetectionResult(status="AUTH_REQUIRED", form_kind="auth_wall", evidence="login_required")

    soup = BeautifulSoup(html, "html.parser")

    # 1. Check embedded ATS iframes or embed containers (ignore static .js CDN bundles)
    for tag in soup.find_all(["iframe", "script", "div"]):
        src = str(tag.get("src") or tag.get("data-src") or "").strip()
        tag_id = str(tag.get("id") or "").strip()
        if src and tag.name == "script" and src.lower().split("?")[0].endswith(".js") and "embed" not in src.lower():
            src = ""
        if src and EMBEDDED_ATS_RE.search(src):
            apply_target = page_url if tag.name == "script" else (urljoin(page_url, src) if page_url else src)
            return FormDetectionResult(
                status="FORM_EMBEDDED",
                form_kind="embedded_script" if tag.name == "script" else "embedded_iframe",
                discovered_apply_url=apply_target,
                evidence=f"embedded_ats:{src[:120]}",
            )
        if tag_id == "grnhse_app" or "application_form" in tag_id.lower():
            return FormDetectionResult(
                status="FORM_EMBEDDED",
                form_kind="embedded_div",
                discovered_apply_url=page_url,
                evidence=f"embedded_container:{tag_id}",
            )

    # 2. Check native <form> with candidate application fields (never submit)
    for form in soup.find_all("form"):
        form_id = (form.get("id") or "") + " " + (form.get("class") and " ".join(form.get("class")) or "")
        inputs = form.find_all(["input", "textarea", "select"])
        field_hints = " ".join(
            f"{el.get('name', '')} {el.get('id', '')} {el.get('placeholder', '')} {el.get('type', '')}"
            for el in inputs
        )
        if form.find("input", {"type": "file"}) or CANDIDATE_FIELD_RE.search(field_hints) or "apply" in form_id.lower():
            return FormDetectionResult(
                status="FORM_EMBEDDED",
                form_kind="native_html_form",
                discovered_apply_url=page_url,
                evidence="candidate_form_fields_detected",
            )

    # 3. Check explicit Apply button/link pointing to a specific job application URL
    for link in soup.find_all("a", href=True):
        href = str(link["href"]).strip()
        text = link.get_text(" ", strip=True)
        if href.lower().startswith("mailto:"):
            if APPLY_CTA_RE.search(text) or "apply" in href.lower() or "careers" in href.lower():
                return FormDetectionResult(
                    status="EMAIL_ONLY",
                    form_kind="mailto",
                    discovered_apply_url=href,
                    evidence="mailto_apply_link",
                )
        if APPLY_CTA_RE.search(text) or "/apply" in href.lower() or "/applications/new" in href.lower():
            resolved = urljoin(page_url, href) if page_url else href
            return FormDetectionResult(
                status="FORM_VERIFIED",
                form_kind="apply_link",
                discovered_apply_url=resolved,
                evidence=f"apply_cta:{text[:60]}",
            )

    # 4. Check JSON-LD schema.org/JobPosting presence (job details page confirmed, form not yet located)
    for script in soup.find_all("script", {"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "{}")
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if isinstance(obj, dict) and str(obj.get("@type", "")).lower() == "jobposting":
                    return FormDetectionResult(
                        status="JOB_PAGE_ONLY",
                        form_kind="schema_org_jobposting",
                        discovered_apply_url="",
                        evidence="schema_org_jobposting_without_form",
                    )
        except Exception:
            continue

    return FormDetectionResult(status="JOB_PAGE_ONLY", form_kind="none", evidence="no_application_form_found")
