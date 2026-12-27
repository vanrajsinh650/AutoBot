"""
Pinpoint Public Job Board JSON + RSS Adapter.
Endpoints:
  - https://{board_slug}.pinpointhq.com/postings.json
  - https://{board_slug}.pinpointhq.com/jobs.rss (joined by job.id for authoritative UTC `pubDate`)
"""

import asyncio
from datetime import datetime
import re
from typing import Any, Dict, List, Optional
import aiohttp

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    extract_compensation,
    fetch_ats_payload,
    parse_safe_xml,
    strip_html,
)
from src.discovery.models import JobSourceConfig, NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_board_slug
from src.discovery.verification.freshness_intl import parse_iso_timestamp, utc_now_iso
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


def parse_pinpoint_rss_dates(rss_text: str) -> Dict[str, str]:
    """Extract {job_id_or_url: utc_iso_pubdate} mapping from Pinpoint `/jobs.rss` safely."""
    out: Dict[str, str] = {}
    if not rss_text or not isinstance(rss_text, str):
        return out
    root = parse_safe_xml(rss_text)
    if root is None:
        return out
    for item in root.findall(".//item"):
        pub_raw = (item.findtext("pubDate") or "").strip()
        pub_iso = parse_iso_timestamp(pub_raw)
        if not pub_iso:
            continue
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        if link:
            out[link] = pub_iso
            m = re.search(r"/jobs/(\d+)(?:[/?#]|$)", link)
            if m:
                out[m.group(1)] = pub_iso
    return out


class PinpointAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from Pinpoint ATS (`postings.json` + `jobs.rss` timestamp join)."""

    BASE_URL = "https://{board}.pinpointhq.com/postings.json"
    RSS_URL = "https://{board}.pinpointhq.com/jobs.rss"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Pinpoint board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        rss_url = self.RSS_URL.format(board=board)
        payload, rss_text = await asyncio.gather(
            fetch_ats_payload(
                url,
                source_type=SourceType.PINPOINT,
                label="Pinpoint",
                board=board,
                session=session,
                expect="json",
                adapter=self,
            ),
            fetch_ats_payload(
                rss_url,
                source_type=SourceType.PINPOINT,
                label="PinpointRSS",
                board=board,
                session=session,
                expect="text",
            ),
            return_exceptions=False,
        )
        if self.last_not_modified or not isinstance(payload, dict):
            return []

        rss_dates = parse_pinpoint_rss_dates(rss_text) if isinstance(rss_text, str) else {}
        raw_jobs = payload.get("data", [])
        if not isinstance(raw_jobs, list):
            return []

        normalized: List[NormalizedJob] = []
        now_iso = utc_now_iso()

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            try:
                job_id = str(item.get("id") or "").strip()
                title = str(item.get("title") or "").strip()
                if not job_id or not title:
                    continue

                desc = strip_html(str(item.get("description") or ""))
                loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                location_str = str(loc_obj.get("name") or item.get("location_name") or "").strip()
                workplace_raw = str(item.get("workplace_type") or "").strip().lower()
                if workplace_raw in ("remote", "hybrid", "on-site", "onsite"):
                    workplace_type = "on-site" if workplace_raw == "onsite" else workplace_raw
                    is_remote = workplace_type == "remote"
                else:
                    is_remote = detect_remote(location_str, desc)
                    workplace_type = detect_workplace_type(location_str, desc)

                emp_raw = str(item.get("employment_type_text") or item.get("employment_type") or "")
                emp_type = classify_employment_type(f"{title} {emp_raw}")

                comp_min = item.get("compensation_minimum")
                comp_max = item.get("compensation_maximum")
                currency = str(item.get("compensation_currency") or "").strip()
                salary_info = str(item.get("compensation") or "").strip()
                if comp_min is None and comp_max is None:
                    comp_min, comp_max, ext_curr = extract_compensation(desc)
                    currency = currency or ext_curr
                else:
                    comp_min = float(comp_min) if comp_min is not None else None
                    comp_max = float(comp_max) if comp_max is not None else None

                app_url = str(item.get("url") or f"https://{board}.pinpointhq.com/postings/{job_id}").strip()
                country = resolve_job_country(location_str, desc) or ""

                # Join authoritative RSS pubDate via job.id -> posting id -> url
                job_meta = item.get("job") if isinstance(item.get("job"), dict) else {}
                native_job_id = str(job_meta.get("id") or "").strip()
                pub_date = (
                    parse_iso_timestamp(item.get("created_at") or item.get("updated_at") or "")
                    or (rss_dates.get(native_job_id) if native_job_id else "")
                    or rss_dates.get(job_id, "")
                    or rss_dates.get(app_url, "")
                )

                job = NormalizedJob(
                    stable_id=f"pinpoint:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.PINPOINT,
                    title=title,
                    company=self.config.name or board,
                    description=desc,
                    employment_type=emp_type,
                    location=location_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace_type,
                    salary_info=salary_info,
                    compensation_min=comp_min,
                    compensation_max=comp_max,
                    currency=currency,
                    publication_date=pub_date,
                    discovered_at=now_iso,
                    source_updated_at=str(item.get("updated_at") or pub_date or ""),
                    last_verified_at=now_iso,
                    application_url=app_url,
                    raw_data=item,
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Pinpoint job item for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
