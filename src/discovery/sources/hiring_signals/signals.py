"""
Phase 6 Hiring Signals & Additional Source Connectors.
Clearly separates confirmed job postings (`signal_kind='job_posting'`) from
general hiring announcements (`signal_kind='hiring_announcement'`).
"""

import os
import re
from typing import Any, Dict, List, Optional
import aiohttp

from src.browser.linkedin_apply_extractor import decode_linkedin_apply_url
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.verification.employer_verification import is_aggregator_url
from src.discovery.verification.link_security import validate_public_http_url

URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)


def _extract_urls(text: str) -> List[str]:
    return [u.rstrip(".,;:)") for u in URL_EXTRACT_RE.findall(text or "")]


class HackerNewsConnector(BaseDiscoveryConnector):
    """Official Hacker News Firebase API Who Is Hiring parser."""

    source_id = "hacker_news"
    ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"

    async def discover(
        self,
        *,
        comments: Optional[List[Dict[str, Any]]] = None,
        thread_id: Optional[int] = None,
        session: Optional[aiohttp.ClientSession] = None,
        max_items: int = 30,
    ) -> ConnectorResult:
        items = comments
        if items is None and thread_id:
            url = self.ITEM_URL.format(item_id=thread_id)
            validate_public_http_url(url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    thread = await resp.json()
                    kids = (thread.get("kids") or [])[:max_items]
                    items = []
                    for kid in kids:
                        async with session.get(self.ITEM_URL.format(item_id=kid), timeout=aiohttp.ClientTimeout(total=10)) as c_resp:
                            if c_resp.status == 200:
                                c_data = await c_resp.json()
                                if isinstance(c_data, dict):
                                    items.append(c_data)
            finally:
                if close_sess and not session.closed:
                    await session.close()

        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, comment in enumerate(items or []):
            text = str(comment.get("text") or "").strip()
            if not text:
                continue
            header = text.split("\n", 1)[0]
            company = header.split("|", 1)[0].strip()[:80] or "HN Employer"
            urls = _extract_urls(text)
            for u in urls:
                det = detect_board_from_url(u)
                if det.provider != "custom_website":
                    boards.append(
                        BoardCandidate(
                            company_name=company,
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
                        source_record_id=str(comment.get("id") or f"hn-{idx}-{u}"),
                        company_name=company,
                        title=header[:120],
                        raw_url=u,
                        ats_provider_hint=det.provider,
                        ats_tenant_hint=det.tenant_key,
                        description=text[:1500],
                        signal_kind="hiring_announcement",
                    )
                )
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(jobs))


class _URLSignalConnector(BaseDiscoveryConnector):
    """Shared connector for YC, GitHub hiring repos, Reddit, NCS India, University, VC portfolios & blogs."""

    default_signal_kind: str = "hiring_announcement"

    async def discover(
        self,
        *,
        records: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> ConnectorResult:
        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("url") or row.get("careers_url") or row.get("apply_url") or "").strip()
            if not url.startswith(("http://", "https://")):
                continue
            det = detect_board_from_url(url)
            company = str(row.get("company") or row.get("name") or det.tenant_key).strip()
            boards.append(
                BoardCandidate(
                    company_name=company,
                    company_domain=str(row.get("domain") or ""),
                    board_url=det.board_url or url,
                    api_url=det.api_url,
                    provider=det.provider,
                    tenant_key=det.tenant_key,
                    source_id=self.source_id,
                )
            )
            title = str(row.get("title") or "").strip()
            if title:
                jobs.append(
                    DiscoveryCandidate(
                        source_id=self.source_id,
                        source_record_id=str(row.get("id") or f"{self.source_id}-{idx}"),
                        company_name=company,
                        company_domain=str(row.get("domain") or ""),
                        title=title,
                        raw_url=url,
                        apply_url_hint=str(row.get("apply_url") or ""),
                        ats_provider_hint=det.provider,
                        ats_tenant_hint=det.tenant_key,
                        location=str(row.get("location") or ""),
                        description=str(row.get("description") or ""),
                        signal_kind=str(row.get("signal_kind") or self.default_signal_kind),
                    )
                )
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(records or []))


