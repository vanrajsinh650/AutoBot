"""
Phase 4 External Job, Company Intelligence, and Search API Connectors.
All paid connectors default to zero spend and pause automatically when
credentials are missing or free/budget quotas are reached.
"""

import json
import os
import sqlite3
from typing import Any, Dict, List, Optional
import aiohttp

from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.sources.external_apis.budget import BudgetGuard
from src.discovery.verification.link_security import validate_public_http_url


class BaseBudgetedAPIConnector(BaseDiscoveryConnector):
    credential_env: str = ""
    endpoint_url: str = ""

    def _get_api_key(self) -> str:
        return os.environ.get(self.credential_env, "").strip() if self.credential_env else ""

    def _preflight(
        self,
        conn: Optional[sqlite3.Connection],
        requested_records: int,
        require_key: bool = True,
    ) -> Optional[ConnectorResult]:
        if require_key and not self._get_api_key():
            return ConnectorResult(
                source_id=self.source_id,
                status="skipped_credentials",
                message=f"Missing {self.credential_env}; connector paused safely.",
            )
        if conn is not None:
            ok, reason = BudgetGuard().can_consume(conn, self.source_id, requested_records=requested_records)
            if not ok:
                return ConnectorResult(source_id=self.source_id, status="skipped_budget", message=reason)
        return None


class HeadcountLabsConnector(BaseBudgetedAPIConnector):
    """Primary external jobs API (100,000 free records/month, ODbL attribution)."""

    source_id = "headcount_labs"
    credential_env = "HEADCOUNT_LABS_API_KEY"
    endpoint_url = "https://api.headcountlabs.com/v1/jobs"
    changes_url = "https://api.headcountlabs.com/v1/jobs/changes"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        limit: int = 100,
        posted_since: str = "",
        use_changes: bool = False,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=limit, require_key=True)
            if blocked:
                return blocked
            target = self.changes_url if use_changes else self.endpoint_url
            validate_public_http_url(target)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization": f"Bearer {self._get_api_key()}"}
                qs = f"limit={limit}"
                if posted_since:
                    qs += f"&posted_since={posted_since}"
                async with session.get(
                    f"{target}?{qs}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("data", []))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            # Even with fixture records, respect explicit budget guard if conn is passed
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("job_url") or row.get("url") or row.get("apply_url") or "").strip()
            title = str(row.get("title") or "").strip()
            if not title or not url:
                continue
            det = detect_board_from_url(str(row.get("apply_url") or url))
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"hcl-{idx}"),
                    company_name=str(row.get("company_name") or row.get("employer") or det.tenant_key),
                    company_domain=str(row.get("company_domain") or ""),
                    title=title,
                    raw_url=url,
                    apply_url_hint=str(row.get("apply_url") or ""),
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    ats_job_id_hint=str(row.get("ats_job_id") or ""),
                    requisition_id_hint=str(row.get("requisition_id") or ""),
                    location=str(row.get("location") or ""),
                    description=str(row.get("description") or ""),
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))




class TheirStackConnector(BaseBudgetedAPIConnector):
    """Secondary company intelligence & job API (350 recurring free credits/month)."""

    source_id = "theirstack"
    credential_env = "THEIRSTACK_API_KEY"
    endpoint_url = "https://api.theirstack.com/v1/jobs/search"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        limit: int = 25,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=limit, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization": f"Bearer {self._get_api_key()}", "Content-Type": "application/json"}
                async with session.post(
                    self.endpoint_url,
                    headers=headers,
                    json={"limit": limit, "posted_at_max_age_days": 7},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("data", [])
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("final_url") or row.get("url") or row.get("source_url") or "").strip()
            title = str(row.get("job_title") or row.get("title") or "").strip()
            if not title or not url:
                continue
            det = detect_board_from_url(url)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"ts-{idx}"),
                    company_name=str(row.get("company") or row.get("company_name") or det.tenant_key),
                    company_domain=str(row.get("company_domain") or ""),
                    title=title,
                    raw_url=url,
                    apply_url_hint=str(row.get("final_url") or ""),
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    description=str(row.get("description") or ""),
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))




