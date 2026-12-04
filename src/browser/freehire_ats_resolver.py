"""
FreeHire + PushCV Open-Source Direct ATS Discovery Engine for AutoBot.

Inspired by FreeHire (strelov1/freehire) and PushCV (notnotparas/pushcv-cli):
1. FreeHire API Engine:
   Queries public REST APIs for major modern ATS platforms (Greenhouse, Lever,
   Ashby, SmartRecruiters) directly using company slugs. Bypasses LinkedIn completely,
   requires zero accounts/logins, and returns 100% verified employer apply form links.
2. PushCV Requisition Engine:
   Extracts formal Requisition IDs (R5058359, R339798, JR1044669, REQ-12345) from
   unauthenticated LinkedIn job postings and descriptions using serialized regex patterns.
"""

import time
import json
import re
from typing import List, Optional
import urllib.request


REQUISITION_PATTERNS = [
    r"(?:req(?:uisition)?|job\s*id|posting\s*id|ref(?:erence)?\s*(?:id|no|number)?)[:\s#]*([A-Za-z0-9_\-]{4,15})",
    r"\b(R\d{6,8})\b",
    r"\b(JR\d{5,8})\b",
    r"\b(REQ-\d{4,8})\b",
    r"\b(req\d{4,8})\b",
]


def extract_requisition_ids_from_text(text: str) -> List[str]:
    """
    Extract exact corporate requisition IDs from job descriptions or page text.
    Examples: 'R5058359', 'R339798', 'JR1044669', 'REQ-4482', 'Req ID: 524710'.
    """
    if not text or not isinstance(text, str):
        return []

    found = []
    seen = set()
    for pat in REQUISITION_PATTERNS:
        matches = re.findall(pat, text, re.IGNORECASE)
        for m in matches:
            clean = m.strip().strip(":").strip("#").strip()
            if clean and clean.lower() not in seen and len(clean) >= 4:
                # Filter out pure year numbers like 2024, 2025, 2026
                if clean.isdigit() and len(clean) == 4 and clean.startswith("202"):
                    continue
                seen.add(clean.lower())
                found.append(clean)
    return found


def _generate_company_slugs(company: str) -> List[str]:
    """Derive common ATS board slugs from company name."""
    clean = re.sub(r"[^\w\s\-]", "", (company or "").lower()).strip()
    stopwords = (
        "inc",
        "llc",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "company",
        "technologies",
        "solutions",
        "group",
        "pvt",
        "llp",
        "gmbh",
        "co",
    )
    words = [w for w in clean.split() if w not in stopwords]
    if not words:
        words = clean.split()

    slugs = []
    if words:
        slugs.append("".join(words))  # routemobile
        slugs.append("-".join(words))  # route-mobile

    # Return unique non-empty slugs
    unique = []
    for s in slugs:
        s_clean = s.strip()
        if s_clean and s_clean not in unique:
            unique.append(s_clean)
    return unique


def _lookup(url, field, title_key, target_title, url_for, timeout, location):
    """A partial title or multiple same-title requisitions is inconclusive."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AutoBot/2.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read(4 * 1024 * 1024 + 1)
        if len(payload) > 4 * 1024 * 1024:
            return None
        data = json.loads(payload)
        rows = data.get(field, []) if field else data
        title = " ".join(target_title.casefold().split())
        if not title or not isinstance(rows, list):
            return None
        matches = [
            row
            for row in rows
            if isinstance(row, dict)
            and " ".join(str(row.get(title_key) or "").casefold().split()) == title
        ]
        if location:
            city = location.partition(",")[0].strip().casefold()

            def posting_city(row):
                place = row.get("location") or (row.get("categories") or {}).get(
                    "location"
                )
                if isinstance(place, dict):
                    place = place.get("city") or place.get("name")
                return str(place or "").partition(",")[0].strip().casefold()

            matches = [row for row in matches if posting_city(row) in ("", city)]
        return url_for(matches[0]) if len(matches) == 1 else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def lookup_greenhouse_api(company_slug, target_title, timeout=3.0, location=None):
    return _lookup(
        f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs",
        "jobs",
        "title",
        target_title,
        lambda row: row.get("absolute_url"),
        timeout,
        location,
    )


def lookup_lever_api(company_slug, target_title, timeout=3.0, location=None):
    return _lookup(
        f"https://api.lever.co/v0/postings/{company_slug}?mode=json",
        None,
        "text",
        target_title,
        lambda row: row.get("applyUrl") or row.get("hostedUrl"),
        timeout,
        location,
    )


def lookup_ashby_api(company_slug, target_title, timeout=3.0, location=None):
    return _lookup(
        f"https://api.ashbyhq.com/posting-api/job-board/{company_slug}",
        "jobs",
        "title",
        target_title,
        lambda row: row.get("applyUrl") or row.get("jobUrl"),
        timeout,
        location,
    )


def lookup_smartrecruiters_api(company_slug, target_title, timeout=3.0, location=None):
    return _lookup(
        f"https://api.smartrecruiters.com/v1/companies/{company_slug}/postings",
        "content",
        "name",
        target_title,
        lambda row: (
            f"https://jobs.smartrecruiters.com/{company_slug}/{row['id']}"
            if row.get("id")
            else None
        ),
        timeout,
        location,
    )


def resolve_freehire_ats_url(
    company: str, target_title: str, location=None
) -> Optional[str]:
    """Search public employer boards within a shared lookup budget."""
    if not company or not target_title:
        return None
    deadline = time.monotonic() + 10
    for slug in _generate_company_slugs(company):
        for lookup in (
            lookup_greenhouse_api,
            lookup_lever_api,
            lookup_ashby_api,
            lookup_smartrecruiters_api,
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            url = lookup(
                slug, target_title, timeout=min(remaining, 2.5), location=location
            )
            if url:
                return url
    return None
