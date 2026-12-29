"""
Ashby Public Job Postings API Adapter for AutoBot v2.3.1.
Endpoint: https://api.ashbyhq.com/posting-api/job-board/{organization_slug}
Includes SSRF validation, size capping, workplace classification, compensation extraction,
and granular individual item error isolation.
"""

import asyncio
from collections.abc import Mapping
from datetime import datetime
import json
from typing import Any, Dict, List, Optional
import aiohttp
from src.discovery.adapters.throttle import cooling, defer, request_count

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    extract_compensation,
    strip_html,
)
from src.discovery.models import EmploymentType, JobSourceConfig, NormalizedJob, SourceType
from src.discovery.security import (
    MAX_RESPONSE_BYTES,
    SSRFValidationError,
    safe_read_json,
    validate_ats_url,
    validate_board_slug,
)
from src.discovery.verification.freshness_intl import utc_now_iso
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class AshbyAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public postings from Ashby Job Board API with error isolation."""

    BASE_URL = "https://api.ashbyhq.com/posting-api/job-board/{org}?includeCompensation=true"

    def __init__(self, config: JobSourceConfig):
        super().__init__(config)
        self.is_last_sync_complete: bool = False

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        raw_org = self.config.board_token_or_slug.strip()
        self.is_last_sync_complete = False

        try:
            org = validate_board_slug(raw_org)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Ashby organization slug '{raw_org}': {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(org=org)
        try:
            validate_ats_url(url, expected_source_type=SourceType.ASHBY)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Ashby destination '{url}': {e}")
            return []

        close_session = False
        if session is None:
            session = aiohttp.ClientSession()
            close_session = True

        payload: Any = None
        self.last_not_modified = False
        self.response_etag = ""
        self.response_last_modified = ""
        for attempt in range(2):
            try:
                headers = {
                    "User-Agent": "AutoBot/2.3.1 (+https://github.com/autobot-platform)",
                    "Accept-Encoding": "gzip, deflate",
                }
                if getattr(self, "_conditional_headers", None):
                    headers.update(self._conditional_headers)
                timeout = aiohttp.ClientTimeout(total=25, connect=10, sock_read=15)
                if cooling(url):
                    self.is_last_sync_complete = False
                    return []
                request_count.set(request_count.get()+1)
                async with session.get(url, headers=headers, timeout=timeout, allow_redirects=False) as resp:
                    if resp.status == 304:
                        self.last_not_modified = True
                        return []
                    if resp.status == 429:
                        if defer(url, resp.headers.get("Retry-After") if isinstance(resp.headers, Mapping) else None, 60 if attempt else None):
                            self.is_last_sync_complete = False
                            return []
                        logger.warning(f"Rate limited (HTTP 429) by Ashby for '{org}'. Attempt {attempt+1}/2.")
                        if attempt == 0:
                            await asyncio.sleep(0.5)
                            continue
                        return []
                    elif resp.status in (500, 502, 503, 504):
                        logger.warning(f"Transient error (HTTP {resp.status}) from Ashby for '{org}'. Attempt {attempt+1}/2.")
                        if attempt == 0:
                            await asyncio.sleep(0.5)
                            continue
                        return []
                    elif resp.status != 200:
                        logger.warning(f"Ashby API returned HTTP {resp.status} for organization '{org}'")
                        return []

                    hdrs = getattr(resp, "headers", None)
                    if isinstance(hdrs, Mapping):
                        self.response_etag = str(hdrs.get("ETag") or "").strip()
                        self.response_last_modified = str(hdrs.get("Last-Modified") or "").strip()
                    try:
                        payload = await safe_read_json(resp, MAX_RESPONSE_BYTES)
                    except SSRFValidationError as e:
                        logger.error(f"[discovery]Ashby response for '{org}' size violation: {e}")
                        return []
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"Network error querying Ashby for '{org}': {e}. Attempt {attempt+1}/2.")
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                return []
            except Exception as e:
                logger.error(f"Failed to query Ashby API for '{org}': {e}")
                return []
            finally:
                if close_session and attempt == 1:
                    await session.close()

        if close_session and not session.closed:
            await session.close()

        if not isinstance(payload, dict):
            return []

        raw_jobs = payload.get("jobs", [])
        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = utc_now_iso()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                job_id = str(item.get("id", "")).strip()
                title = str(item.get("title", "")).strip()
                if not job_id or not title:
                    continue

                location_name = str(item.get("location", "") or "").strip()
                desc_plain = item.get("descriptionPlain", "")
                if not desc_plain:
                    desc_plain = strip_html(item.get("descriptionHtml", ""))

                raw_emp = str(item.get("employmentType", ""))
                emp_type = classify_employment_type(f"{raw_emp} {title}")

                is_remote = bool(item.get("isRemote", False)) or detect_remote(location_name, title)
                workplace_type = detect_workplace_type(location_name, f"{title} {desc_plain[:300]}")
                if is_remote and workplace_type == "on-site":
                    workplace_type = "remote"

                # Compensation extraction: check explicit fields or parse text
                comp_tier = str(item.get("compensationTierSummary", ""))
                comp_min, comp_max, currency = extract_compensation(f"{comp_tier} {desc_plain}")

                stable_id = f"ashby:{org}:{job_id}"
                app_url = item.get("jobUrl", f"https://jobs.ashbyhq.com/{org}/{job_id}")
                pub_date = item.get("publishedAt") or ""

                job = NormalizedJob(
                    stable_id=stable_id,
                    source_name=self.config.name,
                    source_type=SourceType.ASHBY,
                    title=title,
                    company=self.config.name,
                    description=desc_plain.strip(),
                    employment_type=emp_type,
                    location=location_name,
                    country=resolve_job_country(location_name) or "",
                    is_remote=is_remote,
                    workplace_type=workplace_type,
                    status="active",
                    compensation_min=comp_min,
                    compensation_max=comp_max,
                    currency=currency,
                    publication_date=pub_date,
                    discovered_at=now_iso,
                    source_updated_at=pub_date,
                    last_verified_at=now_iso,
                    application_url=app_url,
                    raw_data=item,
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as item_err:
                logger.warning(f"[discovery]Skipped malformed Ashby job item in '{org}': {item_err}")
                continue

        self.is_last_sync_complete = True
        return normalized
