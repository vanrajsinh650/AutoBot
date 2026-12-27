"""
Personio Public XML Job Feed Adapter.
Endpoint: https://{board_slug}.jobs.personio.de/xml?language=en
"""

from datetime import datetime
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


class PersonioAdapter(BaseJobSourceAdapter):
    """Adapter for fetching public jobs from Personio XML career feeds."""

    BASE_URL = "https://{board}.jobs.personio.de/xml?language=en"

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        try:
            board = validate_board_slug(self.config.board_token_or_slug)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked: Invalid Personio board slug: {e}")
            return []

        url = self.config.base_url or self.BASE_URL.format(board=board)
        xml_text = await fetch_ats_payload(
            url, source_type=SourceType.PERSONIO, label="Personio", board=board, session=session, expect="text"
        )
        if not isinstance(xml_text, str):
            return []

        root = parse_safe_xml(xml_text)
        if root is None:
            return []

        normalized: List[NormalizedJob] = []
        now_iso = datetime.now().isoformat()

        for pos in root.findall(".//position"):
            try:
                job_id = (pos.findtext("id") or "").strip()
                title = (pos.findtext("name") or "").strip()
                if not job_id or not title:
                    continue

                desc_parts: List[str] = []
                for jd in pos.findall("./jobDescriptions/jobDescription"):
                    heading = (jd.findtext("name") or "").strip()
                    body = strip_html(jd.findtext("value") or "")
                    if heading and body:
                        desc_parts.append(f"{heading}\n{body}")
                    elif body:
                        desc_parts.append(body)
                desc = "\n\n".join(desc_parts)

                office = (pos.findtext("office") or "").strip()
                dept = (pos.findtext("department") or "").strip()
                emp_raw = f"{pos.findtext('employmentType') or ''} {pos.findtext('schedule') or ''}"
                emp_type = classify_employment_type(f"{title} {emp_raw}")
                is_remote = detect_remote(office, desc)
                workplace_type = detect_workplace_type(office, desc)
                comp_min, comp_max, currency = extract_compensation(desc)
                country = resolve_job_country(office, desc) or ""

                host_base = f"https://{board}.jobs.personio.de"
                if self.config.base_url and ".jobs.personio.com" in self.config.base_url:
                    host_base = f"https://{board}.jobs.personio.com"
                app_url = f"{host_base}/job/{job_id}"

                job = NormalizedJob(
                    stable_id=f"personio:{board}:{job_id}",
                    source_name=self.config.name,
                    source_type=SourceType.PERSONIO,
                    title=title,
                    company=self.config.name or board,
                    description=desc,
                    employment_type=emp_type,
                    location=office,
                    country=country,
                    is_remote=is_remote,
                    workplace_type=workplace_type,
                    compensation_min=comp_min,
                    compensation_max=comp_max,
                    currency=currency,
                    publication_date=(pos.findtext("createdAt") or "").strip(),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=app_url,
                    raw_data={"id": job_id, "name": title, "office": office, "department": dept},
                )
                job.fingerprint = job.compute_fingerprint()
                normalized.append(job)
            except Exception as exc:
                logger.warning(f"Skipping malformed Personio position for '{board}': {exc}")

        self.is_last_sync_complete = True
        return normalized
