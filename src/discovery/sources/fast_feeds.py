"""
Permanently-Free Keyless Fast Feeds Connector (Phase 12 Sub-Hour Discovery).

Integrates permanently free public JSON/RSS feeds:
  - YubHub Schema.org JSON feeds (CC BY 4.0 attribution; direct `x-apply-url` ATS links)
  - Arbeitnow Public Job Board API (EU/Germany keyless JSON, attribution required)
  - Jobs Every Hour (Keyless JSON, attribution required)
  - PickedJobs (15-min keyless JSON feed, retains listing URL)
  - Dev Remotely (15-min keyless JSON feed, retains listing URL)
  - Startup Jobs RSS (20 req/min RSS feed, retains listing URL)
  - Himalayas & Jobicy public feeds (attributed listing URLs, company discovery signals)

Invariants:
- Direct employer ATS URLs (`x-apply-url` / ATS domain detected) enter `FormResolver` normally.
- Aggregator listing URLs NEVER masquerade as direct ATS application forms (`apply_url_hint=""` unless direct ATS URL present).
- Never fabricates missing `posted_at` dates; parses timestamps via UTC-naive `parse_iso_timestamp`.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
import aiohttp

from src.discovery.adapters.base import parse_safe_xml, strip_html
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.verification.freshness_intl import parse_iso_timestamp
from src.discovery.verification.link_security import validate_public_http_url


YUBHUB_FAST_CATEGORIES = ("engineering", "data-science", "it", "design")

FAST_FEED_ENDPOINTS: Dict[str, str] = {
    "yubhub_engineering": "https://feeds.yubhub.co/facet/category/engineering.json",
    "yubhub_data_science": "https://feeds.yubhub.co/facet/category/data-science.json",
    "yubhub_it": "https://feeds.yubhub.co/facet/category/it.json",
    "pickedjobs": "https://pickedjobs.com/feeds/jobs.json",
    "dev_remotely": "https://devremotely.com/feed/jobs.json",
    "jobs_every_hour": "https://jobseveryhour.com/api/v1/latest.json",
    "arbeitnow": "https://www.arbeitnow.com/api/job-board-api",
    "himalayas": "https://himalayas.app/jobs/api?limit=50",
    "jobicy": "https://jobicy.com/api/jobs?count=50",
    "startup_jobs": "https://startup.jobs/feeds/jobs",
    "remote_backend_jobs": "https://www.remotebackendjobs.com/feed.xml",
    "remote_frontend_jobs": "https://www.remotefrontendjobs.com/feed.xml",
    "remote_java_jobs": "https://www.remotejavajobs.com/feed.xml",
}

_AGGREGATOR_HOSTS = (
    "pickedjobs.com",
    "devremotely.com",
    "jobseveryhour.com",
    "arbeitnow.com",
    "himalayas.app",
    "jobicy.com",
    "startup.jobs",
    "yubhub.co",
    "remotebackendjobs.com",
    "remotefrontendjobs.com",
    "remotejavajobs.com",
)


def _is_direct_employer_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = (urlparse(url).hostname or "").lower()
    if any(host == agg or host.endswith(f".{agg}") for agg in _AGGREGATOR_HOSTS):
        return False
    return True


def _extract_domain(url: str) -> str:
    if not url or not url.startswith(("http://", "https://")):
        return ""
    host = (urlparse(url).hostname or "").lower()
    if any(host == agg or host.endswith(f".{agg}") for agg in _AGGREGATOR_HOSTS):
        return ""
    return host.lstrip("www.")


class FastFeedsConnector(BaseDiscoveryConnector):
    """Fetches permanently-free public JSON and RSS feeds for rapid employer and sub-hour discovery."""

    source_id = "fast_feeds"

    def parse_yubhub_payload(self, data: Dict[str, Any], *, feed_id: str = "yubhub") -> Tuple[List[BoardCandidate], List[DiscoveryCandidate]]:
        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        seen_boards: set[tuple[str, str]] = set()
        rights = str(data.get("x-rights") or "Data by YubHub (https://yubhub.co)")
        for idx, item in enumerate(data.get("jobs") or []):
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            apply_raw = str(item.get("x-apply-url") or item.get("url") or "").strip()
            if not title or not apply_raw:
                continue
            org = item.get("hiringOrganization") or {}
            comp_name = str((org.get("name") if isinstance(org, dict) else org) or "").strip()
            comp_site = str(org.get("sameAs") or "") if isinstance(org, dict) else ""
            comp_domain = _extract_domain(comp_site)
            ident = item.get("identifier") or {}
            rec_id = str((ident.get("value") if isinstance(ident, dict) else ident) or f"yh-{idx}")
            posted_at = parse_iso_timestamp(item.get("datePosted"))
            loc_obj = item.get("jobLocation") or {}
            if isinstance(loc_obj, list) and loc_obj:
                loc_obj = loc_obj[0]
            loc = ""
            if isinstance(loc_obj, dict):
                addr = loc_obj.get("address") or {}
                if isinstance(addr, dict):
                    loc = ", ".join(str(addr.get(k) or "").strip() for k in ("addressLocality", "addressCountry") if addr.get(k))
                else:
                    loc = str(loc_obj.get("name") or "")
            det = detect_board_from_url(apply_raw)
            if det.provider != "custom_website" and det.tenant_key and (det.provider, det.tenant_key) not in seen_boards:
                seen_boards.add((det.provider, det.tenant_key))
                boards.append(
                    BoardCandidate(
                        company_name=comp_name or det.tenant_key,
                        company_domain=comp_domain,
                        board_url=det.board_url,
                        api_url=det.api_url,
                        provider=det.provider,
                        tenant_key=det.tenant_key,
                        source_id=feed_id,
                    )
                )
            direct_apply = apply_raw if _is_direct_employer_url(apply_raw) else ""
            jobs.append(
                DiscoveryCandidate(
                    source_id=feed_id,
                    source_record_id=rec_id,
                    company_name=comp_name or det.tenant_key or "Employer",
                    company_domain=comp_domain,
                    title=title,
                    raw_url=str(item.get("url") or apply_raw),
                    apply_url_hint=direct_apply,
                    ats_provider_hint=det.provider if direct_apply else "",
                    ats_tenant_hint=det.tenant_key if direct_apply else "",
                    location=loc,
                    workplace_type="remote" if "remote" in str(item.get("x-work-arrangement") or "").lower() else "on-site",
                    description=strip_html(str(item.get("description") or ""))[:4000],
                    metadata={
                        "posted_at": posted_at,
                        "attribution": rights,
                        "visa_sponsorship_hint": item.get("x-visa-sponsorship"),
                        "work_authorisation": item.get("x-work-authorisation"),
                    },
                )
            )
        return boards, jobs

    def parse_json_feed(self, feed_name: str, data: Dict[str, Any]) -> Tuple[List[BoardCandidate], List[DiscoveryCandidate]]:
        if feed_name.startswith("yubhub"):
            return self.parse_yubhub_payload(data, feed_id=feed_name)

        jobs: List[DiscoveryCandidate] = []
        boards: List[BoardCandidate] = []
        raw_items = data.get("items") or data.get("jobs") or data.get("data") or []
        if not isinstance(raw_items, list):
            return boards, jobs

        for idx, row in enumerate(raw_items):
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or row.get("jobTitle") or "").strip()
            listing_url = str(row.get("url") or row.get("guid") or "").strip()
            if not title or not listing_url:
                continue

            # Extract structured embedded metadata (PickedJobs `_pickedjobs`, DevRemotely `_job`, etc.)
            pj = row.get("_pickedjobs") if isinstance(row.get("_pickedjobs"), dict) else {}
            title_clean = str(pj.get("job_title") or title).strip()
            company = str(
                pj.get("company")
                or row.get("company_name")
                or row.get("companyName")
                or row.get("company")
                or ""
            ).strip()
            if not company and " at " in title_clean:
                company = title_clean.rsplit(" at ", 1)[-1].strip()
                title_clean = title_clean.rsplit(" at ", 1)[0].strip()

            raw_apply = str(row.get("apply_url") or row.get("applicationLink") or "").strip()
            direct_apply = raw_apply if _is_direct_employer_url(raw_apply) else (listing_url if _is_direct_employer_url(listing_url) else "")
            det = detect_board_from_url(direct_apply) if direct_apply else None
            if det and det.provider != "custom_website" and det.tenant_key:
                boards.append(
                    BoardCandidate(
                        company_name=company or det.tenant_key,
                        board_url=det.board_url,
                        api_url=det.api_url,
                        provider=det.provider,
                        tenant_key=det.tenant_key,
                        source_id=feed_name,
                    )
                )

            raw_ts = (
                row.get("date_published")
                or row.get("datePosted")
                or row.get("pubDate")
                or row.get("created_at")
                or row.get("posted")
                or ""
            )
            posted_at = parse_iso_timestamp(raw_ts)
            loc = str(pj.get("location") or row.get("location") or row.get("jobGeo") or "").strip()
            desc = strip_html(str(row.get("description") or row.get("content_text") or row.get("excerpt") or row.get("jobDescription") or ""))[:3000]
            jobs.append(
                DiscoveryCandidate(
                    source_id=feed_name,
                    source_record_id=str(row.get("id") or row.get("slug") or f"{feed_name}-{idx}"),
                    company_name=company or "Employer",
                    title=title_clean,
                    raw_url=listing_url,
                    apply_url_hint=direct_apply,
                    ats_provider_hint=det.provider if det else "",
                    ats_tenant_hint=det.tenant_key if det else "",
                    location=loc,
                    workplace_type="remote" if (row.get("remote") is True or "remote" in loc.lower() or "remote" in str(pj.get("work_arrangement") or "").lower()) else "on-site",
                    description=desc,
                    signal_kind="job_posting" if direct_apply else "hiring_announcement",
                    metadata={
                        "posted_at": posted_at,
                        "attribution": f"Discovered via {feed_name}",
                        "aggregator_url": listing_url,
                    },
                )
            )
        return boards, jobs

    def parse_rss_feed(self, feed_name: str, xml_text: str) -> List[DiscoveryCandidate]:
        root = parse_safe_xml(xml_text)
        if root is None:
            return []
        jobs: List[DiscoveryCandidate] = []
        for idx, item in enumerate(root.findall(".//item")):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub = parse_iso_timestamp(item.findtext("pubDate") or "")
            desc = strip_html(item.findtext("description") or "")[:2500]
            if not title or not link:
                continue
            company = "Startup Employer"
            m = re.search(r"\bat\s+([A-Z][\w\s&.-]{1,40})$", title)
            if m:
                company = m.group(1).strip()
            jobs.append(
                DiscoveryCandidate(
                    source_id=feed_name,
                    source_record_id=(item.findtext("guid") or link)[:128],
                    company_name=company,
                    title=title,
                    raw_url=link,
                    apply_url_hint="",
                    description=desc,
                    signal_kind="hiring_announcement",
                    metadata={"posted_at": pub, "attribution": f"Data via {feed_name}"},
                )
            )
        return jobs

    async def discover(
        self,
        *,
        feeds: Optional[List[str]] = None,
        session: Optional[aiohttp.ClientSession] = None,
        timeout_sec: float = 25.0,
    ) -> ConnectorResult:
        selected = feeds or list(FAST_FEED_ENDPOINTS.keys())
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(headers={"User-Agent": "AutoBot/2.5 (PermanentFreeFeed)"})

        all_boards: List[BoardCandidate] = []
        all_jobs: List[DiscoveryCandidate] = []
        feed_stats: Dict[str, Any] = {}

        async def _fetch_one(name: str) -> None:
            url = FAST_FEED_ENDPOINTS.get(name)
            if not url:
                return
            try:
                validate_public_http_url(url, allow_http=False)
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
                    if resp.status != 200:
                        feed_stats[name] = {"status": f"http_{resp.status}"}
                        return
                    text = await resp.text(errors="replace")
                    if name == "startup_jobs" or text.lstrip().startswith("<"):
                        j = self.parse_rss_feed(name, text)
                        all_jobs.extend(j)
                        feed_stats[name] = {"status": "ok", "jobs": len(j), "boards": 0}
                    else:
                        payload = json.loads(text)
                        b, j = self.parse_json_feed(name, payload)
                        all_boards.extend(b)
                        all_jobs.extend(j)
                        feed_stats[name] = {"status": "ok", "jobs": len(j), "boards": len(b)}
            except Exception as exc:
                feed_stats[name] = {"status": f"error:{type(exc).__name__}"}

        try:
            await asyncio.gather(*(_fetch_one(n) for n in selected))
        finally:
            if owns and not session.closed:
                await session.close()

        return ConnectorResult(
            source_id=self.source_id,
            boards=all_boards,
            jobs=all_jobs,
            status="ok",
            message=json.dumps(feed_stats),
            records_consumed=len(all_jobs) + len(all_boards),
        )
