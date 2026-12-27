"""
Workday Candidate Experience (`wday/cxs`) Adapter.
Supports tenant-specific Career Site JSON endpoints and accurately marks
application workflows as AUTH_REQUIRED when candidate login is needed.
"""

from datetime import datetime, timedelta
import re
from typing import List, Optional
from urllib.parse import urlparse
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


def _parse_workday_posted_on(posted_on: str, now_dt: datetime) -> str:
    """Convert unambiguous Workday relative strings ('Posted Today', 'Posted 3 Days Ago') to ISO, leaving '30+ Days Ago' empty."""
    txt = (posted_on or "").strip().lower()
    if not txt:
        return ""
    if "today" in txt:
        return now_dt.replace(microsecond=0).isoformat()
    if "yesterday" in txt:
        return (now_dt - timedelta(days=1)).replace(microsecond=0).isoformat()
    m = re.search(r"posted\s+(\d+)\s+days?\s+ago", txt)
    if m and "+" not in txt:
        days = int(m.group(1))
        if 0 <= days <= 30:
            return (now_dt - timedelta(days=days)).replace(microsecond=0).isoformat()
    return ""


class WorkdayAdapter(BaseJobSourceAdapter):
    """Adapter for Workday (`myworkdayjobs.com`) tenant job boards."""

    BASE_URL = "https://{board}.wd1.myworkdayjobs.com/wday/cxs/{board}/External/jobs"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        raw_slug = (self.config.board_token_or_slug or "").strip()
        if "/" in raw_slug and not raw_slug.startswith("http"):
            parts = [p.strip() for p in raw_slug.split("/", 1)]
            try:
                tenant = validate_board_slug(parts[0])
                site_name = validate_board_slug(parts[1])
            except SSRFValidationError as e:
                logger.error(f"[discovery]SSRF Blocked: Invalid Workday board slug: {e}")
                return []
            board = f"{tenant}/{site_name}"
        else:
            try:
                tenant = validate_board_slug(raw_slug)
            except SSRFValidationError as e:
                logger.error(f"[discovery]SSRF Blocked: Invalid Workday board slug: {e}")
                return []
            site_name = "External"
            board = tenant

        url = self.config.base_url or f"https://{tenant}.wd1.myworkdayjobs.com/wday/cxs/{tenant}/{site_name}/jobs"
        parsed = urlparse(url)
        host = parsed.netloc or f"{tenant}.wd1.myworkdayjobs.com"
        path_parts = [p for p in parsed.path.split("/") if p]
        if "cxs" in path_parts:
            idx = path_parts.index("cxs")
            site_prefix = path_parts[idx + 2] if idx + 2 < len(path_parts) else site_name
        else:
            site_prefix = site_name
            if not self.config.base_url:
                url = f"https://{host}/wday/cxs/{tenant}/{site_prefix}/jobs"
            elif "/wday/cxs/" not in parsed.path:
                # Convert Workday HTML board URL into CXS JSON endpoint when possible
                site_prefix = path_parts[0] if path_parts else site_name
                url = f"https://{host}/wday/cxs/{tenant}/{site_prefix}/jobs"

        extra_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": f"https://{host}",
            "Referer": self.config.base_url or f"https://{host}/{site_prefix}",
        }
        payload = await fetch_ats_payload(
            url,
            source_type=SourceType.WORKDAY,
            label="Workday",
            board=board,
            session=session,
            expect="json",
            method="POST",
            json_body={"limit": 20, "offset": 0, "searchText": ""},
            extra_headers=extra_headers,
        )
        if not isinstance(payload, dict):
            return []

        raw_jobs = list(payload.get("jobPostings", []) or [])
        total = int(payload.get("total") or len(raw_jobs) or 0)
        offset = len(raw_jobs)
        while len(raw_jobs) < min(total, 100) and offset > 0:
            page = await fetch_ats_payload(
                url,
                source_type=SourceType.WORKDAY,
                label="Workday",
                board=board,
                session=session,
                expect="json",
                method="POST",
                json_body={"limit": 20, "offset": offset, "searchText": ""},
                extra_headers=extra_headers,
            )
            if not isinstance(page, dict) or not page.get("jobPostings"):
                break
            batch = page["jobPostings"]
            raw_jobs.extend(batch)
            offset += len(batch)

        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_dt = datetime.now()
        now_iso = now_dt.isoformat()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                title = str(item.get("title") or "").strip()
                ext_path = str(item.get("externalPath") or "").strip()
                bullet = item.get("bulletFields") or []
                req_id = str(bullet[0]).strip() if isinstance(bullet, list) and bullet else ""
                job_id = req_id or ext_path.rsplit("/", 1)[-1]
                if not title or not job_id:
                    continue

                loc_str = str(item.get("locationsText") or "").strip()
                is_remote = detect_remote(loc_str, title)
                workplace = detect_workplace_type(loc_str, title)
                country = resolve_job_country(loc_str, title) or ""
                job_url = f"https://{host}/en-US/{site_prefix}{ext_path}" if ext_path.startswith("/") else f"https://{host}/{site_prefix}/{ext_path}"
                posted_iso = _parse_workday_posted_on(str(item.get("postedOn") or ""), now_dt)

                job = NormalizedJob(
                    stable_id=f"workday:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.WORKDAY,
                    title=title,
                    company=self.config.name or board,
                    description=f"{title} | {loc_str} | Posted: {item.get('postedOn', '')}".strip(" |"),
                    employment_type=classify_employment_type(title),
                    location=loc_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace,
                    publication_date=posted_iso,
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=job_url,
                    raw_data={
                        **item,
                        "requisition_id": req_id,
                        "auth_required": True,
                        "posted_at": posted_iso,
                    },
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Workday posting for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
