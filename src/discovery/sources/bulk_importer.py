"""
Phase 9 Streaming, Checkpointed Bulk Dataset & Hiring Signal Importer.

Streams full datasets line-by-line (never loading multi-hundred-MB files into RAM),
normalizes & deduplicates ATS board identities BEFORE scheduling crawl tasks,
records exact per-source counts in `ingestion_checkpoints`, and safely resumes on interruption.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse
import uuid

import aiohttp

from src.discovery.identity.board_resolver import BoardIdentity, detect_board_from_url
from src.discovery.identity.company_resolver import normalize_company_name, normalize_domain
from src.discovery.sources.datasets.career_scout import CareerScoutConnector, JobScrapperConnector, detect_ats_links_in_html
from src.discovery.sources.datasets.catalog import (
    AtsScrapersConnector,
    JobBoardsRepoConnector,
    LastRoundConnector,
    OpenApplyConnector,
    OpenAtsFeedConnector,
    OpenJobsDataConnector,
)
from src.discovery.sources.hiring_signals.signals import PortalExternalLinksConnector, URL_EXTRACT_RE
from src.storage.db import get_db_connection, get_db_path, init_db
from src.utils.logger import logger


# Providers supported by live ATS adapters -> auto-registered into job_sources for scheduled syncing
SUPPORTED_ADAPTER_PROVIDERS = {
    "greenhouse", "lever", "ashby", "smartrecruiters", "pinpoint", "personio",
    "teamtailor", "bamboohr", "workable", "recruitee", "rippling", "breezy",
    "icims", "oracle_recruiting", "sap_successfactors", "taleo", "jobvite",
    "jazzhr", "ukg", "dayforce", "adp_recruiting", "zoho_recruit", "recruit_crm",
    "workday",
    # Phase 11 permanently free public ATS platforms (56 ATS enum types total)
    "peopleforce", "manatal", "talexio", "jibe", "eightfold", "careerplug",
    "loxo", "applicantpro", "clearcompany", "freshteam", "avature", "careerspage",
    "applicantai", "gem", "join", "jobaps", "paylocity", "paycom", "brassring",
    "talentlyft", "getro", "softgarden", "dvinci", "trakstar", "homerun",
    "dover", "comeet", "talentreef", "paycor", "hirehive", "paradox", "sagehr",
    "pyjamahr", "gohire", "acquiretm",
}

BATCH_SIZE = 5000


class BulkDatasetImporter:
    """
    Streams full datasets & hiring signals into canonical `companies`, `ats_boards`,
    `job_sources` (for supported adapters), `crawl_tasks`, and `ingestion_checkpoints`.
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_db_path()
        init_db(self.db_path)

    def _load_caches(self, conn: sqlite3.Connection) -> tuple[dict[tuple[str, str], str], dict[str, str], set[tuple[str, str, str]]]:
        comp_by_key: dict[tuple[str, str], str] = {}
        comp_by_domain: dict[str, str] = {}
        for cid, norm_name, domain in conn.execute("SELECT id, normalized_name, primary_domain FROM companies"):
            comp_by_key[(norm_name, domain or "")] = cid
            if domain and domain not in comp_by_domain:
                comp_by_domain[domain] = cid

        existing_boards: set[tuple[str, str, str]] = set(
            (p, t, s) for p, t, s in conn.execute("SELECT provider, tenant_key, career_site_key FROM ats_boards")
        )
        return comp_by_key, comp_by_domain, existing_boards

    def _record_checkpoint(
        self,
        conn: sqlite3.Connection,
        *,
        source_id: str,
        cursor: str,
        total_processed: int,
        imported: int,
        rejected: int,
        duplicate: int,
        verified: int = 0,
        unresolved: int = 0,
        last_status: str = "ok",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        now = datetime.now().isoformat()
        conn.execute(
            """
            INSERT INTO ingestion_checkpoints (
                source_id, cursor_or_offset, etag, total_processed, imported_count,
                rejected_count, duplicate_count, verified_count, unresolved_count,
                stats_json, last_status, updated_at
            ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                cursor_or_offset = excluded.cursor_or_offset,
                total_processed = excluded.total_processed,
                imported_count = excluded.imported_count,
                rejected_count = excluded.rejected_count,
                duplicate_count = excluded.duplicate_count,
                verified_count = excluded.verified_count,
                unresolved_count = excluded.unresolved_count,
                stats_json = excluded.stats_json,
                last_status = excluded.last_status,
                updated_at = excluded.updated_at
            """,
            (
                source_id,
                str(cursor),
                total_processed,
                imported,
                rejected,
                duplicate,
                verified,
                unresolved,
                json.dumps(extra or {}),
                last_status,
                now,
            ),
        )
        conn.execute(
            "UPDATE source_registry SET last_run_at = ?, last_status = ?, updated_at = ? WHERE source_id = ?",
            (now, last_status, now, source_id),
        )

    def _ingest_board_stream(
        self,
        source_id: str,
        rows_iter: Iterable[Dict[str, Any]],
        *,
        register_job_sources: bool = True,
        queue_crawl_tasks: bool = True,
    ) -> Dict[str, Any]:
        """Stream candidate board dicts in batched 5,000-row transactions with deduplication & checkpoints."""
        total = 0
        imported = 0
        duplicates = 0
        rejected = 0
        companies_created = 0

        with get_db_connection(self.db_path) as conn:
            comp_by_key, comp_by_domain, existing_boards = self._load_caches(conn)
            now = datetime.now().isoformat()

            comp_batch: list[tuple] = []
            board_batch: list[tuple] = []
            js_batch: list[tuple] = []
            crawl_batch: list[tuple] = []
            comp_update_batch: list[tuple] = []

            def _flush() -> None:
                if comp_batch:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO companies (
                            id, canonical_name, normalized_name, primary_domain, website_url,
                            metadata_json, created_at, updated_at, industry, hq_country, company_size,
                            career_page_url, ats_provider, last_synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', '', ?, ?, ?)
                        """,
                        comp_batch,
                    )
                    comp_batch.clear()
                if board_batch:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO ats_boards (
                            id, company_id, provider, tenant_key, career_site_key,
                            board_url, api_url, status, last_verified_at, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', '', ?)
                        """,
                        board_batch,
                    )
                    board_batch.clear()
                if js_batch:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO job_sources (
                            name, source_type, board_token_or_slug, base_url, is_active, created_at
                        ) VALUES (?, ?, ?, ?, 1, ?)
                        """,
                        js_batch,
                    )
                    js_batch.clear()
                if crawl_batch:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO crawl_tasks (
                            task_type, target_key, target_url, priority, status, attempts,
                            next_run_at, created_at, updated_at
                        ) VALUES ('board_sync', ?, ?, ?, 'pending', 0, ?, ?, ?)
                        """,
                        crawl_batch,
                    )
                    crawl_batch.clear()
                if comp_update_batch:
                    conn.executemany(
                        """
                        UPDATE companies
                        SET metadata_json = CASE WHEN metadata_json = '{}' AND ? != '{}' THEN ? ELSE metadata_json END,
                            website_url = CASE WHEN website_url = '' AND ? != '' THEN ? ELSE website_url END,
                            career_page_url = CASE WHEN career_page_url = '' AND ? != '' THEN ? ELSE career_page_url END,
                            ats_provider = CASE WHEN ats_provider = '' AND ? != '' THEN ? ELSE ats_provider END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        comp_update_batch,
                    )
                    comp_update_batch.clear()
                self._record_checkpoint(
                    conn,
                    source_id=source_id,
                    cursor=str(total),
                    total_processed=total,
                    imported=imported,
                    rejected=rejected,
                    duplicate=duplicates,
                    last_status="ok",
                )
                conn.commit()

            for item in rows_iter:
                total += 1
                raw_url = str(item.get("board_url") or item.get("api_url") or item.get("url") or "").strip()
                domain_or_url = str(item.get("company_domain") or item.get("website_url") or "").strip()
                if not raw_url and not domain_or_url:
                    rejected += 1
                    continue
                if raw_url and not raw_url.startswith(("http://", "https://")):
                    rejected += 1
                    continue

                det: Optional[BoardIdentity] = detect_board_from_url(raw_url) if raw_url else None
                provider = str(item.get("provider") or (det.provider if det else "custom_website")).strip().lower()
                tenant = str(item.get("tenant_key") or (det.tenant_key if det else "")).strip().lower()
                site_key = str(item.get("career_site_key") or (det.career_site_key if det else "default")).strip() or "default"
                board_url = str(item.get("board_url") or (det.board_url if det else domain_or_url)).strip()
                api_url = str(item.get("api_url") or (det.api_url if det else "")).strip()

                if not tenant or provider in ("", "unknown"):
                    rejected += 1
                    continue

                cname = str(item.get("company_name") or tenant).strip() or tenant
                norm_name = normalize_company_name(cname) or "unknown"
                domain = normalize_domain(domain_or_url or board_url)

                cid = comp_by_domain.get(domain) if domain else None
                if not cid:
                    cid = comp_by_key.get((norm_name, domain)) or comp_by_key.get((norm_name, ""))

                meta_obj = item.get("metadata") or {}
                meta_str = json.dumps(meta_obj) if meta_obj else "{}"
                if not cid:
                    cid = str(uuid.uuid4())
                    comp_by_key[(norm_name, domain)] = cid
                    if domain:
                        comp_by_domain[domain] = cid
                    web_u = domain_or_url if domain_or_url.startswith("http") else (f"https://{domain}" if domain else "")
                    comp_batch.append(
                        (cid, cname, norm_name, domain, web_u, meta_str, now, now, board_url, provider, "")
                    )
                    companies_created += 1
                elif meta_obj or domain_or_url or board_url:
                    web_u = domain_or_url if domain_or_url.startswith("http") else (f"https://{domain}" if domain else "")
                    comp_update_batch.append((meta_str, meta_str, web_u, web_u, board_url, board_url, provider, provider, now, cid))

                b_key = (provider, tenant, site_key)
                if b_key in existing_boards:
                    duplicates += 1
                else:
                    existing_boards.add(b_key)
                    bid = str(uuid.uuid4())
                    board_batch.append((bid, cid, provider, tenant, site_key, board_url, api_url, now))
                    imported += 1
                    if register_job_sources and provider in SUPPORTED_ADAPTER_PROVIDERS:
                        js_batch.append((cname, provider, tenant, api_url or board_url, now))
                    if queue_crawl_tasks and provider in SUPPORTED_ADAPTER_PROVIDERS:
                        prio = 20 if provider in ("greenhouse", "lever", "ashby", "smartrecruiters") else 45
                        crawl_batch.append((f"{provider}:{tenant}:{site_key}", api_url or board_url, prio, now, now, now))

                if total % BATCH_SIZE == 0:
                    _flush()

            _flush()

        return {
            "source_id": source_id,
            "status": "ok",
            "total_processed": total,
            "boards_imported": imported,
            "companies_created": companies_created,
            "duplicates_prevented": duplicates,
            "rejected": rejected,
        }

    def import_storesignal_full(self) -> Dict[str, Any]:
        """Stream all 31,685 rows from `storesignalhq/ats-job-boards` (`boards.csv`) with HF revision ETag."""
        from huggingface_hub import HfApi, hf_hub_download

        info = HfApi().dataset_info("storesignalhq/ats-job-boards")
        rev_sha = str(getattr(info, "sha", "") or "")
        csv_path = hf_hub_download("storesignalhq/ats-job-boards", "boards.csv", repo_type="dataset")

        def _iter_rows() -> Iterable[Dict[str, Any]]:
            with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                for r in csv.DictReader(f):
                    ats = str(r.get("ats") or "").strip().lower()
                    if ats == "breezyhr":
                        ats = "breezy"
                    yield {
                        "company_name": str(r.get("company_name") or r.get("slug") or "").strip(),
                        "board_url": str(r.get("board_url") or "").strip(),
                        "api_url": str(r.get("api_url") or "").strip(),
                        "provider": ats,
                        "tenant_key": str(r.get("slug") or "").strip().lower(),
                    }

        res = self._ingest_board_stream("storesignal", _iter_rows())
        if rev_sha:
            with get_db_connection(self.db_path) as conn:
                conn.execute("UPDATE ingestion_checkpoints SET etag = ? WHERE source_id = 'storesignal'", (rev_sha,))
                conn.commit()
            res["revision_sha"] = rev_sha
        return res

    def import_latmay_full(self) -> Dict[str, Any]:
        """Stream all 185,021 URLs from `latmay/ats-career-page-urls` (`ats_career_page_urls.csv`) with HF revision ETag."""
        from huggingface_hub import HfApi, hf_hub_download

        info = HfApi().dataset_info("latmay/ats-career-page-urls")
        rev_sha = str(getattr(info, "sha", "") or "")
        csv_path = hf_hub_download("latmay/ats-career-page-urls", "ats_career_page_urls.csv", repo_type="dataset")

        def _iter_rows() -> Iterable[Dict[str, Any]]:
            with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                for r in csv.DictReader(f):
                    raw_u = str(r.get("canonical_url") or "").strip()
                    if not raw_u:
                        continue
                    det = detect_board_from_url(raw_u)
                    plat = str(r.get("ats_platform") or det.provider or "").strip().lower()
                    plat_map = {
                        "adp": "adp_recruiting",
                        "oracle": "oracle_recruiting",
                        "oraclecloud": "oracle_recruiting",
                        "successfactors": "sap_successfactors",
                        "ultipro": "ukg",
                        "zohorecruit": "zoho_recruit",
                        "applytojob": "jazzhr",
                        "recruitcrm": "recruit_crm",
                    }
                    plat = plat_map.get(plat, plat)
                    if det.provider != "custom_website":
                        plat = det.provider
                    yield {
                        "company_name": det.tenant_key,
                        "board_url": raw_u,
                        "api_url": det.api_url,
                        "provider": plat,
                        "tenant_key": det.tenant_key,
                        "career_site_key": det.career_site_key,
                    }

        res = self._ingest_board_stream("latmay", _iter_rows(), register_job_sources=True, queue_crawl_tasks=False)
        if rev_sha:
            with get_db_connection(self.db_path) as conn:
                conn.execute("UPDATE ingestion_checkpoints SET etag = ? WHERE source_id = 'latmay'", (rev_sha,))
                conn.commit()
            res["revision_sha"] = rev_sha
        return res

    def check_huggingface_revisions(self) -> Dict[str, Any]:
        """Check whether StoreSignal or Latmay published a new HF Hub commit since last checkpoint."""
        from huggingface_hub import HfApi

        api = HfApi()
        repos = {
            "storesignal": "storesignalhq/ats-job-boards",
            "latmay": "latmay/ats-career-page-urls",
            "headcount_labs_internships": "HeadcountLabs/internships",
            "open_apply_jobs_hf": "edwarddgao/open-apply-jobs",
            "lynceus_jobs": "Lynceus/jobs",
            "reaver_job_market_daily": "Reaver1000/job-market-daily",
            "cleanfeeds_tech_jobs": "cleanfeeds/tech-jobs-daily",
            "jobdatalabs_ats_postings": "jobdatalabs/ats-job-postings",
        }
        status_map: Dict[str, Any] = {}
        with get_db_connection(self.db_path) as conn:
            for sid, repo in repos.items():
                row = conn.execute("SELECT etag, total_processed, updated_at FROM ingestion_checkpoints WHERE source_id = ?", (sid,)).fetchone()
                stored_sha = row[0] if row else ""
                info = api.dataset_info(repo)
                live_sha = str(getattr(info, "sha", "") or "")
                changed = bool(live_sha and live_sha != stored_sha)
                status_map[sid] = {
                    "repo": repo,
                    "stored_sha": stored_sha,
                    "live_sha": live_sha,
                    "changed": changed,
                    "last_modified": str(getattr(info, "lastModified", "") or ""),
                }
        return status_map

    async def import_company_dataset_full(self, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Download and stream `pa-nuzz/company-dataset` (`data/output/companies_total.csv`, ~15k companies)."""
        url = "https://raw.githubusercontent.com/pa-nuzz/company-dataset/main/data/output/companies_total.csv"
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45))
        tmp_path = ""
        try:
            async with session.get(url, headers={"User-Agent": "AutoBot-Discovery/2.4"}) as resp:
                if resp.status != 200:
                    return self._mark_source_status("company_dataset", f"http_{resp.status}")
                with tempfile.NamedTemporaryFile("wb", suffix=".csv", delete=False) as tmp:
                    tmp_path = tmp.name
                    async for chunk in resp.content.iter_chunked(65536):
                        tmp.write(chunk)
        except Exception as exc:
            return self._mark_source_status("company_dataset", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        try:
            def _iter_rows() -> Iterable[Dict[str, Any]]:
                with open(tmp_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                    for r in csv.DictReader(f):
                        career = str(r.get("careersite_url") or "").strip()
                        web = str(r.get("website_url") or "").strip()
                        ats = str(r.get("ats_system") or "").strip().lower()
                        slug = str(r.get("ats_code") or "").strip().lower()
                        if not career and not web:
                            continue
                        det = detect_board_from_url(career or web)
                        yield {
                            "company_name": str(r.get("name") or det.tenant_key).strip(),
                            "company_domain": web,
                            "website_url": web,
                            "board_url": career or web,
                            "api_url": det.api_url if det.provider != "custom_website" else "",
                            "provider": det.provider if det.provider != "custom_website" else (ats or "custom_website"),
                            "tenant_key": slug or det.tenant_key,
                            "career_site_key": det.career_site_key,
                            "metadata": {
                                "summary": str(r.get("description") or "")[:300],
                                "linkedin_url": str(r.get("linkedin_url") or ""),
                            },
                        }

            return self._ingest_board_stream("company_dataset", _iter_rows())
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    async def import_connector_full(self, connector: Any, *, limit: int = 100000, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Run any existing dataset connector cleanly without artificial 100-row caps and bulk-import its boards."""
        try:
            res = await connector.discover(limit=limit, session=session)
        except TypeError:
            res = await connector.discover(session=session)
        except Exception as exc:
            return self._mark_source_status(connector.source_id, f"error:{exc}")

        if not res.boards and res.status != "ok":
            return self._mark_source_status(connector.source_id, res.status, extra={"message": res.message})

        def _iter_boards() -> Iterable[Dict[str, Any]]:
            for b in res.boards:
                yield {
                    "company_name": b.company_name,
                    "company_domain": b.company_domain,
                    "board_url": b.board_url,
                    "api_url": b.api_url,
                    "provider": b.provider,
                    "tenant_key": b.tenant_key,
                }

        stats = self._ingest_board_stream(connector.source_id, _iter_boards())
        stats["message"] = res.message
        return stats

    async def import_ycombinator_full(self, session: Optional[aiohttp.ClientSession] = None, max_pages: int = 15) -> Dict[str, Any]:
        """Fetch active YC portfolio companies from api.ycombinator.com (`isHiring` or website links)."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        candidates: list[Dict[str, Any]] = []
        try:
            for page in range(1, max_pages + 1):
                url = f"https://api.ycombinator.com/v0.1/companies?page={page}"
                async with session.get(url, headers={"User-Agent": "AutoBot-Discovery/2.4"}) as r:
                    if r.status != 200:
                        break
                    data = await r.json()
                    comps = data.get("companies") or []
                    if not comps:
                        break
                    for c in comps:
                        if not isinstance(c, dict):
                            continue
                        web = str(c.get("website") or "").strip()
                        slug = str(c.get("slug") or "").strip().lower()
                        if not web or not web.startswith(("http://", "https://")):
                            continue
                        is_hiring = bool(c.get("isHiring"))
                        candidates.append({
                            "company_name": str(c.get("name") or slug).strip(),
                            "company_domain": web,
                            "website_url": web,
                            "board_url": f"https://www.workatastartup.com/companies/{slug}" if is_hiring and slug else web,
                            "provider": "custom_website",
                            "tenant_key": urlparse(web).hostname or slug,
                            "metadata": {"yc_batch": c.get("batch"), "is_hiring": is_hiring, "team_size": c.get("teamSize")},
                        })
        except Exception as exc:
            if not candidates:
                return self._mark_source_status("ycombinator", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        return self._ingest_board_stream("ycombinator", candidates, register_job_sources=False, queue_crawl_tasks=False)

    async def import_hacker_news_full(self, session: Optional[aiohttp.ClientSession] = None, max_comments: int = 120) -> Dict[str, Any]:
        """Fetch latest HN 'Who is hiring?' thread comments and extract direct ATS board URLs."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        boards: list[Dict[str, Any]] = []
        try:
            async with session.get("https://hacker-news.firebaseio.com/v0/user/whoishiring.json") as r:
                if r.status != 200:
                    return self._mark_source_status("hacker_news", f"http_{r.status}")
                user_data = await r.json()
            submitted = (user_data.get("submitted") or [])[:10]
            story_id = None
            kids: list[int] = []
            for sid in submitted:
                async with session.get(f"https://hacker-news.firebaseio.com/v0/item/{sid}.json") as sr:
                    if sr.status == 200:
                        st = await sr.json()
                        title = str((st or {}).get("title") or "").lower()
                        if "who is hiring" in title and st.get("kids"):
                            story_id = sid
                            kids = list(st["kids"])[:max_comments]
                            break
            if not kids:
                return self._mark_source_status("hacker_news", "no_thread_found")

            sem = asyncio.Semaphore(12)

            async def _fetch_comment(cid: int) -> Optional[Dict[str, Any]]:
                async with sem:
                    try:
                        async with session.get(f"https://hacker-news.firebaseio.com/v0/item/{cid}.json") as cr:
                            if cr.status == 200:
                                return await cr.json()
                    except Exception:
                        pass
                return None

            import html as _html
            comments = await asyncio.gather(*(_fetch_comment(k) for k in kids))
            for cm in comments:
                txt = _html.unescape(str((cm or {}).get("text") or ""))
                if not txt:
                    continue
                for u in URL_EXTRACT_RE.findall(txt):
                    det = detect_board_from_url(u)
                    if det.provider in SUPPORTED_ADAPTER_PROVIDERS:
                        boards.append({
                            "company_name": det.tenant_key,
                            "board_url": det.board_url,
                            "api_url": det.api_url,
                            "provider": det.provider,
                            "tenant_key": det.tenant_key,
                            "career_site_key": det.career_site_key,
                            "metadata": {"hn_story_id": story_id},
                        })
        except Exception as exc:
            if not boards:
                return self._mark_source_status("hacker_news", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        return self._ingest_board_stream("hacker_news", boards)

    async def import_github_hiring_full(self, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Extract remote-friendly company career URLs & ATS boards from public GitHub hiring repos."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        urls = [
            "https://raw.githubusercontent.com/lukasz-madon/awesome-remote-job/master/README.md",
            "https://raw.githubusercontent.com/remoteintech/remote-jobs/main/company-profiles/",
        ]
        boards: list[Dict[str, Any]] = []
        try:
            async with session.get(urls[0], headers={"User-Agent": "AutoBot-Discovery/2.4"}) as r:
                if r.status == 200:
                    md = await r.text()
                    for link in re.findall(r"https?://[^\s\)\]>\"']+", md):
                        det = detect_board_from_url(link)
                        if det.provider != "custom_website" or any(kw in link.lower() for kw in ("/career", "/jobs")):
                            boards.append({
                                "company_name": det.tenant_key,
                                "board_url": det.board_url or link,
                                "api_url": det.api_url,
                                "provider": det.provider,
                                "tenant_key": det.tenant_key,
                            })
        except Exception as exc:
            if not boards:
                return self._mark_source_status("github_hiring", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        return self._ingest_board_stream("github_hiring", boards, register_job_sources=True, queue_crawl_tasks=False)

    async def import_common_crawl_sample(self, session: Optional[aiohttp.ClientSession] = None, limit_per_pattern: int = 200) -> Dict[str, Any]:
        """Query collinfo.json for the latest Common Crawl index and discover ATS boards."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
        boards: list[Dict[str, Any]] = []
        try:
            async with session.get("https://index.commoncrawl.org/collinfo.json") as r:
                if r.status != 200:
                    return self._mark_source_status("common_crawl", f"collinfo_http_{r.status}")
                coll = await r.json()
            cdx_api = (coll[0] or {}).get("cdx-api") if coll else ""
            if not cdx_api:
                return self._mark_source_status("common_crawl", "no_cdx_index")

            for pat in ("boards.greenhouse.io/*", "jobs.lever.co/*", "jobs.ashbyhq.com/*", "*.jobs2web.com/job/*"):
                try:
                    q_url = f"{cdx_api}?url={pat}&output=json&limit={limit_per_pattern}"
                    async with session.get(q_url) as cr:
                        if cr.status != 200:
                            continue
                        txt = await cr.text()
                        for line in txt.splitlines():
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            u = rec.get("url") or ""
                            det = detect_board_from_url(u)
                            if det.provider in SUPPORTED_ADAPTER_PROVIDERS and det.tenant_key not in ("embed", "v1", "default"):
                                boards.append({
                                    "company_name": det.tenant_key,
                                    "board_url": det.board_url,
                                    "api_url": det.api_url,
                                    "provider": det.provider,
                                    "tenant_key": det.tenant_key,
                                    "career_site_key": det.career_site_key,
                                })
                except Exception as exc:
                    logger.debug(f"[common_crawl] pattern {pat} note: {exc}")
        except Exception as exc:
            if not boards:
                return self._mark_source_status("common_crawl", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        return self._ingest_board_stream("common_crawl", boards)

    def _mark_source_status(self, source_id: str, status: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with get_db_connection(self.db_path) as conn:
            self._record_checkpoint(
                conn,
                source_id=source_id,
                cursor="0",
                total_processed=0,
                imported=0,
                rejected=0,
                duplicate=0,
                last_status=status,
                extra=extra,
            )
            conn.commit()
        return {"source_id": source_id, "status": status, "total_processed": 0, "boards_imported": 0, "duplicates_prevented": 0}

    def _save_hf_revision(self, source_id: str, repo_id: str) -> str:
        try:
            from huggingface_hub import HfApi
            sha = str(getattr(HfApi().dataset_info(repo_id), "sha", "") or "")
            if sha:
                with get_db_connection(self.db_path) as conn:
                    conn.execute("UPDATE ingestion_checkpoints SET etag = ? WHERE source_id = ?", (sha, source_id))
                    conn.commit()
            return sha
        except Exception:
            return ""

    @staticmethod
    def _normalize_ats_name(raw_ats: str) -> str:
        m = {
            "breezyhr": "breezy",
            "adp": "adp_recruiting",
            "oracle": "oracle_recruiting",
            "oraclecloud": "oracle_recruiting",
            "successfactors": "sap_successfactors",
            "ultipro": "ukg",
            "zohorecruit": "zoho_recruit",
            "applytojob": "jazzhr",
            "recruitcrm": "recruit_crm",
            "hrmdirect": "clearcompany",
            "hrm direct": "clearcompany",
            "paycor recruiting": "paycor",
        }
        k = (raw_ats or "").strip().lower()
        return m.get(k, k)

    async def _stream_hf_rows_boards(
        self,
        source_id: str,
        dataset_repo: str,
        *,
        max_rows: int = 15000,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Page through Hugging Face Datasets Server (`length=100` max per request) and ingest deduplicated ATS boards."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        candidates: list[Dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        rows_read = 0
        try:
            offset = 0
            retries = 0
            while offset < max_rows:
                api_url = f"https://datasets-server.huggingface.co/rows?dataset={dataset_repo}&config=default&split=train&offset={offset}&length=100"
                async with session.get(api_url, headers={"User-Agent": "AutoBot-Discovery/2.5"}) as r:
                    if r.status == 429 and retries < 3:
                        retries += 1
                        await asyncio.sleep(2.0 * retries)
                        continue
                    if r.status != 200:
                        break
                    data = await r.json()
                    retries = 0
                page_rows = data.get("rows") or []
                if not page_rows:
                    break
                for wrap in page_rows:
                    rows_read += 1
                    row = wrap.get("row") or {}
                    u = str(row.get("application_url") or row.get("apply_url") or row.get("posting_url") or row.get("url") or "").strip()
                    slug_hint = str(row.get("source_slug") or row.get("board") or "").strip().lower()
                    if not u:
                        continue
                    det = detect_board_from_url(u)
                    prov = det.provider
                    tenant = det.tenant_key or slug_hint
                    if prov in SUPPORTED_ADAPTER_PROVIDERS and tenant and (prov, tenant) not in seen_keys:
                        seen_keys.add((prov, tenant))
                        candidates.append({
                            "company_name": str(row.get("employer_name") or row.get("company") or tenant).strip(),
                            "board_url": det.board_url or u,
                            "api_url": det.api_url,
                            "provider": prov,
                            "tenant_key": tenant,
                            "career_site_key": det.career_site_key,
                        })
                offset += len(page_rows)
                if len(page_rows) < 100:
                    break
        except Exception as exc:
            if not candidates:
                return self._mark_source_status(source_id, f"error:{exc}")
        finally:
            if owns:
                await session.close()

        res = self._ingest_board_stream(source_id, candidates)
        res["rows_scanned"] = rows_read
        sha = self._save_hf_revision(source_id, dataset_repo)
        if sha:
            res["revision_sha"] = sha
        return res

    async def import_headcount_labs_internships_full(self, max_rows: int = 12000, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Import boards & employers from permanently free `HeadcountLabs/internships` (ODbL 1.0)."""
        return await self._stream_hf_rows_boards("headcount_labs_internships", "HeadcountLabs/internships", max_rows=max_rows, session=session)

    async def import_open_apply_jobs_full(self, max_rows: int = 12000, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Import boards & employers from permanently free `edwarddgao/open-apply-jobs` (MIT)."""
        return await self._stream_hf_rows_boards("open_apply_jobs_hf", "edwarddgao/open-apply-jobs", max_rows=max_rows, session=session)

    def import_lynceus_jobs_full(self) -> Dict[str, Any]:
        """Stream all rows from permanently free `Lynceus/jobs` (CC-BY-4.0: `companies.csv` + `jobs.csv`)."""
        from huggingface_hub import hf_hub_download

        comp_path = hf_hub_download("Lynceus/jobs", "companies.csv", repo_type="dataset")
        jobs_path = hf_hub_download("Lynceus/jobs", "jobs.csv", repo_type="dataset")

        def _iter_rows() -> Iterable[Dict[str, Any]]:
            for path in (comp_path, jobs_path):
                with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
                    for r in csv.DictReader(f):
                        u = str(r.get("careers_url") or r.get("apply_url") or r.get("job_url") or r.get("url") or r.get("website") or "").strip()
                        if not u.startswith(("http://", "https://")):
                            continue
                        det = detect_board_from_url(u)
                        yield {
                            "company_name": str(r.get("company_name") or r.get("name") or r.get("company") or det.tenant_key).strip(),
                            "company_domain": str(r.get("domain") or r.get("website") or ""),
                            "board_url": det.board_url or u,
                            "api_url": det.api_url,
                            "provider": det.provider,
                            "tenant_key": det.tenant_key,
                            "career_site_key": det.career_site_key,
                        }

        res = self._ingest_board_stream("lynceus_jobs", _iter_rows())
        sha = self._save_hf_revision("lynceus_jobs", "Lynceus/jobs")
        if sha:
            res["revision_sha"] = sha
        return res

    def import_reaver_job_market_daily_full(self) -> Dict[str, Any]:
        """Stream the latest apply pool CSV from `Reaver1000/job-market-daily` (MIT)."""
        from huggingface_hub import HfApi, hf_hub_download

        files = sorted(f for f in HfApi().list_repo_files("Reaver1000/job-market-daily", repo_type="dataset") if f.endswith(".csv"))
        if not files:
            return self._mark_source_status("reaver_job_market_daily", "no_csv_files")
        target = [f for f in files if "apply_pool" in f][-1] if any("apply_pool" in f for f in files) else files[-1]
        csv_path = hf_hub_download("Reaver1000/job-market-daily", target, repo_type="dataset")

        def _iter_rows() -> Iterable[Dict[str, Any]]:
            with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
                for r in csv.DictReader(f):
                    u = str(r.get("url") or r.get("apply_url") or r.get("job_url") or r.get("link") or "").strip()
                    if not u.startswith(("http://", "https://")):
                        continue
                    det = detect_board_from_url(u)
                    yield {
                        "company_name": str(r.get("company") or r.get("company_name") or det.tenant_key).strip(),
                        "board_url": det.board_url or u,
                        "api_url": det.api_url,
                        "provider": det.provider,
                        "tenant_key": det.tenant_key,
                        "career_site_key": det.career_site_key,
                    }

        res = self._ingest_board_stream("reaver_job_market_daily", _iter_rows())
        res["file_imported"] = target
        sha = self._save_hf_revision("reaver_job_market_daily", "Reaver1000/job-market-daily")
        if sha:
            res["revision_sha"] = sha
        return res

    def import_cleanfeeds_tech_jobs_full(self, max_files: int = 3) -> Dict[str, Any]:
        """Stream latest daily JSON snapshots from `cleanfeeds/tech-jobs-daily` (CC-BY-4.0) & boost active boards."""
        from huggingface_hub import HfApi, hf_hub_download

        files = sorted(f for f in HfApi().list_repo_files("cleanfeeds/tech-jobs-daily", repo_type="dataset") if f.startswith("data/jobs-") and f.endswith(".json"))
        if not files:
            return self._mark_source_status("cleanfeeds_tech_jobs", "no_json_files")
        picked = files[-max_files:]
        seen_boards: set[tuple[str, str]] = set()
        board_rows: list[Dict[str, Any]] = []
        promote_pairs: list[tuple[str, str]] = []

        for rf in picked:
            p = hf_hub_download("cleanfeeds/tech-jobs-daily", rf, repo_type="dataset")
            raw = json.loads(Path(p).read_text(encoding="utf-8", errors="replace"))
            items = raw if isinstance(raw, list) else raw.get("jobs", [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                u = str(item.get("url") or "").strip()
                if not u:
                    continue
                det = detect_board_from_url(u)
                if det.provider in SUPPORTED_ADAPTER_PROVIDERS and (det.provider, det.tenant_key) not in seen_boards:
                    seen_boards.add((det.provider, det.tenant_key))
                    board_rows.append({
                        "company_name": str(item.get("company") or det.tenant_key).strip(),
                        "board_url": det.board_url or u,
                        "api_url": det.api_url,
                        "provider": det.provider,
                        "tenant_key": det.tenant_key,
                        "career_site_key": det.career_site_key,
                    })
                    promote_pairs.append((det.provider, det.tenant_key))

        res = self._ingest_board_stream("cleanfeeds_tech_jobs", board_rows)
        # Promote active daily boards directly into 10-min Tier S fast polling
        if promote_pairs:
            from src.discovery.board_registry import BoardRegistry
            res["boards_promoted_tier_s"] = BoardRegistry(self.db_path).promote_boards_to_tier_s(promote_pairs[:250])
        res["files_imported"] = picked
        sha = self._save_hf_revision("cleanfeeds_tech_jobs", "cleanfeeds/tech-jobs-daily")
        if sha:
            res["revision_sha"] = sha
        return res

    async def import_jobdatalabs_ats_postings_full(
        self,
        *,
        max_shards: int = 7,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Stream all gzipped JSONL shards from `jobdatalabs/ats-job-postings` (~905k rows, 45k unique boards)."""
        import zlib
        from huggingface_hub import HfApi

        shards = sorted(f for f in HfApi().list_repo_files("jobdatalabs/ats-job-postings", repo_type="dataset") if f.endswith(".jsonl.gz"))[:max_shards]
        if not shards:
            return self._mark_source_status("jobdatalabs_ats_postings", "no_shards")

        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120))
        seen_boards: set[tuple[str, str]] = set()
        candidates: list[Dict[str, Any]] = []
        rows_scanned = 0
        try:
            for shard in shards:
                url = f"https://huggingface.co/datasets/jobdatalabs/ats-job-postings/resolve/main/{shard}"
                async with session.get(url, headers={"User-Agent": "AutoBot-Discovery/2.5"}) as r:
                    if r.status != 200:
                        continue
                    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    buf = b""
                    async for chunk in r.content.iter_chunked(65536):
                        buf += dec.decompress(chunk)
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            rows_scanned += 1
                            if not line.strip():
                                continue
                            try:
                                obj = json.loads(line.decode("utf-8", "ignore"))
                            except Exception:
                                continue
                            ats = self._normalize_ats_name(str(obj.get("ats") or ""))
                            b_url = str(obj.get("board_url") or "").strip()
                            slug = str(obj.get("board") or "").strip().lower()
                            det = detect_board_from_url(b_url) if b_url else None
                            prov = ats or (det.provider if det else "custom_website")
                            tenant = slug or (det.tenant_key if det else "")
                            if not tenant or (prov, tenant) in seen_boards:
                                continue
                            seen_boards.add((prov, tenant))
                            candidates.append({
                                "company_name": str(obj.get("company") or tenant).strip(),
                                "board_url": b_url or (det.board_url if det else ""),
                                "api_url": det.api_url if det else "",
                                "provider": prov,
                                "tenant_key": tenant,
                                "career_site_key": det.career_site_key if det else "default",
                            })
        except Exception as exc:
            if not candidates:
                return self._mark_source_status("jobdatalabs_ats_postings", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        res = self._ingest_board_stream("jobdatalabs_ats_postings", candidates)
        res["rows_scanned"] = rows_scanned
        res["shards_processed"] = len(shards)
        sha = self._save_hf_revision("jobdatalabs_ats_postings", "jobdatalabs/ats-job-postings")
        if sha:
            res["revision_sha"] = sha
        return res

    async def import_oss_monitoring_catalogs(self, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Import boards from `SirFuzzyWalls/job-alerts/boards.json`, `gubidonius/ats-job-boards-reference`, and `gzchenhao/openhire`."""
        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        candidates: list[Dict[str, Any]] = []
        try:
            # 1. SirFuzzyWalls/job-alerts boards.json (Workday tenants + Greenhouse/Lever/Ashby)
            async with session.get("https://raw.githubusercontent.com/SirFuzzyWalls/job-alerts/master/boards.json") as r:
                if r.status == 200:
                    data = json.loads(await r.text(errors="replace"))
                    for b in data if isinstance(data, list) else []:
                        src = self._normalize_ats_name(str(b.get("source") or ""))
                        name = str(b.get("name") or b.get("company") or b.get("slug") or "")
                        if src == "workday":
                            comp = str(b.get("company") or b.get("slug") or "").strip()
                            sub = str(b.get("subdomain") or "wd1").strip()
                            csite = str(b.get("careerSite") or "External").strip()
                            if comp:
                                bu = f"https://{comp}.{sub}.myworkdayjobs.com/{csite}"
                                au = f"https://{comp}.{sub}.myworkdayjobs.com/wday/cxs/{comp}/{csite}/jobs"
                                candidates.append({"company_name": name, "board_url": bu, "api_url": au, "provider": "workday", "tenant_key": comp.lower(), "career_site_key": csite})
                        elif src and b.get("slug"):
                            slug = str(b["slug"]).strip()
                            det = detect_board_from_url(f"https://boards.greenhouse.io/{slug}" if src == "greenhouse" else (f"https://jobs.lever.co/{slug}" if src == "lever" else f"https://jobs.ashbyhq.com/{slug}"))
                            candidates.append({"company_name": name, "board_url": det.board_url, "api_url": det.api_url, "provider": src, "tenant_key": slug.lower(), "career_site_key": "default"})

            # 2. gubidonius/ats-job-boards-reference data/input.json
            async with session.get("https://raw.githubusercontent.com/gubidonius/ats-job-boards-reference/master/data/input.json") as r:
                if r.status == 200:
                    data = json.loads(await r.text(errors="replace"))
                    rows = data if isinstance(data, list) else data.get("boards", [])
                    for item in rows:
                        if isinstance(item, dict):
                            u = str(item.get("url") or item.get("board_url") or "")
                            prov = self._normalize_ats_name(str(item.get("ats") or item.get("board") or ""))
                            slug = str(item.get("slug") or "").strip()
                            if u:
                                det = detect_board_from_url(u)
                                candidates.append({"company_name": str(item.get("company") or slug or det.tenant_key), "board_url": det.board_url or u, "api_url": det.api_url, "provider": det.provider, "tenant_key": det.tenant_key})
                            elif prov and slug:
                                candidates.append({"company_name": str(item.get("company") or slug), "provider": prov, "tenant_key": slug})

            # 3. gzchenhao/openhire public numbers.json employers (MIT)
            async with session.get("https://gzchenhao.github.io/openhire/numbers.json") as r:
                if r.status == 200:
                    data = json.loads(await r.text(errors="replace"))
                    for item in (data.get("employers") or data.get("companies") or []) if isinstance(data, dict) else []:
                        if isinstance(item, dict):
                            u = str(item.get("board_url") or item.get("url") or item.get("careers_url") or "").strip()
                            if u.startswith(("http://", "https://")):
                                det = detect_board_from_url(u)
                                candidates.append({"company_name": str(item.get("name") or item.get("company") or det.tenant_key), "board_url": det.board_url or u, "api_url": det.api_url, "provider": det.provider, "tenant_key": det.tenant_key, "career_site_key": det.career_site_key})
        except Exception as exc:
            if not candidates:
                return self._mark_source_status("oss_board_monitors", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        return self._ingest_board_stream("oss_board_monitors", candidates)

    async def import_mit_fast_lane_seeds(self, session: Optional[aiohttp.ClientSession] = None) -> Dict[str, Any]:
        """Import MIT-licensed fast-lane ATS slugs from `Lavanic/crier` and `mherzog4/job-boards` into Tier S."""
        import yaml
        from src.discovery.board_registry import BoardRegistry

        owns = session is None
        if owns:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))

        candidates: list[Dict[str, Any]] = []
        promote_pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(prov: str, slug: str, name: str = "") -> None:
            p = prov.strip().lower()
            s = slug.strip().lower()
            if not p or not s or (p, s) in seen:
                return
            seen.add((p, s))
            base = (
                f"https://boards.greenhouse.io/{s}"
                if p == "greenhouse"
                else (f"https://jobs.lever.co/{s}" if p == "lever" else f"https://jobs.ashbyhq.com/{s}")
            )
            det = detect_board_from_url(base)
            candidates.append(
                {
                    "company_name": name or s,
                    "board_url": det.board_url,
                    "api_url": det.api_url,
                    "provider": det.provider,
                    "tenant_key": det.tenant_key,
                    "career_site_key": det.career_site_key,
                }
            )
            promote_pairs.append((det.provider, det.tenant_key))

        try:
            async with session.get("https://raw.githubusercontent.com/mherzog4/job-boards/main/boards.seed.json") as r:
                if r.status == 200:
                    data = json.loads(await r.text(errors="replace"))
                    if isinstance(data, dict):
                        for ats_key, slugs in data.items():
                            prov = self._normalize_ats_name(str(ats_key))
                            if prov in ("greenhouse", "lever", "ashby") and isinstance(slugs, list):
                                for s in slugs:
                                    if isinstance(s, str):
                                        _add(prov, s)

            async with session.get("https://raw.githubusercontent.com/Lavanic/crier/main/config.yaml") as r:
                if r.status == 200:
                    cfg = yaml.safe_load(await r.text(errors="replace")) or {}
                    sources = cfg.get("sources") if isinstance(cfg, dict) else {}
                    if isinstance(sources, dict):
                        for ats_key, slugs in sources.items():
                            prov = self._normalize_ats_name(str(ats_key))
                            if prov in ("greenhouse", "lever", "ashby") and isinstance(slugs, list):
                                for entry in slugs:
                                    if isinstance(entry, str):
                                        _add(prov, entry)
                                    elif isinstance(entry, dict) and entry.get("slug"):
                                        _add(prov, str(entry["slug"]), str(entry.get("name") or ""))
        except Exception as exc:
            if not candidates:
                return self._mark_source_status("mit_fast_lane_seeds", f"error:{exc}")
        finally:
            if owns:
                await session.close()

        res = self._ingest_board_stream("mit_fast_lane_seeds", candidates)
        promoted = BoardRegistry(self.db_path).promote_boards_to_tier_s(promote_pairs, refresh_interval=600)
        res["boards_promoted_tier_s"] = promoted
        return res

    async def import_startups_portfolios(
        self,
        *,
        records: Optional[List[Dict[str, Any]]] = None,
        include_all: bool = True,
        max_career_tasks: int = 2000,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """
        Import normalized startup domains from `yigitmeteozcan/startups` (`hiring.json` + `all.json`).
        Stores only employer domains/identifiers and metadata for career-page/ATS discovery (never bulk prose).
        """
        from src.discovery.crawlers.career_crawler import PersistentCrawlQueue

        hiring_items: list[Dict[str, Any]] = []
        all_items: list[Dict[str, Any]] = []
        if records is not None:
            all_items = list(records)
            hiring_items = [r for r in all_items if r.get("isHiring") or r.get("is_hiring")]
        else:
            owns = session is None
            if owns:
                session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
            try:
                async with session.get("https://raw.githubusercontent.com/yigitmeteozcan/startups/main/data/hiring.json") as r:
                    if r.status == 200:
                        data = json.loads(await r.text(errors="replace"))
                        if isinstance(data, list):
                            hiring_items = data
                if include_all:
                    async with session.get("https://raw.githubusercontent.com/yigitmeteozcan/startups/main/data/all.json") as r:
                        if r.status == 200:
                            data = json.loads(await r.text(errors="replace"))
                            if isinstance(data, list):
                                all_items = data
            except Exception as exc:
                if not hiring_items and not all_items:
                    return self._mark_source_status("startups_portfolios", f"error:{exc}")
            finally:
                if owns and session and not session.closed:
                    await session.close()

        hiring_urls: set[str] = set()
        for h in hiring_items:
            w = str(h.get("website") or "").strip()
            if w:
                hiring_urls.add(w)

        combined = list(hiring_items)
        seen_ids: set[str] = {str(x.get("id") or x.get("website") or "") for x in hiring_items}
        for row in all_items:
            rid = str(row.get("id") or row.get("website") or "")
            if rid and rid in seen_ids:
                continue
            seen_ids.add(rid)
            combined.append(row)

        ats_board_candidates: list[Dict[str, Any]] = []
        companies_created = 0
        duplicates = 0
        rejected = 0
        career_tasks_queued = 0
        total = 0

        with get_db_connection(self.db_path) as conn:
            comp_by_key, comp_by_domain, _ = self._load_caches(conn)
            queue = PersistentCrawlQueue()
            now = datetime.now().isoformat()
            comp_batch: list[tuple] = []

            for row in combined:
                total += 1
                if not isinstance(row, dict):
                    rejected += 1
                    continue
                web = str(row.get("website") or "").strip()
                name = str(row.get("name") or "").strip()
                if not web.startswith(("http://", "https://")) or not name:
                    rejected += 1
                    continue
                domain = normalize_domain(web)
                det = detect_board_from_url(web)
                is_ats_board = det.provider in SUPPORTED_ADAPTER_PROVIDERS and bool(det.tenant_key)
                if not domain and not is_ats_board:
                    rejected += 1
                    continue
                norm_name = normalize_company_name(name) or domain or det.tenant_key
                meta = {
                    "accelerator": str(row.get("source") or ""),
                    "batch": str(row.get("batch") or ""),
                    "is_hiring": bool(row.get("isHiring") or row.get("is_hiring") or web in hiring_urls),
                }

                if is_ats_board:
                    ats_board_candidates.append(
                        {
                            "company_name": name,
                            "company_domain": domain,
                            "board_url": det.board_url or web,
                            "api_url": det.api_url,
                            "provider": det.provider,
                            "tenant_key": det.tenant_key,
                            "career_site_key": det.career_site_key,
                            "metadata": meta,
                        }
                    )

                existing_cid = (
                    (comp_by_domain.get(domain) if domain else None)
                    or comp_by_key.get((norm_name, domain))
                    or comp_by_key.get((norm_name, ""))
                )
                if existing_cid:
                    duplicates += 1
                else:
                    cid = str(uuid.uuid4())
                    if domain:
                        comp_by_domain[domain] = cid
                    comp_by_key[(norm_name, domain)] = cid
                    industries = row.get("industries") if isinstance(row.get("industries"), list) else []
                    ind_str = str(industries[0])[:80] if industries else ""
                    hq_loc = str(row.get("country") or row.get("location") or "")[:80]
                    comp_batch.append(
                        (
                            cid,
                            name,
                            norm_name,
                            domain,
                            web,
                            json.dumps(meta),
                            now,
                            now,
                            ind_str,
                            hq_loc,
                            "",
                            web if det.provider in SUPPORTED_ADAPTER_PROVIDERS else "",
                            det.provider if det.provider in SUPPORTED_ADAPTER_PROVIDERS else "",
                            "",
                        )
                    )
                    companies_created += 1

                if meta["is_hiring"] and det.provider == "custom_website" and career_tasks_queued < max_career_tasks:
                    queue.enqueue_task(conn, task_type="career_discovery", target_key=domain, target_url=web, priority=40)
                    career_tasks_queued += 1

                if len(comp_batch) >= BATCH_SIZE:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO companies (
                            id, canonical_name, normalized_name, primary_domain, website_url,
                            metadata_json, created_at, updated_at, industry, hq_country, company_size,
                            career_page_url, ats_provider, last_synced_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        comp_batch,
                    )
                    comp_batch.clear()
                    conn.commit()

            if comp_batch:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO companies (
                        id, canonical_name, normalized_name, primary_domain, website_url,
                        metadata_json, created_at, updated_at, industry, hq_country, company_size,
                        career_page_url, ats_provider, last_synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    comp_batch,
                )
            self._record_checkpoint(
                conn,
                source_id="startups_portfolios",
                cursor=str(total),
                total_processed=total,
                imported=companies_created,
                rejected=rejected,
                duplicate=duplicates,
                extra={"career_discovery_queued": career_tasks_queued, "hiring_count": len(hiring_items)},
            )
            conn.commit()

        ats_res = self._ingest_board_stream("startups_portfolios", ats_board_candidates) if ats_board_candidates else {}
        return {
            "source_id": "startups_portfolios",
            "status": "ok",
            "total_processed": total,
            "companies_created": companies_created,
            "duplicates_prevented": duplicates,
            "rejected": rejected,
            "career_discovery_queued": career_tasks_queued,
            "ats_boards_imported": int(ats_res.get("boards_imported", 0)),
        }
