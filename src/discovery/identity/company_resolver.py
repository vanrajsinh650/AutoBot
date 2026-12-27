"""
Canonical company identity resolution with alias handling.
"""

from datetime import datetime
import json
import re
import sqlite3
from urllib.parse import urlparse
import uuid

LEGAL_SUFFIXES = (
    "incorporated",
    "inc",
    "llc",
    "ltd",
    "limited",
    "corp",
    "corporation",
    "gmbh",
    "bv",
    "sas",
    "plc",
    "pvt",
    "pty",
    "co",
    "company",
)

ATS_HOST_SUFFIXES = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "smartrecruiters.com",
    "pinpointhq.com",
    "personio.de",
    "personio.com",
    "teamtailor.com",
    "bamboohr.com",
    "myworkdayjobs.com",
    "workable.com",
    "recruitee.com",
    "rippling.com",
    "breezy.hr",
    "icims.com",
    "oraclecloud.com",
    "successfactors.com",
    "successfactors.eu",
    "jobs2web.com",
    "taleo.net",
    "jobvite.com",
    "applytojob.com",
    "ultipro.com",
    "dayforcehcm.com",
    "adp.com",
    "zohorecruit.com",
    "recruitcrm.io",
)


def normalize_company_name(name: str) -> str:
    """Normalize company display names by stripping legal suffixes and punctuation."""
    clean = re.sub(r"[^a-z0-9\s]", " ", str(name or "").lower()).strip()
    tokens = [t for t in clean.split() if t and t not in LEGAL_SUFFIXES]
    return " ".join(tokens) or re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def normalize_domain(domain_or_url: str) -> str:
    """Extract normalized root domain (ignores ATS-hosted domains)."""
    raw = str(domain_or_url or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        host = (urlparse(raw).hostname or "").lower()
    else:
        host = raw.split("/")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    if any(host == suf or host.endswith("." + suf) for suf in ATS_HOST_SUFFIXES):
        return ""
    return host


class CompanyResolver:
    """Resolves and upserts canonical company identities and aliases."""

    def resolve_or_create(
        self,
        conn: sqlite3.Connection,
        company_name: str,
        domain_or_url: str = "",
        metadata: dict | None = None,
    ) -> str:
        display = str(company_name or "").strip() or "Unknown Employer"
        norm_name = normalize_company_name(display) or "unknown"
        domain = normalize_domain(domain_or_url)
        now = datetime.now().isoformat()

        # 1. Check exact domain match first
        if domain:
            row = conn.execute(
                "SELECT id FROM companies WHERE primary_domain = ? LIMIT 1",
                (domain,),
            ).fetchone()
            if row:
                self._record_alias(conn, row[0], norm_name, domain, now)
                return row[0]

        # 2. Check alias table
        row = conn.execute(
            "SELECT company_id FROM company_aliases WHERE (alias_domain != '' AND alias_domain = ?) OR alias_name = ? LIMIT 1",
            (domain, norm_name),
        ).fetchone()
        if row:
            return row[0]

        # 3. Check normalized name match
        row = conn.execute(
            "SELECT id, primary_domain FROM companies WHERE normalized_name = ? LIMIT 1",
            (norm_name,),
        ).fetchone()
        if row:
            cid = row[0]
            if domain and not row[1]:
                conn.execute(
                    "UPDATE companies SET primary_domain = ?, updated_at = ? WHERE id = ?",
                    (domain, now, cid),
                )
            self._record_alias(conn, cid, norm_name, domain, now)
            return cid

        # 4. Insert canonical company
        cid = str(uuid.uuid4())
        website = f"https://{domain}" if domain else ""
        conn.execute(
            """
            INSERT OR IGNORE INTO companies
                (id, canonical_name, normalized_name, primary_domain, website_url, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, display, norm_name, domain, website, json.dumps(metadata or {}), now, now),
        )
        row = conn.execute(
            "SELECT id FROM companies WHERE normalized_name = ? AND primary_domain = ? LIMIT 1",
            (norm_name, domain),
        ).fetchone()
        resolved_id = row[0] if row else cid
        self._record_alias(conn, resolved_id, norm_name, domain, now)
        return resolved_id

    @staticmethod
    def _record_alias(conn: sqlite3.Connection, company_id: str, alias_name: str, alias_domain: str, now: str) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO company_aliases (company_id, alias_name, alias_domain, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (company_id, alias_name, alias_domain, now),
        )
