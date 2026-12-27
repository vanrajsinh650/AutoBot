"""
Universal Custom Employer Website Adapter & Career Page Extractor.
Extracts schema.org/JobPosting JSON-LD, Microdata, localized career links,
and direct job application destinations without requiring an AI model.
"""

from datetime import datetime
import hashlib
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse
import aiohttp
from bs4 import BeautifulSoup

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    extract_compensation,
    extract_schema_org_job_postings,
    fetch_ats_payload,
    strip_html,
)
from src.discovery.models import NormalizedJob, SourceType
from src.discovery.verification.freshness_intl import utc_now_iso
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger

LOCALIZED_CAREER_PATHS = (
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
)


def _extract_location_from_schema(job_loc: Any) -> str:
    if isinstance(job_loc, list) and job_loc:
        return ", ".join(_extract_location_from_schema(item) for item in job_loc if item)
    if isinstance(job_loc, dict):
        addr = job_loc.get("address")
        if isinstance(addr, dict):
            parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
            return ", ".join(str(p).strip() for p in parts if p)
        return str(job_loc.get("name") or "").strip()
    return str(job_loc or "").strip()


class CustomSiteAdapter(BaseJobSourceAdapter):
    """Universal adapter for employer-hosted custom career websites."""

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        url = (self.config.base_url or "").strip()
        if not url:
            slug = self.config.board_token_or_slug.strip()
            if "." in slug:
                url = f"https://{slug}/careers"
            else:
                return []

        html_text = await fetch_ats_payload(
            url,
            source_type=SourceType.CUSTOM_WEBSITE,
            label="CustomSite",
            board=self.config.board_token_or_slug,
            session=session,
            expect="text",
            adapter=self,
        )
        if self.last_not_modified or not isinstance(html_text, str):
            return []

        normalized = self.extract_jobs_from_html(html_text, page_url=url)
        self.is_last_sync_complete = True
        return normalized

    def extract_jobs_from_html(self, html_text: str, page_url: str) -> List[NormalizedJob]:
        """Parse schema.org/JobPosting and structured job links from custom career HTML."""
        now_iso = utc_now_iso()
        host = (urlparse(page_url).hostname or self.config.board_token_or_slug or "custom").lower()
        normalized: List[NormalizedJob] = []
        seen_ids: set[str] = set()

        # 1. schema.org/JobPosting JSON-LD / Microdata
        for item in extract_schema_org_job_postings(html_text, page_url=page_url):
            title = str(item.get("title") or item.get("name") or "").strip()
            if not title:
                continue
            job_url = str(item.get("url") or page_url).strip()
            ident = item.get("identifier")
            ident_val = ident.get("value") if isinstance(ident, dict) else ident
            raw_id = str(ident_val or hashlib.sha256(f"{job_url}|{title}".encode()).hexdigest()[:16]).strip()
            if raw_id in seen_ids:
                continue
            seen_ids.add(raw_id)

            desc = strip_html(str(item.get("description") or ""))
            loc_str = _extract_location_from_schema(item.get("jobLocation"))
            telecommute = str(item.get("jobLocationType") or "").upper() == "TELECOMMUTE"
            is_remote = telecommute or detect_remote(loc_str, desc)
            workplace = "remote" if is_remote else detect_workplace_type(loc_str, desc)
            emp_raw = str(item.get("employmentType") or "")
            emp_type = classify_employment_type(f"{title} {emp_raw}")
            comp_min, comp_max, currency = extract_compensation(desc)
            country = resolve_job_country(loc_str, desc) or ""

            hiring_org = item.get("hiringOrganization")
            company = (
                str(hiring_org.get("name") or "").strip()
                if isinstance(hiring_org, dict)
                else str(hiring_org or "").strip()
            ) or self.config.name or host

            job = NormalizedJob(
                stable_id=f"custom:{host}:{raw_id}",
                source_name=self.config.name or host,
                source_type=SourceType.CUSTOM_WEBSITE,
                title=title,
                company=company,
                description=desc or title,
                employment_type=emp_type,
                location=loc_str,
                country=country,
                is_remote=is_remote,
                workplace_type=workplace,
                compensation_min=comp_min,
                compensation_max=comp_max,
                currency=currency,
                publication_date=str(item.get("datePosted") or ""),
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=urljoin(page_url, job_url),
                raw_data=item,
            )
            job.fingerprint = job.compute_fingerprint()
            normalized.append(job)

        # 2. Link extraction fallback for job-detail anchors on custom career portals
        if not normalized:
            soup = BeautifulSoup(html_text, "html.parser")
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"]).strip()
                text = anchor.get_text(" ", strip=True)
                if not text or len(text) < 4 or len(text) > 120:
                    continue
                if re.search(r"/(jobs?|careers?|positions?|openings?|vacancies)/[a-zA-Z0-9\-_]{3,}", href, re.I):
                    full_url = urljoin(page_url, href)
                    jid = hashlib.sha256(full_url.encode()).hexdigest()[:16]
                    if jid in seen_ids:
                        continue
                    seen_ids.add(jid)
                    job = NormalizedJob(
                        stable_id=f"custom:{host}:{jid}",
                        source_name=self.config.name or host,
                        source_type=SourceType.CUSTOM_WEBSITE,
                        title=text,
                        company=self.config.name or host,
                        description=text,
                        employment_type=classify_employment_type(text),
                        discovered_at=now_iso,
                        last_verified_at=now_iso,
                        application_url=full_url,
                        raw_data={"href": href, "title": text},
                    )
                    job.fingerprint = job.compute_fingerprint()
                    normalized.append(job)

        return normalized