class YCombinatorConnector(_URLSignalConnector):
    source_id = "ycombinator"


class GitHubHiringConnector(_URLSignalConnector):
    source_id = "github_hiring"


class RedditHiringConnector(_URLSignalConnector):
    source_id = "reddit_hiring"


class IndiaGovPortalConnector(_URLSignalConnector):
    source_id = "ncs_india"
    default_signal_kind = "job_posting"


class UniversityPortalConnector(_URLSignalConnector):
    source_id = "university_portals"
    default_signal_kind = "job_posting"


class VenturePortfolioConnector(_URLSignalConnector):
    source_id = "vc_portfolios"


class CompanyBlogConnector(_URLSignalConnector):
    source_id = "company_blogs"


class USAJobsConnector(BaseDiscoveryConnector):
    """Official US Federal USAJOBS API connector (requires USAJOBS_API_KEY + User-Agent email)."""

    source_id = "usajobs"
    ENDPOINT = "https://data.usajobs.gov/api/search"

    async def discover(
        self,
        *,
        records: Optional[List[Dict[str, Any]]] = None,
        keyword: str = "software engineer",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        api_key = os.environ.get("USAJOBS_API_KEY", "").strip()
        user_email = os.environ.get("USAJOBS_USER_AGENT", "").strip()
        if records is None:
            if not api_key or not user_email:
                return ConnectorResult(
                    self.source_id,
                    status="skipped_credentials",
                    message="Missing USAJOBS_API_KEY or USAJOBS_USER_AGENT.",
                )
            validate_public_http_url(self.ENDPOINT)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization-Key": api_key, "User-Agent": user_email}
                async with session.get(
                    f"{self.ENDPOINT}?Keyword={keyword}&ResultsPerPage=25",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = [
                        item.get("MatchedObjectDescriptor", {})
                        for item in payload.get("SearchResult", {}).get("SearchResultItems", [])
                    ]
            finally:
                if close_sess and not session.closed:
                    await session.close()

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            title = str(row.get("PositionTitle") or "").strip()
            apply_uris = row.get("ApplyURI") or []
            apply_url = str(apply_uris[0] if isinstance(apply_uris, list) and apply_uris else row.get("PositionURI") or "").strip()
            pos_uri = str(row.get("PositionURI") or apply_url).strip()
            if not title or not pos_uri:
                continue
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("PositionID") or f"usajobs-{idx}"),
                    company_name=str(row.get("OrganizationName") or "US Federal Government"),
                    title=title,
                    raw_url=pos_uri,
                    apply_url_hint=apply_url,
                    ats_provider_hint="custom_website",
                    ats_job_id_hint=str(row.get("PositionID") or ""),
                    location=str(row.get("PositionLocationDisplay") or ""),
                    signal_kind="job_posting",
                )
            )
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))


class PortalExternalLinksConnector(BaseDiscoveryConnector):
    """
    Extracts external employer ATS links from permitted LinkedIn/Indeed/Glassdoor/
    Google Jobs/Naukri/JobSpy discovery payloads. Never treats aggregator URLs as
    verified official application forms.
    """

    source_id = "portal_links"

    async def discover(self, *, records: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> ConnectorResult:
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            portal_url = str(row.get("portal_url") or row.get("url") or "").strip()
            raw_ext = str(row.get("external_apply_url") or row.get("apply_url") or "").strip()
            decoded_ext = decode_linkedin_apply_url(raw_ext) or raw_ext
            if decoded_ext and is_aggregator_url(decoded_ext):
                decoded_ext = ""

            title = str(row.get("title") or "").strip()
            company = str(row.get("company") or "Unknown Employer").strip()
            if not title or not (decoded_ext or portal_url):
                continue

            det = detect_board_from_url(decoded_ext or portal_url)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"portal-{idx}"),
                    company_name=company,
                    title=title,
                    raw_url=portal_url or decoded_ext,
                    apply_url_hint=decoded_ext,
                    ats_provider_hint=det.provider if decoded_ext else "",
                    ats_tenant_hint=det.tenant_key if decoded_ext else "",
                    location=str(row.get("location") or ""),
                    description=str(row.get("description") or ""),
                    signal_kind="job_posting",
                )
            )
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))