class FantasticJobsConnector(BaseBudgetedAPIConnector):
    source_id = "fantastic_jobs"
    credential_env = "FANTASTIC_JOBS_API_KEY"
    endpoint_url = "https://api.fantastic.jobs/v1/jobs"

    async def discover(self, *, conn: Optional[sqlite3.Connection] = None, records: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=10, require_key=True)
            if blocked:
                return blocked
            return ConnectorResult(self.source_id, status="skipped_budget", message="Optional paid connector requires explicit live query configuration.")
        blocked = self._preflight(conn, requested_records=len(records), require_key=False)
        if blocked:
            return blocked
        jobs = [
            DiscoveryCandidate(
                source_id=self.source_id,
                source_record_id=str(r.get("id") or i),
                company_name=str(r.get("organization") or r.get("company") or "Unknown"),
                title=str(r.get("title") or ""),
                raw_url=str(r.get("url") or ""),
                apply_url_hint=str(r.get("url") or ""),
            )
            for i, r in enumerate(records)
            if r.get("title") and r.get("url")
        ]
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))




class PredictLeadsConnector(BaseBudgetedAPIConnector):
    source_id = "predictleads"
    credential_env = "PREDICTLEADS_API_KEY"

    async def discover(self, *, conn: Optional[sqlite3.Connection] = None, records: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=10, require_key=True)
            return blocked or ConnectorResult(self.source_id, status="skipped_budget", message="Optional paid connector inactive by default.")
        blocked = self._preflight(conn, requested_records=len(records), require_key=False)
        if blocked:
            return blocked
        jobs = [
            DiscoveryCandidate(
                source_id=self.source_id,
                source_record_id=str(r.get("id") or i),
                company_name=str(r.get("company") or "Unknown"),
                title=str(r.get("title") or ""),
                raw_url=str(r.get("url") or ""),
            )
            for i, r in enumerate(records)
            if r.get("title") and r.get("url")
        ]
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))


class CoresignalConnector(BaseBudgetedAPIConnector):
    source_id = "coresignal"
    credential_env = "CORESIGNAL_API_KEY"

    async def discover(self, *, conn: Optional[sqlite3.Connection] = None, records: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=10, require_key=True)
            return blocked or ConnectorResult(self.source_id, status="skipped_budget", message="Optional paid connector inactive by default.")
        blocked = self._preflight(conn, requested_records=len(records), require_key=False)
        if blocked:
            return blocked
        jobs = [
            DiscoveryCandidate(
                source_id=self.source_id,
                source_record_id=str(r.get("id") or i),
                company_name=str(r.get("company_name") or "Unknown"),
                title=str(r.get("title") or ""),
                raw_url=str(r.get("url") or ""),
            )
            for i, r in enumerate(records)
            if r.get("title") and r.get("url")
        ]
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))


class _SearchDiscoveryConnector(BaseBudgetedAPIConnector):
    """Shared base for Brave Search, Tavily, Firecrawl, and Apify URL/board discovery."""

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        urls: Optional[List[str]] = None,
        **kwargs: Any,
    ) -> ConnectorResult:
        if urls is None:
            blocked = self._preflight(conn, requested_records=1, require_key=True)
            return blocked or ConnectorResult(self.source_id, status="skipped_budget", message="Requires explicit query invocation.")
        blocked = self._preflight(conn, requested_records=len(urls), require_key=False)
        if blocked:
            return blocked
        boards: List[BoardCandidate] = []
        for u in urls:
            det = detect_board_from_url(u)
            boards.append(
                BoardCandidate(
                    company_name=det.tenant_key,
                    board_url=det.board_url or u,
                    api_url=det.api_url,
                    provider=det.provider,
                    tenant_key=det.tenant_key,
                    source_id=self.source_id,
                )
            )
        if conn is not None and boards:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(boards))
        return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))


