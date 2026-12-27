"""
National Incremental Job Streams & Public Open-Data Connectors (CC0 / Permissive).

Implements:
  - JobTechSwedenConnector: Sweden JobStream v2 (`jobstream.api.jobtechdev.se/v2/stream`, CC0, keyless, sub-hour incremental stream + `removed: true` closing + `application_details.url` direct links)
  - JobAdLinksConnector: Sweden JobAd Links (`links.api.jobtechdev.se/joblinks`, employer career discovery retaining source links)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any, Dict, List, Optional
import aiohttp

from src.discovery.adapters.base import strip_html
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.verification.freshness_intl import parse_iso_timestamp
from src.discovery.verification.link_security import validate_public_http_url


class JobTechSwedenConnector(BaseDiscoveryConnector):
    """
    Official Swedish Public Employment Service JobStream v2 API connector (CC0, $0, keyless).
    Supports incremental `updated-after` windows, epoch-ms UTC timestamps, direct employer
    `application_details.url` extraction, and `removed: true` closure handling.
    """

    source_id = "jobtech_se_stream"
    stream_url = "https://jobstream.api.jobtechdev.se/v2/stream"

    def parse_stream_ads(
        self,
        ads: List[Dict[str, Any]],
        *,
        conn: Optional[sqlite3.Connection] = None,
    ) -> tuple[List[BoardCandidate], List[DiscoveryCandidate], int]:
        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        seen_boards: set[tuple[str, str]] = set()
        closed_count = 0

        for idx, ad in enumerate(ads or []):
            if not isinstance(ad, dict):
                continue
            ad_id = str(ad.get("id") or "").strip()
            if not ad_id:
                continue

            # Process removed/closed vacancies cleanly against canonical_jobs
            if ad.get("removed") is True:
                if conn is not None:
                    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
                    cur = conn.execute(
                        """
                        UPDATE canonical_jobs
                        SET job_status = 'CLOSED',
                            application_status = 'EXPIRED',
                            closed_at = CASE WHEN closed_at = '' THEN ? ELSE closed_at END,
                            updated_at = ?
                        WHERE (ats_provider = 'jobtech_se' AND ats_job_id = ?)
                           OR job_id IN (
                               SELECT job_id FROM canonical_job_sources
                               WHERE source_id = 'jobtech_se_stream' AND source_record_id = ?
                           )
                        """,
                        (now_iso, now_iso, ad_id, f"jobtech_se:{ad_id}"),
                    )
                    closed_count += cur.rowcount
                continue

            title = str(ad.get("headline") or "").strip()
            if not title:
                continue

            app_det = ad.get("application_details") if isinstance(ad.get("application_details"), dict) else {}
            direct_url = str(app_det.get("url") or "").strip()
            webpage_url = str(ad.get("webpage_url") or f"https://arbetsformedlingen.se/platsbanken/annonser/{ad_id}").strip()

            emp = ad.get("employer") if isinstance(ad.get("employer"), dict) else {}
            comp_name = str(emp.get("name") or emp.get("workplace") or "Swedish Employer").strip()
            comp_site = str(emp.get("url") or "").strip()

            addr = ad.get("workplace_address") if isinstance(ad.get("workplace_address"), dict) else {}
            loc_parts = [str(addr.get(k) or "").strip() for k in ("city", "municipality", "country") if addr.get(k)]
            loc = ", ".join(loc_parts) or "Sweden"

            desc_obj = ad.get("description") if isinstance(ad.get("description"), dict) else {}
            desc_raw = str(desc_obj.get("text") or desc_obj.get("text_formatted") or "")
            desc = strip_html(desc_raw)[:4000]

            # Prefer epoch-ms UTC `timestamp` when available, else parse `publication_date`
            pub_iso = parse_iso_timestamp(ad.get("timestamp")) or parse_iso_timestamp(ad.get("publication_date"))
            expires_iso = parse_iso_timestamp(ad.get("application_deadline"))

            target_apply = direct_url if direct_url.startswith(("http://", "https://")) else ""
            det = detect_board_from_url(target_apply or webpage_url)
            if target_apply and det.provider != "custom_website" and det.tenant_key and (det.provider, det.tenant_key) not in seen_boards:
                seen_boards.add((det.provider, det.tenant_key))
                boards.append(
                    BoardCandidate(
                        company_name=comp_name,
                        company_domain=comp_site,
                        board_url=det.board_url,
                        api_url=det.api_url,
                        provider=det.provider,
                        tenant_key=det.tenant_key,
                        source_id=self.source_id,
                    )
                )

            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=f"jobtech_se:{ad_id}",
                    company_name=comp_name,
                    company_domain=comp_site,
                    title=title,
                    raw_url=webpage_url,
                    apply_url_hint=target_apply,
                    ats_provider_hint=det.provider if (target_apply and det.provider != "custom_website") else "jobtech_se",
                    ats_tenant_hint=det.tenant_key if (target_apply and det.provider != "custom_website") else "platsbanken",
                    ats_job_id_hint=ad_id,
                    location=loc,
                    country="Sweden",
                    description=desc,
                    signal_kind="job_posting" if target_url_is_employer(target_apply) else "hiring_announcement",
                    metadata={
                        "posted_at": pub_iso,
                        "expires_at": expires_iso,
                        "license": "CC0-1.0",
                        "attribution": "Arbetsformedlingen JobStream (CC0)",
                    },
                )
            )
        return boards, jobs, closed_count

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        lookback_minutes: int = 45,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            validate_public_http_url(self.stream_url, allow_http=False)
            since = (datetime.now(timezone.utc) - timedelta(minutes=max(5, lookback_minutes))).strftime("%Y-%m-%dT%H:%M:%S")
            owns = session is None
            if owns:
                session = aiohttp.ClientSession(headers={"User-Agent": "AutoBot/2.5 (JobTech-CC0)"})
            try:
                async with session.get(
                    self.stream_url,
                    params={"updated-after": since},
                    timeout=aiohttp.ClientTimeout(total=22),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    records = await resp.json()
            finally:
                if owns and not session.closed:
                    await session.close()

        boards, jobs, closed_cnt = self.parse_stream_ads(records if isinstance(records, list) else [], conn=conn)
        return ConnectorResult(
            source_id=self.source_id,
            boards=boards,
            jobs=jobs,
            status="ok",
            message=json.dumps({"ads_scanned": len(records or []), "boards": len(boards), "jobs": len(jobs), "closed": closed_cnt}),
            records_consumed=len(jobs),
        )


def target_url_is_employer(url: str) -> bool:
    return bool(url and url.startswith(("http://", "https://")) and "arbetsformedlingen.se" not in url.lower())


class JobAdLinksConnector(BaseDiscoveryConnector):
    """Swedish JobAd Links (`links.api.jobtechdev.se/joblinks`) employer discovery connector."""

    source_id = "jobadlinks_se"
    endpoint_url = "https://links.api.jobtechdev.se/joblinks"

    async def discover(
        self,
        *,
        query: str = "software OR python OR engineer",
        limit: int = 25,
        records: Optional[List[Dict[str, Any]]] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            validate_public_http_url(self.endpoint_url, allow_http=False)
            owns = session is None
            if owns:
                session = aiohttp.ClientSession(headers={"User-Agent": "AutoBot/2.5 (JobAdLinks)"})
            try:
                async with session.get(
                    self.endpoint_url,
                    params={"q": query, "limit": min(50, max(1, limit))},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("hits", [])
            finally:
                if owns and not session.closed:
                    await session.close()

        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, hit in enumerate(records or []):
            if not isinstance(hit, dict):
                continue
            title = str(hit.get("headline") or "").strip()
            links = hit.get("source_links") or []
            primary_link = str((links[0].get("url") if isinstance(links[0], dict) else "") or "").strip() if links else ""
            if not title or not primary_link:
                continue
            emp = hit.get("employer") if isinstance(hit.get("employer"), dict) else {}
            comp = str(emp.get("name") or "Swedish Employer").strip()
            det = detect_board_from_url(primary_link)
            if det.provider != "custom_website" and det.tenant_key:
                boards.append(
                    BoardCandidate(
                        company_name=comp,
                        board_url=det.board_url,
                        api_url=det.api_url,
                        provider=det.provider,
                        tenant_key=det.tenant_key,
                        source_id=self.source_id,
                    )
                )
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(hit.get("id") or f"jl-{idx}"),
                    company_name=comp,
                    title=title,
                    raw_url=primary_link,
                    apply_url_hint="",  # JobAd Links requests retaining originating source links
                    location="Sweden",
                    country="Sweden",
                    description=str(hit.get("brief") or "")[:3000],
                    signal_kind="hiring_announcement",
                    metadata={
                        "posted_at": parse_iso_timestamp(hit.get("publication_date")),
                        "attribution": "JobTech JobAd Links (https://links.api.jobtechdev.se)",
                    },
                )
            )
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(jobs))
