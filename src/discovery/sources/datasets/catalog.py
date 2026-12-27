"""
Open Datasets & Directory Connectors (Aligned with Real Live Schemas & Checkpoints):
- StoreSignal ATS Job Boards (HuggingFace: ats, slug, company_name, open_jobs, board_url, api_url)
- Latmay ATS Career Page URLs (HuggingFace: canonical_url, ats_platform)
- LastRound ATS Directory (CSV: ats_vendor, company_name, board_slug, last_crawled)
- mherzog4/job-boards (JSON dict keyed by provider -> [slugs])
- OpenApply (slugs/cc_{provider}_FINAL.txt newline-delimited slugs)
- ConorsCode/open-jobs-data (companies.json + data/jobs.json)
- kalil0321/ats-scrapers (ats-companies/{provider}.csv: name, slug, url)
- veresk06/open-ats-feed (docs/data/all.csv)
- pa-nuzz/company-dataset & FreeHire compatible catalog
"""

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
import aiohttp

from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.sources.base import BaseDiscoveryConnector, BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.sources.manifest import load_ats_providers
from src.discovery.verification.link_security import validate_public_http_url


def _parse_records_from_text(text: str, fmt: str = "jsonl") -> Any:
    if fmt == "csv":
        return [dict(row) for row in csv.DictReader(io.StringIO(text))]
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(stripped)
        except Exception:
            pass
    out: List[Dict[str, Any]] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            out.append({"slug": line})
    return out


def _build_provider_board(
    *,
    provider: str,
    slug: str,
    company_name: str = "",
    company_domain: str = "",
    board_url: str = "",
    api_url: str = "",
    source_id: str = "",
    providers_cfg: Optional[Dict[str, Any]] = None,
) -> Optional[BoardCandidate]:
    prov = (provider or "").strip().lower()
    if prov in ("adp", "adp_workforcenow"):
        prov = "adp_recruiting"
    elif prov in ("oracle", "oraclecloud"):
        prov = "oracle_recruiting"
    elif prov in ("successfactors", "sap"):
        prov = "sap_successfactors"
    elif prov in ("breezyhr", "breezy_hr"):
        prov = "breezy"
    elif prov in ("zoho", "zohorecruit"):
        prov = "zoho_recruit"
    elif prov in ("recruitcrm",):
        prov = "recruit_crm"

    clean_slug = (slug or "").strip()
    if clean_slug.startswith(("http://", "https://")):
        if not board_url:
            board_url = clean_slug
        clean_slug = ""
    if not board_url and not api_url:
        cfg = (providers_cfg or load_ats_providers()).get(prov, {})
        tmpl = str(cfg.get("api_template") or "")
        if tmpl and clean_slug:
            api_url = tmpl.format(slug=clean_slug)
        if not board_url and clean_slug:
            if prov == "greenhouse":
                board_url = f"https://boards.greenhouse.io/{clean_slug}"
            elif prov == "lever":
                board_url = f"https://jobs.lever.co/{clean_slug}"
            elif prov == "ashby":
                board_url = f"https://jobs.ashbyhq.com/{clean_slug}"
            elif api_url:
                board_url = api_url

    if not board_url and not api_url:
        return None

    detected = detect_board_from_url(board_url or api_url)
    return BoardCandidate(
        company_name=(company_name or clean_slug or detected.tenant_key).strip(),
        company_domain=company_domain.strip(),
        board_url=board_url or detected.board_url,
        api_url=api_url or detected.api_url,
        provider=prov or detected.provider,
        tenant_key=(clean_slug or detected.tenant_key).lower(),
        source_id=source_id,
    )