class BraveSearchConnector(_SearchDiscoveryConnector):
    source_id = "brave_search"
    credential_env = "BRAVE_SEARCH_API_KEY"


class TavilyConnector(_SearchDiscoveryConnector):
    source_id = "tavily"
    credential_env = "TAVILY_API_KEY"


class FirecrawlConnector(_SearchDiscoveryConnector):
    source_id = "firecrawl"
    credential_env = "FIRECRAWL_API_KEY"


class ApifyConnector(_SearchDiscoveryConnector):
    source_id = "apify"
    credential_env = "APIFY_API_TOKEN"


class CareerSitesJobSpyConnector(_SearchDiscoveryConnector):
    source_id = "career_sites_for_jobspy"
    credential_env = "APIFY_API_TOKEN"


class HirebaseConnector(BaseBudgetedAPIConnector):
    """Permanently free recurring API (1,000 jobs/month, no card required)."""

    source_id = "hirebase"
    credential_env = "HIREBASE_API_KEY"
    endpoint_url = "https://api.hirebase.org/v2/jobs/search"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        limit: int = 50,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=limit, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"x-api-key": self._get_api_key(), "Content-Type": "application/json"}
                async with session.post(
                    self.endpoint_url,
                    headers=headers,
                    json={"size": min(100, limit)},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("results", payload.get("data", [])))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("application_link") or row.get("apply_url") or row.get("job_url") or row.get("url") or "").strip()
            title = str(row.get("job_title") or row.get("title") or "").strip()
            if not title or not url:
                continue
            det = detect_board_from_url(url)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("_id") or row.get("id") or f"hb-{idx}"),
                    company_name=str(row.get("company_name") or det.tenant_key),
                    company_domain=str(row.get("company_domain") or ""),
                    title=title,
                    raw_url=url,
                    apply_url_hint=url,
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    description=str(row.get("description") or ""),
                    metadata={"posted_at": str(row.get("date_posted") or row.get("posted_at") or "")},
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))




class CareerAmplifierConnector(BaseBudgetedAPIConnector):
    """Permanently free tier (5,000 credits = 100k jobs/mo; personal use only unless paid plan)."""

    source_id = "career_amplifier"
    credential_env = "CAREER_AMPLIFIER_API_KEY"
    endpoint_url = "https://careeramplifier.com/api/v1/jobs/search"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        first_seen_within_minutes: int = 60,
        limit: int = 100,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=max(1, limit // 20), require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization": f"Bearer {self._get_api_key()}"}
                params = {"first_seen_within_minutes": max(5, int(first_seen_within_minutes)), "limit": min(100, limit)}
                async with session.get(
                    self.endpoint_url,
                    headers=headers,
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("results", payload.get("data", [])))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("apply_url") or row.get("job_url") or row.get("url") or "").strip()
            title = str(row.get("title") or "").strip()
            if not title or not url:
                continue
            det = detect_board_from_url(url)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"ca-{idx}"),
                    company_name=str(row.get("company_name") or row.get("company") or det.tenant_key),
                    company_domain=str(row.get("company_domain") or ""),
                    title=title,
                    raw_url=url,
                    apply_url_hint=url,
                    ats_provider_hint=str(row.get("ats_provider") or det.provider),
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    description=str(row.get("description") or ""),
                    metadata={"posted_at": str(row.get("posted_at") or row.get("first_seen_at") or ""), "license_tier": "personal_free"},
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))




