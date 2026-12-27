"""
BambooHR Public Careers JSON List Adapter.
Endpoint: https://{board_slug}.bamboohr.com/careers/list
"""

from datetime import datetime
from typing import List, Optional
import aiohttp

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    fetch_ats_payload,
)
from src.discovery.models import JobSourceConfig, NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class BambooHRAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from BambooHR careers list JSON."""

    BASE_URL = "https://{board}.bamboohr.com/careers/list"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid BambooHR board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        payload = await fetch_ats_payload(
            url, source_type=SourceType.BAMBOOHR, label="BambooHR", board=board, session=session, expect="json"
        )
        if not isinstance(payload, dict):
            return []

        raw_jobs = payload.get("result", [])
        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                job_id = str(item.get("id") or "").strip()
                title = str(item.get("jobOpeningName") or item.get("title") or "").strip()
                if not job_id or not title:
                    continue

                loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                loc_parts = [
                    str(loc_obj.get("city") or "").strip(),
                    str(loc_obj.get("state") or "").strip(),
                    str(loc_obj.get("country") or "").strip(),
                ]
                location_str = ", ".join(p for p in loc_parts if p)

                is_remote = bool(item.get("isRemote") or loc_obj.get("isRemote")) or detect_remote(location_str, title)
                workplace_type = "remote" if is_remote else detect_workplace_type(location_str, title)
                emp_label = str(item.get("employmentStatusLabel") or "")
                dept_label = str(item.get("departmentLabel") or "")
                emp_type = classify_employment_type(f"{title} {emp_label}")
                country = resolve_job_country(location_str, str(loc_obj.get("country") or "")) or ""

                desc_parts = [p for p in (dept_label, emp_label, location_str) if p]
                desc = " | ".join(desc_parts)

                job = NormalizedJob(
                    stable_id=f"bamboohr:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.BAMBOOHR,
                    title=title,
                    company=self.config.name or board,
                    description=desc,
                    employment_type=emp_type,
                    location=location_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace_type,
                    publication_date=str(item.get("datePosted") or ""),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=f"https://{board}.bamboohr.com/careers/{job_id}",
                    raw_data=item,
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed BambooHR job item for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
