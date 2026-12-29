"""
Base Job Source Adapter and normalization helpers.
"""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Mapping
import html
import json
import re
from typing import Any, Dict, List, Optional
import xml.etree.ElementTree as ET

import aiohttp
from src.discovery.adapters.throttle import cooling, defer, request_count
from bs4 import BeautifulSoup

from src.discovery.models import EmploymentType, JobSourceConfig, NormalizedJob, SourceType
from src.discovery.security import (
    MAX_RESPONSE_BYTES,
    SSRFValidationError,
    safe_read_json,
    safe_read_text,
    validate_ats_url,
)
from src.discovery.verification.link_security import validate_public_http_url
from src.utils.logger import logger


_BLOCK_TAG_RE = re.compile(r"<(?:br|p|div|li|h[1-6]|tr)\b[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def strip_html(raw_html: str) -> str:
    """Safely strip HTML tags and decode entities into clean plain text without event-loop BeautifulSoup overhead."""
    if not raw_html:
        return ""
    # Fast compiled-regex stripper avoids blocking the asyncio loop with pure-Python BeautifulSoup trees on huge ATS payloads
    text = _BLOCK_TAG_RE.sub("\n", raw_html)
    text = _ANY_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in text.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return _MULTI_NL_RE.sub("\n\n", joined).strip()


def classify_employment_type(text: str) -> EmploymentType:
    """Infer employment type from title, commitment, or description."""
    lower = text.lower()
    if any(k in lower for k in ["intern", "internship", "co-op", "trainee", "student"]):
        return EmploymentType.INTERNSHIP
    if any(k in lower for k in ["contract", "contractor", "freelance", "temp", "temporary"]):
        return EmploymentType.CONTRACT
    if any(k in lower for k in ["part-time", "part time"]):
        return EmploymentType.PART_TIME
    if any(k in lower for k in ["full-time", "full time", "permanent", "regular"]):
        return EmploymentType.FULL_TIME
    return EmploymentType.FULL_TIME


def detect_remote(location_str: str, text: str = "") -> bool:
    """Determine if a job allows remote work."""
    comb = f"{location_str} {text}".lower()
    return any(k in comb for k in ["remote", "anywhere", "work from home", "wfh", "telecommute"])


def detect_workplace_type(location_str: str, text: str = "") -> str:
    """
    Classify workplace model: 'remote', 'hybrid', or 'on-site'.
    """
    comb = f"{location_str} {text}".lower()
    if "hybrid" in comb:
        return "hybrid"
    if detect_remote(location_str, text):
        return "remote"
    return "on-site"


def extract_compensation(text: str) -> tuple[Optional[float], Optional[float], str]:
    """
    Extract minimum compensation, maximum compensation, and currency symbol/code.
    Handles ranges like $120,000 - $160,000, 15 - 20 LPA, €80k - €110k, etc.
    """
    if not text:
        return None, None, ""

    # Detect currency
    currency = ""
    if "$" in text or "usd" in text.lower():
        currency = "USD"
    elif "€" in text or "eur" in text.lower():
        currency = "EUR"
    elif "£" in text or "gbp" in text.lower():
        currency = "GBP"
    elif "₹" in text or "inr" in text.lower() or "lpa" in text.lower():
        currency = "INR"

    # Match LPA (e.g., "15 - 20 LPA", "12 LPA")
    lpa_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*lpa", text, re.IGNORECASE)
    if lpa_match:
        return float(lpa_match.group(1)) * 100000, float(lpa_match.group(2)) * 100000, "INR"

    single_lpa = re.search(r"(\d+(?:\.\d+)?)\s*lpa", text, re.IGNORECASE)
    if single_lpa:
        val = float(single_lpa.group(1)) * 100000
        return val, val, "INR"

    # Match standard dollar/euro amounts e.g. "$120,000 - $160,000" or "$120k - $160k"
    range_match = re.search(
        r"[\$€£]?\s*(\d{2,3}(?:,\d{3})+|\d{2,3}k|\d{4,6})\s*(?:-|to)\s*[\$€£]?\s*(\d{2,3}(?:,\d{3})+|\d{2,3}k|\d{4,6})",
        text,
        re.IGNORECASE,
    )
    if range_match:
        def _parse(val_str: str) -> float:
            clean = val_str.lower().replace(",", "").replace("$", "").replace("€", "").replace("£", "").strip()
            if clean.endswith("k"):
                return float(clean[:-1]) * 1000.0
            return float(clean)

        try:
            return _parse(range_match.group(1)), _parse(range_match.group(2)), currency or "USD"
        except Exception:
            pass

    return None, None, currency


class BaseJobSourceAdapter(ABC):
    """Abstract interface for all job discovery source adapters."""

    def __init__(self, config: JobSourceConfig):
        self.config = config
        self.is_last_sync_complete: bool = False
        self.last_not_modified: bool = False
        self.response_etag: str = ""
        self.response_last_modified: str = ""
        self._conditional_headers: Dict[str, str] = {}

    @abstractmethod
    async def fetch_jobs(self, session: Optional[Any] = None) -> List[NormalizedJob]:
        """Fetch and normalize job postings from this source."""
        pass

    async def fetch_jobs_detailed(
        self, session: Optional[Any] = None
    ) -> tuple[List[NormalizedJob], bool]:
        """
        Fetch and normalize jobs, returning (jobs, is_complete).
        is_complete indicates whether the response represents an authoritative,
        complete sync of the board without truncated pages or network aborts.
        """
        jobs = await self.fetch_jobs(session=session)
        return jobs, getattr(self, "is_last_sync_complete", True)


def parse_safe_xml(xml_text: str) -> Optional[ET.Element]:
    """Parse XML/RSS text while rejecting DOCTYPE/ENTITY declarations."""
    if not xml_text:
        return None
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
        logger.warning("[discovery] Rejected XML payload containing DOCTYPE/ENTITY declaration.")
        return None
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning(f"[discovery] Failed to parse XML payload: {exc}")
        return None


async def fetch_ats_payload(
    url: str,
    *,
    source_type: SourceType,
    label: str,
    board: str,
    session: Optional[aiohttp.ClientSession] = None,
    expect: str = "json",
    method: str = "GET",
    json_body: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    allow_redirects: bool = False,
    adapter: Optional[BaseJobSourceAdapter] = None,
) -> Optional[Any]:
    """Validate an ATS/career URL, fetch it with retries, and read JSON or text safely."""
    try:
        if source_type == SourceType.CUSTOM_WEBSITE:
            validate_public_http_url(url, allow_http=False)
        else:
            validate_ats_url(url, expected_source_type=source_type)
    except SSRFValidationError as e:
        logger.error(f"[discovery]SSRF Blocked: Invalid {label} destination '{url}': {e}")
        return None

    close_session = session is None
    if session is None:
        session = aiohttp.ClientSession()

    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Encoding": "gzip, deflate",
    }
    if expect == "json":
        headers["Accept"] = "application/json, text/plain, */*"
    if adapter is not None and method.upper() == "GET":
        adapter.last_not_modified = False
        adapter.response_etag = ""
        adapter.response_last_modified = ""
        if getattr(adapter, "_conditional_headers", None):
            headers.update(adapter._conditional_headers)
    if extra_headers:
        headers.update(extra_headers)
    timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_read=15)

    try:
        for attempt in range(2):
            try:
                req_fn = session.post if method.upper() == "POST" else session.get
                kwargs: Dict[str, Any] = {"headers": headers, "timeout": timeout, "allow_redirects": allow_redirects}
                if method.upper() == "POST" and json_body is not None:
                    kwargs["json"] = json_body
                if cooling(url):
                    return None
                request_count.set(request_count.get()+1)
                async with req_fn(url, **kwargs) as resp:
                    if resp.status == 304:
                        if adapter is not None:
                            adapter.last_not_modified = True
                        return None
                    if resp.status == 429:
                        if defer(url, resp.headers.get("Retry-After") if isinstance(resp.headers, Mapping) else None, 60 if attempt else None):
                            return None
                        retry_after = 1.5
                        logger.warning(f"Rate limit HTTP 429 from {label} for '{board}'. Respecting backoff ({retry_after}s).")
                        if attempt == 0:
                            await asyncio.sleep(retry_after)
                            continue
                        return None
                    if resp.status in (500, 502, 503, 504):
                        logger.warning(
                            f"Transient HTTP {resp.status} from {label} for '{board}'. Attempt {attempt + 1}/2."
                        )
                        if attempt == 0:
                            await asyncio.sleep(0.5)
                            continue
                        return None
                    if resp.status != 200:
                        logger.warning(f"{label} returned HTTP {resp.status} for board '{board}'")
                        return None
                    if adapter is not None:
                        hdrs = getattr(resp, "headers", None)
                        if isinstance(hdrs, Mapping):
                            adapter.response_etag = str(hdrs.get("ETag") or "").strip()
                            adapter.response_last_modified = str(hdrs.get("Last-Modified") or "").strip()
                    if expect == "text":
                        return await safe_read_text(resp, MAX_RESPONSE_BYTES)
                    return await safe_read_json(resp, MAX_RESPONSE_BYTES)
            except SSRFValidationError as e:
                logger.error(f"[discovery]{label} response for '{board}' SSRF/size violation: {e}")
                return None
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"Network error querying {label} for '{board}': {e}. Attempt {attempt + 1}/2.")
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                return None
            except Exception as e:
                logger.error(f"Failed to query {label} for '{board}': {e}")
                return None
    finally:
        if close_session and not session.closed:
            await session.close()

    return None