class SerpAPIConnector(BaseBudgetedAPIConnector):
    """Permanently free Google Search / Google Jobs connector (250 free searches/mo)."""

    source_id = "serpapi"
    credential_env = "SERPAPI_API_KEY"
    endpoint_url = "https://serpapi.com/search.json"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        query: str = 'site:jobs.ashbyhq.com OR site:jobs.lever.co OR site:job-boards.greenhouse.io "Software Engineer"',
        tbs: str = "qdr:d",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=1, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                params = {"engine": "google", "q": query, "tbs": tbs, "num": 20, "api_key": self._get_api_key()}
                async with session.get(self.endpoint_url, params=params, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("organic_results") or payload.get("jobs_results") or []
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=1, require_key=False)
            if blocked:
                return blocked

        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("link") or row.get("share_link") or row.get("url") or "").strip()
            title = str(row.get("title") or "").strip()
            if not url:
                continue
            det = detect_board_from_url(url)
            boards.append(
                BoardCandidate(
                    company_name=str(row.get("company_name") or det.tenant_key),
                    board_url=det.board_url or url,
                    api_url=det.api_url,
                    provider=det.provider,
                    tenant_key=det.tenant_key,
                    source_id=self.source_id,
                )
            )
            if title:
                jobs.append(
                    DiscoveryCandidate(
                        source_id=self.source_id,
                        source_record_id=f"serp-{idx}",
                        company_name=str(row.get("company_name") or det.tenant_key),
                        title=title,
                        raw_url=url,
                        ats_provider_hint=det.provider,
                        ats_tenant_hint=det.tenant_key,
                        description=str(row.get("snippet") or row.get("description") or ""),
                    )
                )
        if conn is not None and (boards or jobs):
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs) or len(boards))
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(jobs) or len(boards))


class TechmapConnector(BaseBudgetedAPIConnector):
    """Techmap / JobDataFeeds RapidAPI Basic tier (hard-capped at 900/mo to prevent RapidAPI overage billing)."""

    source_id = "techmap"
    credential_env = "TECHMAP_RAPIDAPI_KEY"
    MAX_SAFE_RECORDS_PER_MONTH = 900

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=10, require_key=True)
            return blocked or ConnectorResult(self.source_id, status="skipped_budget", message="Requires explicit RapidAPI Basic query call.")
        if len(records) > self.MAX_SAFE_RECORDS_PER_MONTH:
            records = records[: self.MAX_SAFE_RECORDS_PER_MONTH]
        blocked = self._preflight(conn, requested_records=len(records), require_key=False)
        if blocked:
            return blocked
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            url = str(row.get("url") or row.get("applyUrl") or "").strip()
            title = str(row.get("title") or row.get("name") or "").strip()
            if not title or not url:
                continue
            det = detect_board_from_url(url)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"tm-{idx}"),
                    company_name=str(row.get("company") or det.tenant_key),
                    title=title,
                    raw_url=url,
                    apply_url_hint=url,
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    metadata={"posted_at": str(row.get("dateCreated") or row.get("posted_at") or "")},
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))


class JobvettaConnector(BaseBudgetedAPIConnector):
    """Jobvetta forever-free API (25 requests/UTC day, direct employer apply_url)."""

    source_id = "jobvetta"
    credential_env = "JOBVETTA_API_KEY"
    endpoint_url = "https://www.jobvetta.com/api/v1/jobs"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        limit: int = 25,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=limit, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"X-API-Key": self._get_api_key()}
                async with session.get(
                    f"{self.endpoint_url}?limit={min(50, max(1, limit))}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("data", []))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            apply_u = str(row.get("apply_url") or row.get("url") or "").strip()
            title = str(row.get("title") or "").strip()
            if not title or not apply_u:
                continue
            det = detect_board_from_url(apply_u)
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(row.get("id") or f"jv-{idx}"),
                    company_name=str(row.get("company") or row.get("company_name") or det.tenant_key),
                    title=title,
                    raw_url=str(row.get("url") or apply_u),
                    apply_url_hint=apply_u,
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    metadata={"posted_at": str(row.get("posted_at") or row.get("date_posted") or "")},
                )
            )
        if conn is not None and jobs:
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs))
        return ConnectorResult(self.source_id, jobs=jobs, status="ok", records_consumed=len(jobs))


