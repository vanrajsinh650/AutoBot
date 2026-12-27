"""
Optional asynchronous company enrichment.
Missing enrichment metadata never blocks publication of a verified job.
Never invents missing industry, HQ country, or size values.
"""

from __future__ import annotations

from datetime import datetime
import json
import re
import sqlite3
from typing import Any, Dict, Optional
import aiohttp
from bs4 import BeautifulSoup

from src.discovery.security import SSRFValidationError
from src.discovery.verification.link_security import validate_public_http_url


def enrich_company_optional(conn: sqlite3.Connection, company_id: str, details: Dict[str, Any]) -> None:
    """Safely merge optional company details into dedicated columns and companies.metadata_json."""
    row = conn.execute(
        "SELECT metadata_json, industry, hq_country, company_size, career_page_url, ats_provider, website_url "
        "FROM companies WHERE id = ?",
        (company_id,),
    ).fetchone()
    if not row:
        return
    try:
        current = json.loads(row[0] or "{}")
    except Exception:
        current = {}
    clean = {k: v for k, v in details.items() if v is not None and v != ""}
    current.update(clean)
    now = datetime.now().isoformat()
    current["enriched_at"] = now

    industry = str(clean.get("industry") or row[1] or "")[:120]
    hq_country = str(clean.get("hq_country") or clean.get("country") or row[2] or "")[:80]
    company_size = str(clean.get("company_size") or clean.get("size") or row[3] or "")[:60]
    career_page_url = str(clean.get("career_page_url") or row[4] or "")[:400]
    ats_provider = str(clean.get("ats_provider") or row[5] or "")[:60]
    website_url = str(clean.get("website_url") or row[6] or "")[:400]
    last_synced_at = str(clean.get("last_synced_at") or now)

    conn.execute(
        """
        UPDATE companies
        SET metadata_json = ?,
            industry = ?,
            hq_country = ?,
            company_size = ?,
            career_page_url = ?,
            ats_provider = ?,
            website_url = ?,
            last_synced_at = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            json.dumps(current),
            industry,
            hq_country,
            company_size,
            career_page_url,
            ats_provider,
            website_url,
            last_synced_at,
            now,
            company_id,
        ),
    )


async def fetch_public_company_metadata(
    website_or_career_url: str,
    *,
    session: Optional[aiohttp.ClientSession] = None,
) -> Dict[str, Any]:
    """Fetch public Schema.org/OpenGraph company metadata without inventing missing values."""
    if not website_or_career_url:
        return {}
    try:
        safe_url = validate_public_http_url(website_or_career_url, allow_http=False)
    except SSRFValidationError:
        return {}

    owns_session = session is None
    if owns_session:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    try:
        async with session.get(safe_url, headers={"User-Agent": "AutoBot-Discovery/2.3"}) as resp:
            if resp.status != 200 or "html" not in (resp.content_type or "").lower():
                return {}
            html = await resp.text(errors="ignore")
    except Exception:
        return {}
    finally:
        if owns_session:
            await session.close()

    details: Dict[str, Any] = {}
    soup = BeautifulSoup(html[:120000], "html.parser")
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            data = json.loads(script.string or "{}")
        except Exception:
            continue
        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            otype = str(obj.get("@type") or "").lower()
            if "organization" in otype or "corporation" in otype or "company" in otype:
                if obj.get("industry"):
                    details["industry"] = str(obj["industry"])[:120]
                emp = obj.get("numberOfEmployees")
                if isinstance(emp, dict) and emp.get("value"):
                    details["company_size"] = str(emp["value"])[:60]
                elif isinstance(emp, (int, str)) and str(emp).strip():
                    details["company_size"] = str(emp).strip()[:60]
                addr = obj.get("address")
                if isinstance(addr, dict) and addr.get("addressCountry"):
                    c = addr["addressCountry"]
                    details["hq_country"] = str(c.get("name") if isinstance(c, dict) else c)[:80]
    meta_desc = soup.find("meta", attrs={"name": re.compile(r"^(description|og:description)$", re.I)})
    if meta_desc and meta_desc.get("content"):
        details["summary"] = str(meta_desc["content"])[:240]
    return details


def sync_company_summary_fields(conn: sqlite3.Connection, limit: int = 1000) -> int:
    """Backfill career_page_url, ats_provider, and last_synced_at for canonical companies from verified boards/jobs."""
    cur = conn.execute(
        """
        UPDATE companies
        SET career_page_url = COALESCE(
                NULLIF(career_page_url, ''),
                (SELECT board_url FROM ats_boards ab WHERE ab.company_id = companies.id AND ab.board_url != '' LIMIT 1),
                ''
            ),
            ats_provider = COALESCE(
                NULLIF(ats_provider, ''),
                (SELECT provider FROM ats_boards ab WHERE ab.company_id = companies.id LIMIT 1),
                ''
            ),
            last_synced_at = COALESCE(
                NULLIF(last_synced_at, ''),
                (SELECT MAX(last_verified_at) FROM ats_boards ab WHERE ab.company_id = companies.id),
                ''
            )
        WHERE career_page_url = '' OR ats_provider = ''
        """,
    )
    return cur.rowcount
