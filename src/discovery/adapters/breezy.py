"""
Breezy HR Public Positions Feed Adapter.
Endpoint: https://{board}.breezy.hr/json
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
from src.discovery.models import NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class BreezyAdapter(BaseJobSourceAdapter):
    """Adapter for Breezy HR (`*.breezy.hr/json`) public job feeds."""

    BASE_URL = "https://{board}.breezy.hr/json"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Breezy board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        payload = await fetch_ats_payload(
            url, source_type=SourceType.BREEZY, label="Breezy HR", board=board, session=session, expect="json"
        )
        if not isinstance(payload, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()

        for item in payload:
            if not isinstance(item, dict):
                continue
            try:
                job_id = str(item.get("id") or item.get("friendly_id") or "").strip()
                title = str(item.get("name") or item.get("title") or "").strip()
                if not job_id or not title:
                    continue

                loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                loc_str = str(loc_obj.get("name") or loc_obj.get("city") or "").strip()
                is_remote = bool(loc_obj.get("is_remote")) or detect_remote(loc_str, title)
                workplace = "remote" if is_remote else detect_workplace_type(loc_str, title)
                emp_obj = item.get("type") if isinstance(item.get("type"), dict) else {}
                emp_label = str(emp_obj.get("name") or "")
                emp_type = classify_employment_type(f"{title} {emp_label}")
                country = resolve_job_country(loc_str, str(loc_obj.get("country", {}).get("name") if isinstance(loc_obj.get("country"), dict) else "")) or ""

                app_url = str(item.get("url") or f"https://{board}.breezy.hr/p/{job_id}").strip()
                dept = str(item.get("department") or "").strip()

                job = NormalizedJob(
                    stable_id=f"breezy:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.BREEZY,
                    title=title,
                    company=str(item.get("company", {}).get("name") if isinstance(item.get("company"), dict) else self.config.name or board),
                    description=" | ".join(p for p in (dept, emp_label, loc_str) if p) or title,
                    employment_type=emp_type,
                    location=loc_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace,
                    publication_date=str(item.get("published_date") or ""),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=app_url,
                    raw_data=item,
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Breezy posting for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