def extract_schema_org_job_postings(raw_html: str, page_url: str = "") -> List[Dict[str, Any]]:
    """
    Extract schema.org/JobPosting objects from JSON-LD <script> tags and Microdata attributes.
    Used by CustomSiteAdapter and enterprise career-site fallbacks without spending AI tokens.
    """
    if not raw_html:
        return []
    soup = BeautifulSoup(raw_html, "html.parser")
    results: List[Dict[str, Any]] = []

    def _collect(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                _collect(item)
        elif isinstance(obj, dict):
            obj_type = obj.get("@type")
            types = [obj_type] if isinstance(obj_type, str) else (obj_type if isinstance(obj_type, list) else [])
            if any(str(t).lower() == "jobposting" for t in types):
                results.append(obj)
            if "@graph" in obj:
                _collect(obj["@graph"])

    for script in soup.find_all("script", {"type": "application/ld+json"}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json:
            continue
        try:
            _collect(json.loads(raw_json))
        except Exception:
            continue

    for block in soup.find_all(attrs={"itemtype": re.compile(r"schema\.org/JobPosting", re.I)}):
        item: Dict[str, Any] = {"@type": "JobPosting"}
        for prop_el in block.find_all(attrs={"itemprop": True}):
            prop = str(prop_el.get("itemprop") or "").strip()
            val = prop_el.get("content") or prop_el.get("href") or prop_el.get_text(" ", strip=True)
            if prop and val:
                item[prop] = val
        if page_url and "url" not in item:
            item["url"] = page_url
        if item.get("title") or item.get("name"):
            results.append(item)

    return results
