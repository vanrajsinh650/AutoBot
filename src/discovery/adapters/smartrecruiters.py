"""
SmartRecruiters Public Posting API Adapter.
Endpoint: https://api.smartrecruiters.com/v1/companies/{company_id}/postings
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


class SmartRecruitersAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from SmartRecruiters Posting API."""

    BASE_URL = "https://api.smartrecruiters.com/v1/companies/{board}/postings"
    PAGE_LIMIT = 100
    MAX_PAGES = 5

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid SmartRecruiters company slug: {e}")
            return []

        base_url = self.config.base_url or self.BASE_URL.format(board=board)
        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()
        offset = 0
        complete = False

        for _ in range(self.MAX_PAGES):
            sep = "&" if "?" in base_url else "?"
            page_url = f"{base_url}{sep}limit={self.PAGE_LIMIT}&offset={offset}"
            payload = await fetch_ats_payload(
                page_url,
                source_type=SourceType.SMARTRECRUITERS,
                label="SmartRecruiters",
                board=board,
                session=session,
                expect="json",
            )
            if not isinstance(payload, dict):
                return normalized

            raw_jobs = payload.get("content", [])
            if not isinstance(raw_jobs, list):
                return normalized

            for item in raw_jobs:
                if not isinstance(item, dict):
                    continue
                try:
                    job_id = str(item.get("id") or "").strip()
                    title = str(item.get("name") or "").strip()
                    if not job_id or not title:
                        continue

                    company_obj = item.get("company") if isinstance(item.get("company"), dict) else {}
                    company_name = str(company_obj.get("name") or self.config.name or board).strip()

                    loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                    loc_parts = [
                        str(loc_obj.get("city") or "").strip(),
                        str(loc_obj.get("region") or "").strip(),
                        str(loc_obj.get("country") or "").strip(),
                    ]
                    location_str = ", ".join(p for p in loc_parts if p)

                    is_remote = bool(loc_obj.get("remote")) or detect_remote(location_str, title)
                    workplace_type = "remote" if is_remote else detect_workplace_type(location_str, title)

                    emp_obj = item.get("typeOfEmployment") if isinstance(item.get("typeOfEmployment"), dict) else {}
                    emp_label = str(emp_obj.get("label") or "")
                    emp_type = classify_employment_type(f"{title} {emp_label}")

                    dept_obj = item.get("department") if isinstance(item.get("department"), dict) else {}
                    dept_label = str(dept_obj.get("label") or "")
                    desc = " | ".join(p for p in (dept_label, emp_label, location_str) if p)

                    country = resolve_job_country(location_str, str(loc_obj.get("country") or "")) or ""
                    app_url = f"https://jobs.smartrecruiters.com/{board}/{job_id}"

                    job = NormalizedJob(
                        stable_id=f"smartrecruiters:{board}:{job_id}",
                        source_name=self.config.name,
                        source_type=SourceType.SMARTRECRUITERS,
                        title=title,
                        company=company_name,
                        description=desc,
                        employment_type=emp_type,
                        location=location_str,
                        country=country,
                        is_remote=is_remote,
                        workplace_type=workplace_type,
                        publication_date=str(item.get("releasedDate") or ""),
                        discovered_at=now_iso,
                        last_verified_at=now_iso,
                        application_url=app_url,
                        raw_data=item,
                    )
                    job.fingerprint = job.compute_fingerprint()
                    normalized.append(job)
                except Exception as exc:
                    logger.warning(f"Skipping malformed SmartRecruiters posting for '{board}': {exc}")

            total_found = int(payload.get("totalFound") or len(raw_jobs))
            offset += len(raw_jobs)
            if not raw_jobs or offset >= total_found:
                complete = True
                break

        self.is_last_sync_complete = complete
        return normalized
