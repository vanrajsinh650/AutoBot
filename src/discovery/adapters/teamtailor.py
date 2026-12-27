"""
Teamtailor Public RSS Job Feed Adapter.
Endpoint: https://{board_slug}.teamtailor.com/jobs.rss
"""

from datetime import datetime
import hashlib
from typing import List, Optional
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
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


class TeamtailorAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from Teamtailor RSS career feeds."""

    BASE_URL = "https://{board}.teamtailor.com/jobs.rss"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Teamtailor board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        rss_text = await fetch_ats_payload(
            url, source_type=SourceType.TEAMTAILOR, label="Teamtailor", board=board, session=session, expect="text"
        )
        if not isinstance(rss_text, str):
            return []

        root = parse_safe_xml(rss_text)
        if root is None:
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()

        for item in root.findall("./channel/item"):
            try:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                guid = (item.findtext("guid") or link).strip()
                if not title or not guid:
                    continue

                job_id = guid.rsplit("/", 1)[-1] if "/" in guid else guid
                if len(job_id) > 64:
                    job_id = hashlib.sha256(guid.encode("utf-8")).hexdigest()[:16]

                desc = strip_html(item.findtext("description") or "")
                location_str = ""
                remote_tag = ""
                for child in item:
                    tag = child.tag.split("}")[-1].lower()
                    if tag in ("location", "locations") and child.text:
                        location_str = child.text.strip()
                    elif tag == "remote" and child.text:
                        remote_tag = child.text.strip().lower()

                is_remote = remote_tag in ("true", "yes", "1", "fully") or detect_remote(location_str, desc)
                workplace_type = "remote" if is_remote else detect_workplace_type(location_str, desc)
                emp_type = classify_employment_type(f"{title} {desc[:250]}")
                comp_min, comp_max, currency = extract_compensation(desc)
                country = resolve_job_country(location_str, desc) or ""

                job = NormalizedJob(
                    stable_id=f"teamtailor:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.TEAMTAILOR,
                    title=title,
                    company=self.config.name or board,
                    description=desc,
                    employment_type=emp_type,
                    location=location_str,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace_type,
                    compensation_min=comp_min,
                    compensation_max=comp_max,
                    currency=currency,
                    publication_date=(item.findtext("pubDate") or "").strip(),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=link,
                    raw_data={"guid": guid, "title": title, "link": link, "location": location_str},
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Teamtailor RSS item for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