class StoreSignalConnector(BaseDiscoveryConnector):
    """StoreSignal ATS Job Boards (CC-BY-4.0) — paginated HuggingFace rows or local snapshot."""

    source_id = "storesignal"
    HF_ROWS_URL = "https://datasets-server.huggingface.co/rows?dataset=storesignalhq%2Fats-job-boards&config=default&split=train&offset={offset}&length={length}"

    async def discover(
        self,
        *,
        records: Optional[List[Dict[str, Any]]] = None,
        file_path: Optional[Path] = None,
        session: Optional[aiohttp.ClientSession] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> ConnectorResult:
        rows = records
        if rows is None and file_path and file_path.exists():
            fmt = "csv" if file_path.suffix.lower() == ".csv" else "jsonl"
            parsed = _parse_records_from_text(file_path.read_text(encoding="utf-8"), fmt=fmt)
            rows = parsed if isinstance(parsed, list) else []

        if rows is None:
            rows = []
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                cur_offset = offset
                remaining = max(1, limit)
                while remaining > 0:
                    page_len = min(100, remaining)
                    url = self.HF_ROWS_URL.format(offset=cur_offset, length=page_len)
                    validate_public_http_url(url)
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        if resp.status != 200:
                            if not rows:
                                return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                            break
                        data = await resp.json()
                        batch = [r.get("row", {}) for r in data.get("rows", []) if isinstance(r, dict)]
                        if not batch:
                            break
                        rows.extend(batch)
                        cur_offset += len(batch)
                        remaining -= len(batch)
                        if len(batch) < page_len:
                            break
            finally:
                if close_sess and not session.closed:
                    await session.close()

        providers_cfg = load_ats_providers()
        boards: List[BoardCandidate] = []
        for row in rows or []:
            board_url = str(row.get("board_url") or row.get("url") or row.get("careers_url") or "").strip()
            api_url = str(row.get("api_url") or row.get("endpoint") or "").strip()
            company = str(row.get("company_name") or row.get("company") or row.get("name") or "").strip()
            provider = str(row.get("ats") or row.get("provider") or row.get("source_type") or "").strip().lower()
            slug = str(row.get("slug") or row.get("board_token") or row.get("tenant") or "").strip()
            bc = _build_provider_board(
                provider=provider,
                slug=slug,
                company_name=company,
                company_domain=str(row.get("domain") or row.get("company_domain") or ""),
                board_url=board_url,
                api_url=api_url,
                source_id=self.source_id,
                providers_cfg=providers_cfg,
            )
            if bc:
                boards.append(bc)
        return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))


class LatmayConnector(BaseDiscoveryConnector):
    """Latmay ATS Career Page URLs (`canonical_url`, `ats_platform`) — paginated HF API or local file."""

    source_id = "latmay"
    HF_ROWS_URL = "https://datasets-server.huggingface.co/rows?dataset=latmay%2Fats-career-page-urls&config=default&split=train&offset={offset}&length={length}"

    async def discover(
        self,
        *,
        records: Optional[List[Dict[str, Any]]] = None,
        file_path: Optional[Path] = None,
        session: Optional[aiohttp.ClientSession] = None,
        offset: int = 0,
        limit: int = 100,
    ) -> ConnectorResult:
        rows = records
        if rows is None and file_path and file_path.exists():
            fmt = "csv" if file_path.suffix.lower() == ".csv" else "jsonl"
            parsed = _parse_records_from_text(file_path.read_text(encoding="utf-8"), fmt=fmt)
            rows = parsed if isinstance(parsed, list) else []

        if rows is None:
            rows = []
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                cur_offset = offset
                remaining = max(1, limit)
                while remaining > 0:
                    page_len = min(100, remaining)
                    url = self.HF_ROWS_URL.format(offset=cur_offset, length=page_len)
                    validate_public_http_url(url)
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        if resp.status != 200:
                            if not rows:
                                return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                            break
                        data = await resp.json()
                        batch = [r.get("row", {}) for r in data.get("rows", []) if isinstance(r, dict)]
                        if not batch:
                            break
                        rows.extend(batch)
                        cur_offset += len(batch)
                        remaining -= len(batch)
                        if len(batch) < page_len:
                            break
            finally:
                if close_sess and not session.closed:
                    await session.close()

        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []
        for idx, row in enumerate(rows or []):
            raw_url = str(
                row.get("canonical_url") or row.get("url") or row.get("career_url") or row.get("apply_url") or ""
            ).strip()
            if not raw_url.startswith(("http://", "https://")):
                continue
            detected = detect_board_from_url(raw_url)
            plat_hint = str(row.get("ats_platform") or "").strip().lower()
            provider = detected.provider
            if provider == "custom_website" and plat_hint:
                provider = plat_hint.replace(" ", "_")
            company = str(row.get("company") or row.get("company_name") or detected.tenant_key).strip()
            boards.append(
                BoardCandidate(
                    company_name=company,
                    company_domain=str(row.get("domain") or ""),
                    board_url=detected.board_url or raw_url,
                    api_url=detected.api_url,
                    provider=provider,
                    tenant_key=detected.tenant_key,
                    source_id=self.source_id,
                )
            )
            title = str(row.get("title") or row.get("job_title") or "").strip()
            if title:
                jobs.append(
                    DiscoveryCandidate(
                        source_id=self.source_id,
                        source_record_id=str(row.get("id") or f"latmay-{idx}-{raw_url}"),
                        company_name=company,
                        title=title,
                        raw_url=raw_url,
                        apply_url_hint=str(row.get("apply_url") or ""),
                        ats_provider_hint=provider,
                        ats_tenant_hint=detected.tenant_key,
                    )
                )
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(rows or []))


