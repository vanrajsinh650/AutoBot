"""
CareerScout & JobScrapper Style Domain-to-Career-Page & ATS Discovery Engine.
Takes company domains, probes localized career URLs & navigation links,
detects ATS scripts/iframes/redirects, and emits verified BoardCandidate records.
"""

from typing import Any, List, Optional
from urllib.parse import urljoin
import aiohttp
from bs4 import BeautifulSoup

from src.discovery.adapters.custom_site import LOCALIZED_CAREER_PATHS
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult
from src.discovery.verification.link_security import validate_public_http_url


def detect_ats_links_in_html(html: str, base_url: str) -> List[str]:
    """Find candidate career and ATS URLs inside HTML anchors, iframes, and scripts."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    found: List[str] = []
    seen: set[str] = set()

    for tag in soup.find_all(["a", "iframe", "script"]):
        raw = tag.get("href") or tag.get("src") or ""
        if not raw:
            continue
        full = urljoin(base_url, str(raw).strip())
        if not full.startswith(("http://", "https://")) or full in seen:
            continue
        board = detect_board_from_url(full)
        text = tag.get_text(" ", strip=True).lower() if tag.name == "a" else ""
        if board.provider != "custom_website" or any(p.strip("/") in full.lower() or p.strip("/") in text for p in LOCALIZED_CAREER_PATHS):
            seen.add(full)
            found.append(full)
    return found


class CareerScoutConnector(BaseDiscoveryConnector):
    """Discovers company career pages and underlying ATS platforms from company domains."""

    source_id = "careerscout"

    async def discover(
        self,
        *,
        domains: Optional[List[str]] = None,
        html_by_url: Optional[dict[str, str]] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ConnectorResult:
        boards: List[BoardCandidate] = []
        seen_keys: set[tuple[str, str]] = set()

        # Offline / fixture HTML map support
        for page_url, html in (html_by_url or {}).items():
            for link in detect_ats_links_in_html(html, page_url):
                detected = detect_board_from_url(link)
                key = (detected.provider, detected.tenant_key)
                if key not in seen_keys:
                    seen_keys.add(key)
                    boards.append(
                        BoardCandidate(
                            company_name=detected.tenant_key,
                            company_domain=page_url,
                            board_url=detected.board_url or link,
                            api_url=detected.api_url,
                            provider=detected.provider,
                            tenant_key=detected.tenant_key,
                            source_id=self.source_id,
                        )
                    )

        if domains:
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                for dom in domains:
                    home = f"https://{dom}" if "://" not in dom else dom
                    try:
                        validate_public_http_url(home, allow_http=False)
                    except Exception:
                        continue
                    candidate_urls = [home] + [urljoin(home.rstrip("/") + "/", p.lstrip("/")) for p in LOCALIZED_CAREER_PATHS[:4]]
                    for target in candidate_urls:
                        try:
                            async with session.get(target, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=True) as resp:
                                if resp.status != 200:
                                    continue
                                final_u = str(resp.url)
                                detected_final = detect_board_from_url(final_u)
                                if detected_final.provider != "custom_website":
                                    key = (detected_final.provider, detected_final.tenant_key)
                                    if key not in seen_keys:
                                        seen_keys.add(key)
                                        boards.append(
                                            BoardCandidate(
                                                company_name=dom,
                                                company_domain=dom,
                                                board_url=detected_final.board_url,
                                                api_url=detected_final.api_url,
                                                provider=detected_final.provider,
                                                tenant_key=detected_final.tenant_key,
                                                source_id=self.source_id,
                                            )
                                        )
                                    break
                                html = await resp.text(errors="replace")
                                for link in detect_ats_links_in_html(html, final_u):
                                    det = detect_board_from_url(link)
                                    key = (det.provider, det.tenant_key)
                                    if key not in seen_keys:
                                        seen_keys.add(key)
                                        boards.append(
                                            BoardCandidate(
                                                company_name=dom,
                                                company_domain=dom,
                                                board_url=det.board_url or link,
                                                api_url=det.api_url,
                                                provider=det.provider,
                                                tenant_key=det.tenant_key,
                                                source_id=self.source_id,
                                            )
                                        )
                        except Exception:
                            continue
            finally:
                if close_sess and not session.closed:
                    await session.close()

        return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))


class JobScrapperConnector(CareerScoutConnector):
    """Company website and career-page detection connector (JobScrapper workflow)."""

    source_id = "jobscrapper"
