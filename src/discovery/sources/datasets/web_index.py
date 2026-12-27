"""
Internet-Scale Discovery Indexes:
- Common Crawl CDX & Columnar Index (used ONLY to discover ATS board URLs, never as open-job proof)
- Web Data Commons schema.org/JobPosting discovery
"""

import json
from typing import Any, Dict, List, Optional
import aiohttp

from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult
from src.discovery.verification.link_security import validate_public_http_url


class CommonCrawlConnector(BaseDiscoveryConnector):
    """Polite rate-limited Common Crawl CDX board-URL discovery connector."""

    source_id = "common_crawl"
    CDX_TEMPLATE = "https://index.commoncrawl.org/{collection}-index?url={pattern}&output=json&limit={limit}"

    async def discover(
        self,
        *,
        patterns: Optional[List[str]] = None,
        collection: str = "CC-MAIN-2026-30",
        limit: int = 50,
        cdx_lines: Optional[List[str]] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        boards: List[BoardCandidate] = []
        seen: set[tuple[str, str]] = set()

        lines = list(cdx_lines or [])
        if not lines and patterns:
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                for pat in patterns:
                    url = self.CDX_TEMPLATE.format(collection=collection, pattern=pat, limit=limit)
                    validate_public_http_url(url)
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        if resp.status == 503:
                            return ConnectorResult(self.source_id, boards=boards, status="error", message="Common Crawl rate limited (HTTP 503)")
                        if resp.status == 200:
                            text = await resp.text()
                            lines.extend(text.splitlines())
            finally:
                if close_sess and not session.closed:
                    await session.close()

        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                raw_url = str(obj.get("url") or "").strip()
            except Exception:
                raw_url = line
            if not raw_url.startswith(("http://", "https://")):
                continue
            detected = detect_board_from_url(raw_url)
            key = (detected.provider, detected.tenant_key)
            if key not in seen:
                seen.add(key)
                boards.append(
                    BoardCandidate(
                        company_name=detected.tenant_key,
                        board_url=detected.board_url or raw_url,
                        api_url=detected.api_url,
                        provider=detected.provider,
                        tenant_key=detected.tenant_key,
                        source_id=self.source_id,
                    )
                )

        return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))


class WebDataCommonsConnector(BaseDiscoveryConnector):
    """Extracts career domains containing schema.org/JobPosting from Web Data Commons records."""

    source_id = "web_data_commons"

    async def discover(self, *, records: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> ConnectorResult:
        boards: List[BoardCandidate] = []
        seen: set[tuple[str, str]] = set()
        for row in records or []:
            page_url = str(row.get("url") or row.get("page_url") or "").strip()
            if not page_url.startswith(("http://", "https://")):
                continue
            detected = detect_board_from_url(page_url)
            key = (detected.provider, detected.tenant_key)
            if key not in seen:
                seen.add(key)
                boards.append(
                    BoardCandidate(
                        company_name=str(row.get("company") or detected.tenant_key),
                        company_domain=str(row.get("domain") or ""),
                        board_url=detected.board_url or page_url,
                        api_url=detected.api_url,
                        provider=detected.provider,
                        tenant_key=detected.tenant_key,
                        source_id=self.source_id,
                    )
                )
        return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))