class GitHubDirectoryConnector(BaseDiscoveryConnector):
    """Reusable connector for GitHub-hosted ATS directories & job datasets."""

    RAW_URL = ""

    async def discover(
        self,
        *,
        records: Optional[Any] = None,
        file_path: Optional[Path] = None,
        raw_url: Optional[str] = None,
        session: Optional[aiohttp.ClientSession] = None,
        limit: Optional[int] = None,
    ) -> ConnectorResult:
        parsed_data = records
        if parsed_data is None and file_path and file_path.exists():
            fmt = "csv" if file_path.suffix.lower() == ".csv" else "jsonl"
            parsed_data = _parse_records_from_text(file_path.read_text(encoding="utf-8"), fmt=fmt)

        target_url = raw_url or self.RAW_URL
        if parsed_data is None and target_url:
            validate_public_http_url(target_url)
            close_sess = session is None
            if session is None:
                session = aiohttp.ClientSession()
            try:
                async with session.get(target_url, timeout=aiohttp.ClientTimeout(total=25)) as resp:
                    if resp.status != 200:
                        return ConnectorResult(self.source_id, status="error", message=f"HTTP {resp.status}")
                    text = await resp.text(errors="replace")
                    fmt = "csv" if target_url.lower().endswith(".csv") else "jsonl"
                    parsed_data = _parse_records_from_text(text, fmt=fmt)
            finally:
                if close_sess and not session.closed:
                    await session.close()

        return self._normalize_parsed(parsed_data, limit=limit)

    def _normalize_parsed(self, parsed_data: Any, *, limit: Optional[int] = None) -> ConnectorResult:
        providers_cfg = load_ats_providers()
        boards: List[BoardCandidate] = []
        jobs: List[DiscoveryCandidate] = []

        # Shape 1: dict keyed by ATS provider -> [slugs] (e.g., mherzog4/job-boards boards.seed.json)
        if isinstance(parsed_data, dict):
            for prov, slugs in parsed_data.items():
                if not isinstance(slugs, list):
                    continue
                for s in slugs:
                    bc = _build_provider_board(
                        provider=str(prov),
                        slug=str(s),
                        source_id=self.source_id,
                        providers_cfg=providers_cfg,
                    )
                    if bc:
                        boards.append(bc)
                        if limit and len(boards) >= limit:
                            return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))
            return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))

        rows = parsed_data if isinstance(parsed_data, list) else []
        if limit:
            rows = rows[:limit]

        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("board_url") or row.get("careers_url") or row.get("website") or "").strip()
            company = str(row.get("company") or row.get("name") or row.get("company_name") or "").strip()
            domain = str(row.get("domain") or "").strip()
            prov_hint = str(row.get("ats_vendor") or row.get("platform") or row.get("ats") or row.get("provider") or "").strip()
            slug_hint = str(row.get("board_slug") or row.get("slug") or "").strip()

            bc = _build_provider_board(
                provider=prov_hint,
                slug=slug_hint,
                company_name=company,
                company_domain=domain,
                board_url=url,
                source_id=self.source_id,
                providers_cfg=providers_cfg,
            )
            if bc:
                boards.append(bc)

            title = str(row.get("title") or row.get("job_title") or "").strip()
            if title and url:
                jobs.append(
                    DiscoveryCandidate(
                        source_id=self.source_id,
                        source_record_id=str(row.get("id") or f"{self.source_id}-{idx}"),
                        company_name=company or domain or slug_hint or "Unknown",
                        company_domain=domain,
                        title=title,
                        raw_url=url,
                        apply_url_hint=str(row.get("apply_url") or ""),
                        ats_provider_hint=prov_hint.lower(),
                        ats_job_id_hint=str(row.get("job_id") or row.get("ats_job_id") or ""),
                        requisition_id_hint=str(row.get("requisition_id") or ""),
                        location=str(row.get("location") or ""),
                        description=str(row.get("description") or ""),
                    )
                )
        return ConnectorResult(self.source_id, boards=boards, jobs=jobs, status="ok", records_consumed=len(rows))


class LastRoundConnector(GitHubDirectoryConnector):
    source_id = "lastround_ats"
    RAW_URL = "https://raw.githubusercontent.com/fyrosofttech/lastroundai-hiring-data/main/ats-directory/lastroundai-ats-company-directory-2026-08.csv"


class JobBoardsRepoConnector(GitHubDirectoryConnector):
    source_id = "job_boards_gh"
    RAW_URL = "https://raw.githubusercontent.com/mherzog4/job-boards/main/boards.seed.json"