class ActiveVacanciesConnector(BaseBudgetedAPIConnector):
    """Active Vacancies forever-free key (50 requests/day, up to 50 career-site jobs/request)."""

    source_id = "active_vacancies"
    credential_env = "ACTIVE_VACANCIES_API_KEY"
    endpoint_url = "https://activevacancies.com/api/v1/jobs"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        query: str = "software engineer",
        limit: int = 50,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=limit, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization": f"Bearer {self._get_api_key()}"}
                async with session.get(
                    self.endpoint_url,
                    params={"q": query, "limit": min(50, max(1, limit))},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("data", []))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        boards: List[BoardCandidate] = []
        for idx, row in enumerate(records or []):
            apply_u = str(row.get("apply_url") or row.get("url") or "").strip()
            title = str(row.get("title") or "").strip()
            if not title or not apply_u:
                continue
            det = detect_board_from_url(apply_u)
            if det.provider != "custom_website" and det.tenant_key:
                boards.append(
                    BoardCandidate(
                        company_name=str(row.get("company_name") or row.get("company") or det.tenant_key),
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
                    source_record_id=str(row.get("id") or f"av-{idx}"),
                    company_name=str(row.get("company_name") or row.get("company") or det.tenant_key),
                    title=title,
                    raw_url=str(row.get("url") or apply_u),
                    apply_url_hint=apply_u,
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(row.get("location") or ""),
                    metadata={"posted_at": str(row.get("posted_at") or row.get("created_at") or "")},
                )
            )
        if conn is not None and (jobs or boards):
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=len(jobs) or len(boards))
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(jobs) or len(boards))


class ApiShConnector(BaseBudgetedAPIConnector):
    """API.SH Career Pages ATS detector (1,000 free API calls/month forever; resolves unknown domains to ATS boards)."""

    source_id = "api_sh"
    credential_env = "APISH_API_KEY"
    endpoint_url = "https://api.sh/jobs/v1/ats"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        target_url: str = "",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        if records is None:
            blocked = self._preflight(conn, requested_records=1, require_key=True)
            if blocked:
                return blocked
            if not target_url:
                return ConnectorResult(self.source_id, status="error", message="target_url required")
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers = {"Authorization": f"Bearer {self._get_api_key()}"}
                async with session.get(
                    self.endpoint_url,
                    params={"url": target_url},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    payload = await resp.json()
                    records = payload.get("jobs", payload.get("data", []))
                    if isinstance(payload, dict) and payload.get("ats_url") and not records:
                        records = [{"url": payload["ats_url"], "company": payload.get("company", ""), "title": ""}]
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(records or []):
            apply_u = str(row.get("apply_url") or row.get("url") or "").strip()
            if not apply_u:
                continue
            det = detect_board_from_url(apply_u)
            if det.provider != "custom_website" and det.tenant_key:
                boards.append(
                    BoardCandidate(
                        company_name=str(row.get("company") or det.tenant_key),
                        board_url=det.board_url,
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
                        source_record_id=str(row.get("id") or f"apish-{idx}"),
                        company_name=str(row.get("company") or det.tenant_key),
                        title=title,
                        raw_url=apply_u,
                        apply_url_hint=apply_u,
                        ats_provider_hint=det.provider,
                        ats_tenant_hint=det.tenant_key,
                        location=str(row.get("location") or ""),
                        metadata={"posted_at": str(row.get("posted_at") or row.get("datePosted") or "")},
                    )
                )
        if conn is not None and (jobs or boards):
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=max(1, len(jobs)))
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=max(1, len(jobs)) if (jobs or boards) else 0)


