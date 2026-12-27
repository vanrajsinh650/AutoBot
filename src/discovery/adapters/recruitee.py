"""
Recruitee Public Offers JSON Adapter + Careers HTML/Schema.org Fallback.
Primary: https://{board}.recruitee.com/api/offers/
Fallback (for post-Feb-2027 token-gated boards): https://{board}.recruitee.com/
"""

from datetime import datetime
import hashlib
import re
from typing import List, Optional
from urllib.parse import urljoin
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
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.discovery.verification.freshness_intl import parse_iso_timestamp, utc_now_iso
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class RecruiteeAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public job offers from Recruitee API with HTML/JSON-LD fallback."""

    BASE_URL = "https://{board}.recruitee.com/api/offers/"
    HTML_URL = "https://{board}.recruitee.com/"

    def _parse_html_fallback(self, html_text: str, board: str, base_url: str) -> List[NormalizedJob]:
        now_iso = utc_now_iso()
        out: List[NormalizedJob] = []
        seen_urls: set[str] = set()
        comp = self.config.name or board
        for ld in extract_schema_org_job_postings(html_text, base_url):
            title = str(ld.get("title") or ld.get("name") or "").strip()
            j_url = urljoin(base_url, str(ld.get("url") or base_url))
            if not title or j_url in seen_urls:
                continue
            seen_urls.add(j_url)
            desc = strip_html(str(ld.get("description") or ""))
            jid = hashlib.sha1(j_url.encode("utf-8")).hexdigest()[:12]
            out.append(
                NormalizedJob(
                    stable_id=f"recruitee:{board}:{jid}",
                    source_name=comp,
                    source_type=SourceType.RECRUITEE,
                    title=title,
                    company=comp,
                    description=desc,
                    employment_type=classify_employment_type(title),
                    location="",
                    country="",
                    is_remote=detect_remote("", desc),
                    workplace_type=detect_workplace_type("", desc),
                    publication_date=parse_iso_timestamp(ld.get("datePosted") or ""),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=j_url,
                    raw_data=ld,
                )
            )
        if out:
            return out
        soup = BeautifulSoup(html_text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            full = urljoin(base_url, href)
            if "/o/" not in full or full in seen_urls:
                continue
            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if len(title) < 4:
                continue
            seen_urls.add(full)
            slug = full.rstrip("/").split("/o/")[-1].split("/")[0]
            out.append(
                NormalizedJob(
                    stable_id=f"recruitee:{board}:{slug}",
                    source_name=comp,
                    source_type=SourceType.RECRUITEE,
                    title=title,
                    company=comp,
                    description=f"Official Recruitee listing: {full}",
                    employment_type=classify_employment_type(title),
                    location="",
                    country="",
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=full,
                    raw_data={"url": full},
                )
            )
        return out

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Recruitee board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        payload = await fetch_ats_payload(
            url, source_type=SourceType.RECRUITEE, label="Recruitee", board=board, session=session, expect="json", adapter=self
        )
        if self.last_not_modified:
            return []

        if not isinstance(payload, dict):
            html_url = self.HTML_URL.format(board=board)
            html_text = await fetch_ats_payload(
                html_url, source_type=SourceType.RECRUITEE, label="RecruiteeHTML", board=board, session=session, expect="text", allow_redirects=True
            )
            if isinstance(html_text, str):
                jobs = self._parse_html_fallback(html_text, board, html_url)
                self.is_last_sync_complete = True
                return jobs
            return []

        raw_jobs = payload.get("offers", [])
        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = utc_now_iso()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                job_id = str(item.get("id") or item.get("slug") or "").strip()
                title = str(item.get("title") or "").strip()
                if not job_id or not title:
                    continue

                desc = strip_html(f"{item.get('description', '')}\n{item.get('requirements', '')}")
                loc_str = str(item.get("location") or item.get("city") or "").strip()
                is_remote = bool(item.get("remote")) or detect_remote(loc_str, desc)
                workplace = "hybrid" if item.get("hybrid") else ("remote" if is_remote else detect_workplace_type(loc_str, desc))
                emp_type = classify_employment_type(f"{title} {item.get('employment_type_code', '')}")
                comp_min, comp_max, currency = extract_compensation(desc)
                country = resolve_job_country(loc_str, str(item.get("country") or "")) or ""

                apply_url = str(item.get("careers_apply_url") or item.get("careers_url") or f"https://{board}.recruitee.com/o/{item.get('slug', job_id)}/c/new").strip()

                job = NormalizedJob(
                    stable_id=f"recruitee:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.RECRUITEE,
                    title=title,
                    company=str(item.get("company_name") or self.config.name or board),
                    description=desc,
                    employment_type=emp_type,
                    location=loc_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace,
                    compensation_min=comp_min,
                    compensation_max=comp_max,
                    currency=currency,
                    publication_date=str(item.get("published_at") or item.get("created_at") or ""),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=apply_url,
                    raw_data=item,
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Recruitee offer for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
