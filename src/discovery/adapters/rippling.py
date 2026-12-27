"""
Rippling ATS Public Career Board Adapter.
Endpoint: https://ats.rippling.com/{board}/jobs (extracts embedded Next.js/JSON-LD or job links).
"""

from datetime import datetime
import json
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
    extract_schema_org_job_postings,
    fetch_ats_payload,
    strip_html,
)
from src.discovery.models import NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class RipplingAdapter(BaseJobSourceAdapter):
    """Adapter for Rippling ATS boards (`ats.rippling.com/{board}/jobs`)."""

    BASE_URL = "https://ats.rippling.com/{board}/jobs"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Rippling board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        html_text = await fetch_ats_payload(
            url, source_type=SourceType.RIPPLING, label="Rippling", board=board, session=session, expect="text"
        )
        if not isinstance(html_text, str):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()
        seen_ids: set[str] = set()

        # 1. Try schema.org/JobPosting extraction first
        for item in extract_schema_org_job_postings(html_text, page_url=url):
            title = str(item.get("title") or item.get("name") or "").strip()
            job_url = str(item.get("url") or "").strip()
            job_id = str(item.get("identifier", {}).get("value") if isinstance(item.get("identifier"), dict) else item.get("identifier") or job_url.rsplit("/", 1)[-1]).strip()
            if not title or not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            desc = strip_html(str(item.get("description") or ""))
            loc_str = str(item.get("jobLocation") or "").strip()
            country = resolve_job_country(loc_str, desc) or ""
            job = NormalizedJob(
                stable_id=f"rippling:{board}:{job_id}",
                source_name=self.config.name,
                source_type=SourceType.RIPPLING,
                title=title,
                company=self.config.name or board,
                description=desc,
                employment_type=classify_employment_type(title),
                location=loc_str,
                country=country,
                is_remote=detect_remote(loc_str, desc),
                workplace_type=detect_workplace_type(loc_str, desc),
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=job_url or url,
                raw_data=item,
            )
            job.fingerprint = job.compute_fingerprint()
            normalized.append(job)

        # 2. Fallback: parse __NEXT_DATA__ or anchor links matching /jobs/<uuid-or-id>
        if not normalized:
            soup = BeautifulSoup(html_text, "html.parser")
            next_data = soup.find("script", {"id": "__NEXT_DATA__"})
            if next_data and next_data.string:
                try:
                    data = json.loads(next_data.string)
                    jobs_list = data.get("props", {}).get("pageProps", {}).get("jobs", [])
                    for entry in jobs_list if isinstance(jobs_list, list) else []:
                        if not isinstance(entry, dict):
                            continue
                        jid = str(entry.get("id") or entry.get("uuid") or "").strip()
                        title = str(entry.get("name") or entry.get("title") or "").strip()
                        if not jid or not title or jid in seen_ids:
                            continue
                        seen_ids.add(jid)
                        loc = str(entry.get("workLocation", {}).get("label") if isinstance(entry.get("workLocation"), dict) else entry.get("location") or "")
                        app_url = str(entry.get("url") or f"https://ats.rippling.com/{board}/jobs/{jid}").strip()
                        job = NormalizedJob(
                            stable_id=f"rippling:{board}:{jid}",
                            source_name=self.config.name,
                            source_type=SourceType.RIPPLING,
                            title=title,
                            company=self.config.name or board,
                            description=strip_html(str(entry.get("description") or "")),
                            employment_type=classify_employment_type(title),
                            location=loc,
                            country=resolve_job_country(loc, title) or "",
                            is_remote=detect_remote(loc, title),
                            workplace_type=detect_workplace_type(loc, title),
                            discovered_at=now_iso,
                            last_verified_at=now_iso,
                            application_url=app_url,
                            raw_data=entry,
                        )
                        job.fingerprint = job.compute_fingerprint()
                        normalized.append(job)
                except Exception as exc:
                    logger.warning(f"Failed parsing Rippling __NEXT_DATA__ for '{board}': {exc}")

            if not normalized:
                for anchor in soup.find_all("a", href=True):
                    href = str(anchor["href"]).strip()
                    if re.search(r"/jobs/[a-zA-Z0-9\-]{6,}", href):
                        title = anchor.get_text(" ", strip=True)
                        jid = href.rstrip("/").rsplit("/", 1)[-1]
                        if title and jid not in seen_ids:
                            seen_ids.add(jid)
                            full_url = urljoin(url, href)
                            job = NormalizedJob(
                                stable_id=f"rippling:{board}:{jid}",
                                source_name=self.config.name,
                                source_type=SourceType.RIPPLING,
                                title=title,
                                company=self.config.name or board,
                                description=title,
                                employment_type=classify_employment_type(title),
                                discovered_at=now_iso,
                                last_verified_at=now_iso,
                                application_url=full_url,
                                raw_data={"href": href, "title": title},
                            )
                            job.fingerprint = job.compute_fingerprint()
                            normalized.append(job)

        self.is_last_sync_complete = True
        return normalized