class OpenApplyConnector(GitHubDirectoryConnector):
    source_id = "openapply"
    RAW_URL = "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_greenhouse_FINAL.txt"
    PROVIDER_FILES = {
        "greenhouse": "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_greenhouse_FINAL.txt",
        "lever": "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_lever_FINAL.txt",
        "ashby": "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_ashby_FINAL.txt",
        "smartrecruiters": "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_smartrecruiters_FINAL.txt",
        "rippling": "https://raw.githubusercontent.com/edwarddgao/openapply/main/slugs/cc_rippling_FINAL.txt",
    }

    async def discover(
        self,
        *,
        provider: str = "greenhouse",
        records: Optional[Any] = None,
        file_path: Optional[Path] = None,
        raw_url: Optional[str] = None,
        session: Optional[aiohttp.ClientSession] = None,
        limit: Optional[int] = 200,
    ) -> ConnectorResult:
        url = raw_url or self.PROVIDER_FILES.get(provider, self.RAW_URL)
        res = await super().discover(records=records, file_path=file_path, raw_url=url, session=session, limit=limit)
        if res.status == "ok" and records is None and file_path is None:
            # Lines parsed as {"slug": line} lack provider context unless attached
            providers_cfg = load_ats_providers()
            fixed: List[BoardCandidate] = []
            for bc in res.boards:
                built = _build_provider_board(
                    provider=provider,
                    slug=bc.tenant_key,
                    source_id=self.source_id,
                    providers_cfg=providers_cfg,
                )
                if built:
                    fixed.append(built)
            res.boards = fixed
        return res

    def _normalize_parsed(self, parsed_data: Any, *, limit: Optional[int] = None) -> ConnectorResult:
        if isinstance(parsed_data, list) and parsed_data and all(isinstance(r, dict) and set(r.keys()) == {"slug"} for r in parsed_data):
            rows = parsed_data[:limit] if limit else parsed_data
            providers_cfg = load_ats_providers()
            boards = [
                b for r in rows
                if (b := _build_provider_board(provider="greenhouse", slug=r["slug"], source_id=self.source_id, providers_cfg=providers_cfg))
            ]
            return ConnectorResult(self.source_id, boards=boards, status="ok", records_consumed=len(boards))
        return super()._normalize_parsed(parsed_data, limit=limit)


class CompanyDatasetConnector(GitHubDirectoryConnector):
    source_id = "company_dataset"


class OpenJobsDataConnector(GitHubDirectoryConnector):
    source_id = "open_jobs_data"
    RAW_URL = "https://raw.githubusercontent.com/ConorsCode/open-jobs-data/main/companies.json"


class AtsScrapersConnector(GitHubDirectoryConnector):
    source_id = "ats_scrapers"
    RAW_URL = "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/greenhouse.csv"
    PROVIDER_FILES = {
        "greenhouse": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/greenhouse.csv",
        "lever": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/lever.csv",
        "ashby": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/ashby.csv",
        "bamboohr": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/bamboohr.csv",
        "smartrecruiters": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/smartrecruiters.csv",
        "workable": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/workable.csv",
        "recruitee": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/recruitee.csv",
        "personio": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/personio.csv",
        "pinpoint": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/pinpoint.csv",
        "teamtailor": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/teamtailor.csv",
        "rippling": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/rippling.csv",
        "breezy": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/breezy.csv",
        "workday": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/workday.csv",
        "icims": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/icims.csv",
        "oracle_recruiting": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/oracle.csv",
        "sap_successfactors": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/successfactors.csv",
        "jobvite": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/jobvite.csv",
        "jazzhr": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/jazzhr.csv",
        "ukg": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/ukg.csv",
        "dayforce": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/dayforce.csv",
        "adp_recruiting": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/adp.csv",
        "taleo": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/taleo.csv",
        "zoho_recruit": "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/zoho_recruit.csv",
    }


class OpenAtsFeedConnector(GitHubDirectoryConnector):
    source_id = "open_ats_feed"
    RAW_URL = "https://raw.githubusercontent.com/veresk06/open-ats-feed/main/docs/data/all.csv"


class FreeHireCompatConnector(GitHubDirectoryConnector):
    """
    Self-hosted open-source compatible catalog logic derived from FreeHire architecture.
    Never calls hosted non-commercial freehire.me endpoints for commercial aggregation.
    """

    source_id = "freehire_compat"


class PendingVerificationConnector(BaseDiscoveryConnector):
    """Explicit placeholder for unverified repository references (never silently skipped or faked)."""

    async def discover(self, **kwargs: Any) -> ConnectorResult:
        return ConnectorResult(
            source_id=self.source_id,
            status="pending_verification",
            message=f"Source '{self.source_id}' is marked pending_verification in config/sources.yaml.",
        )
