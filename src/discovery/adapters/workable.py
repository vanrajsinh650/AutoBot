"""
Workable Public Careers Widget JSON Adapter.
Endpoint: https://apply.workable.com/api/v1/widget/accounts/{board}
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
    strip_html,
)
from src.discovery.models import NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class WorkableAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from Workable (v3 POST API with v1 widget fallback)."""

    BASE_URL = "https://apply.workable.com/api/v3/accounts/{board}/jobs"
    V1_URL = "https://apply.workable.com/api/v1/widget/accounts/{board}"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Workable board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        if "/api/v1/widget/" in url:
            payload = await fetch_ats_payload(
                url, source_type=SourceType.WORKABLE, label="Workable", board=board, session=session, expect="json"
            )
        else:
            payload = await fetch_ats_payload(
                url,
                source_type=SourceType.WORKABLE,
                label="Workable",
                board=board,
                session=session,
                expect="json",
                method="POST",
                json_body={"query": "", "location": [], "department": [], "worktype": [], "remote": []},
            )
            if not isinstance(payload, dict) or not payload.get("results"):
                v1_payload = await fetch_ats_payload(
                    self.V1_URL.format(board=board),
                    source_type=SourceType.WORKABLE,
                    label="Workable",
                    board=board,
                    session=session,
                    expect="json",
                )
                if isinstance(v1_payload, dict) and v1_payload.get("jobs"):
                    payload = v1_payload

        if not isinstance(payload, dict):
            return []

        raw_jobs = payload.get("results") if isinstance(payload.get("results"), list) else payload.get("jobs", [])
        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                shortcode = str(item.get("shortcode") or item.get("id") or "").strip()
                title = str(item.get("title") or "").strip()
                if not shortcode or not title:
                    continue

                desc = strip_html(str(item.get("description") or "")) or f"{item.get('department', '')} | {item.get('type') or item.get('employment_type') or ''}".strip(" |")
                loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                loc_parts = [
                    str(loc_obj.get("city") or item.get("city") or "").strip(),
                    str(loc_obj.get("region") or item.get("state") or "").strip(),
                    str(loc_obj.get("country") or item.get("country") or "").strip(),
                ]
                location_str = ", ".join(p for p in loc_parts if p)
                is_remote = bool(item.get("remote") or item.get("telecommuting")) or detect_remote(location_str, desc)
                workplace = str(item.get("workplace") or "").strip().lower()
                if workplace not in ("remote", "hybrid", "on-site"):
                    workplace = "remote" if is_remote else detect_workplace_type(location_str, desc)
                emp_type = classify_employment_type(f"{title} {item.get('type') or item.get('employment_type') or ''}")
                country = resolve_job_country(location_str, str(loc_obj.get("country") or item.get("country") or "")) or ""

                job_url = str(item.get("url") or f"https://apply.workable.com/{board}/j/{shortcode}/").strip()
                apply_url = str(item.get("application_url") or f"https://apply.workable.com/{board}/j/{shortcode}/apply/").strip()

                job = NormalizedJob(
                    stable_id=f"workable:{board}:{shortcode}",
                    source_name=self.config.name,
                    source_type=SourceType.WORKABLE,
                    title=title,
                    company=str(payload.get("name") or self.config.name or board),
                    description=desc,
                    employment_type=emp_type,
                    location=location_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace,
                    publication_date=str(item.get("published") or item.get("published_on") or item.get("created_at") or ""),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=apply_url,
                    raw_data={**item, "job_url": job_url, "application_url": apply_url},
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Workable posting for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