class NavNorwayConnector(BaseBudgetedAPIConnector):
    """NAV Arbeidsplassen Public Stilling Feed (Norway; free Bearer consumer token + ETag / If-Modified-Since)."""

    source_id = "nav_norway"
    credential_env = "NAV_API_TOKEN"
    endpoint_url = "https://pam-stilling-feed.ekstern.dev.nav.no/api/v1/feed"

    async def discover(
        self,
        *,
        conn: Optional[sqlite3.Connection] = None,
        records: Optional[List[Dict[str, Any]]] = None,
        etag: str = "",
        last_modified: str = "",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        next_etag = etag
        next_last_mod = last_modified
        if records is None:
            blocked = self._preflight(conn, requested_records=1, require_key=True)
            if blocked:
                return blocked
            validate_public_http_url(self.endpoint_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                headers: Dict[str, str] = {
                    "Authorization": f"Bearer {self._get_api_key()}",
                    "Accept": "application/json",
                }
                if etag:
                    headers["If-None-Match"] = etag
                if last_modified:
                    headers["If-Modified-Since"] = last_modified
                async with session.get(
                    self.endpoint_url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status == 304:
                        return ConnectorResult(
                            self.source_id,
                            status="not_modified",
                            message=json.dumps({"etag": etag, "last_modified": last_modified}),
                        )
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    next_etag = str(resp.headers.get("ETag") or etag)
                    next_last_mod = str(resp.headers.get("Last-Modified") or last_modified)
                    payload = await resp.json()
                    records = payload.get("items", payload.get("content", payload.get("jobs", [])))
            finally:
                if close_sess and not session.closed:
                    await session.close()
        else:
            blocked = self._preflight(conn, requested_records=len(records), require_key=False)
            if blocked:
                return blocked

        jobs: List[DiscoveryCandidate] = []
        boards: List[BoardCandidate] = []
        seen_boards: set[tuple[str, str]] = set()
        for idx, row in enumerate(records or []):
            if not isinstance(row, dict):
                continue
            item = row.get("_feed_entry", row) if isinstance(row.get("_feed_entry"), dict) else row
            ad = item.get("ad_content") if isinstance(item.get("ad_content"), dict) else item
            title = str(item.get("title") or ad.get("title") or "").strip()
            apply_u = str(
                ad.get("applicationUrl")
                or ad.get("sourceurl")
                or item.get("url")
                or item.get("id")
                or ""
            ).strip()
            if not title or not apply_u.startswith(("http://", "https://")):
                continue
            employer = ad.get("employer") if isinstance(ad.get("employer"), dict) else {}
            company_name = str(employer.get("name") or item.get("company") or "NAV Employer").strip()
            det = detect_board_from_url(apply_u)
            if det.provider != "custom_website" and det.tenant_key and (det.provider, det.tenant_key) not in seen_boards:
                seen_boards.add((det.provider, det.tenant_key))
                boards.append(
                    BoardCandidate(
                        company_name=company_name,
                        board_url=det.board_url or apply_u,
                        api_url=det.api_url,
                        provider=det.provider,
                        tenant_key=det.tenant_key,
                        career_site_key=det.career_site_key,
                        source_id=self.source_id,
                    )
                )
            jobs.append(
                DiscoveryCandidate(
                    source_id=self.source_id,
                    source_record_id=str(item.get("id") or f"nav-{idx}"),
                    company_name=company_name,
                    title=title,
                    raw_url=str(item.get("url") or apply_u),
                    apply_url_hint=apply_u,
                    ats_provider_hint=det.provider,
                    ats_tenant_hint=det.tenant_key,
                    location=str(item.get("location") or "Norway"),
                    metadata={
                        "posted_at": str(item.get("date_modified") or item.get("published") or ""),
                        "source_classification": "official_national_feed",
                        "etag": next_etag,
                        "last_modified": next_last_mod,
                    },
                )
            )
        if conn is not None and (jobs or boards):
            BudgetGuard().record_usage(conn, self.source_id, records_retrieved=max(1, len(jobs)))
        return ConnectorResult(
            self.source_id,
            boards=boards,
            jobs=jobs,
            status="ok",
            records_consumed=max(1, len(jobs)) if (jobs or boards) else 0,
            message=json.dumps({"etag": next_etag, "last_modified": next_last_mod}),
        )
