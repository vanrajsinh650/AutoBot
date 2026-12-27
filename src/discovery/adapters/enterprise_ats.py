"""
Provider-specific adapters for 11 Enterprise & Regional ATS Providers:
iCIMS, Oracle Recruiting Cloud, SAP SuccessFactors, Taleo, Jobvite, JazzHR,
UKG, Dayforce, ADP Recruiting, Zoho Recruit, and Recruit CRM.

Uses authentic provider REST APIs, RSS/XML sitemaps, and structured extraction:
- Oracle Recruiting: `/hcmRestApi/resources/latest/recruitingCEJobRequisitions` with `expand=requisitionList.secondaryLocations`
- ADP Recruiting: `/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions?cid=...&ccId=...&$top=50`
- UKG (UltiPro): POST `/JobBoardView/LoadSearchResults` returning `opportunities` JSON
- Zoho Recruit: `/jobs/Careers/rss` XML feed with Schema.org / DOM fallback
- SAP SuccessFactors: `/sitemap.xml` (`*.jobs2web.com`) & Schema.org `JobPosting` / `/job/` path parser
- Taleo: `viewRequisition` title + paired `applyRequisition` URL by `rid`
- Dayforce: public SSR / `__NEXT_DATA__` / respectful read-only Chromium portal listing when 200 SPA shell
- Recruit CRM: `{slug}.recruitcrm.io/jobs` & `app.recruitcrm.io/jobs/{slug}` Schema.org/DOM parser
"""

from dataclasses import dataclass
from datetime import datetime
import hashlib
import html as html_lib
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse
import xml.etree.ElementTree as ET

import aiohttp
from bs4 import BeautifulSoup

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    extract_schema_org_job_postings,
    fetch_ats_payload,
    strip_html,
)
from src.discovery.models import EmploymentType, NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_ats_url, validate_board_slug
from src.discovery.verification.freshness_intl import parse_iso_timestamp
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


@dataclass(frozen=True)
class EnterpriseProviderSpec:
    source_type: SourceType
    label: str
    url_template: str
    expect: str = "text"  # "json" or "text"
    auth_required: bool = True
    job_href_pattern: str = r"/(job|jobs|requisition|career|apply|opening)/"


ENTERPRISE_SPECS: Dict[SourceType, EnterpriseProviderSpec] = {
    SourceType.ICIMS: EnterpriseProviderSpec(
        SourceType.ICIMS, "iCIMS", "https://careers-{board}.icims.com/jobs/search?ss=1&in_iframe=1", "text", True, r"/jobs/\d+"
    ),
    SourceType.ORACLE_RECRUITING: EnterpriseProviderSpec(
        SourceType.ORACLE_RECRUITING,
        "Oracle Recruiting",
        "https://{board}.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber=CX,limit=50,offset=0",
        "json",
        True,
        r"/job/",
    ),
    SourceType.SAP_SUCCESSFACTORS: EnterpriseProviderSpec(
        SourceType.SAP_SUCCESSFACTORS,
        "SAP SuccessFactors",
        "https://{board}.jobs2web.com/sitemap.xml",
        "text",
        True,
        r"(/job/|jobId=|career\?)",
    ),
    SourceType.TALEO: EnterpriseProviderSpec(
        SourceType.TALEO,
        "Taleo",
        "https://{board}.taleo.net/careersection/ex/jobsearch.ftl",
        "text",
        True,
        r"(viewRequisition|applyRequisition|jobdetail|job=)",
    ),
    SourceType.JOBVITE: EnterpriseProviderSpec(
        SourceType.JOBVITE, "Jobvite", "https://jobs.jobvite.com/{board}/jobs", "text", False, r"/job/[a-zA-Z0-9]+"
    ),
    SourceType.JAZZHR: EnterpriseProviderSpec(
        SourceType.JAZZHR, "JazzHR", "https://{board}.applytojob.com/apply", "text", False, r"/apply/[a-zA-Z0-9]+"
    ),
    SourceType.UKG: EnterpriseProviderSpec(
        SourceType.UKG, "UKG", "https://recruiting.ultipro.com/{board}", "json", True, r"(OpportunityDetail|jobId=)"
    ),
    SourceType.DAYFORCE: EnterpriseProviderSpec(
        SourceType.DAYFORCE, "Dayforce", "https://jobs.dayforcehcm.com/en-US/{board}/CANDIDATEPORTAL", "text", True, r"/jobs/\d+"
    ),
    SourceType.ADP_RECRUITING: EnterpriseProviderSpec(
        SourceType.ADP_RECRUITING,
        "ADP Recruiting",
        "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions?cid={board}",
        "json",
        True,
        r"jobId=",
    ),
    SourceType.ZOHO_RECRUIT: EnterpriseProviderSpec(
        SourceType.ZOHO_RECRUIT, "Zoho Recruit", "https://{board}.zohorecruit.com/jobs/Careers/rss", "text", False, r"/jobs/Careers/\d+"
    ),
    SourceType.RECRUIT_CRM: EnterpriseProviderSpec(
        SourceType.RECRUIT_CRM, "Recruit CRM", "https://{board}.recruitcrm.io/jobs", "text", False, r"/jobs/"
    ),
}


class EnterprisePortalAdapter(BaseJobSourceAdapter):
    """Unified base adapter routing each enterprise ATS provider to its real endpoint."""

    SOURCE_TYPE: SourceType = SourceType.ICIMS

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        spec = ENTERPRISE_SPECS[self.SOURCE_TYPE]
        raw_slug = (self.config.board_token_or_slug or "").strip()

        if self.config.base_url:
            host = (urlparse(self.config.base_url).hostname or "board").split(".")[0]
            board = re.sub(r"[^a-zA-Z0-9_\-]", "", host) or "board"
            base_url = self.config.base_url
        else:
            try:
                board = validate_board_slug(raw_slug)
            except SSRFValidationError as e:
                logger.error(f"[discovery]SSRF Blocked: Invalid {spec.label} board slug: {e}")
                return []
            base_url = spec.url_template.format(board=board)

        now_iso = datetime.now().isoformat()

        # Provider-specific fetch & parse dispatches
        if self.SOURCE_TYPE == SourceType.ORACLE_RECRUITING:
            jobs = await self._fetch_oracle(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.ADP_RECRUITING:
            jobs = await self._fetch_adp(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.UKG:
            jobs = await self._fetch_ukg(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.ZOHO_RECRUIT:
            jobs = await self._fetch_zoho(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.SAP_SUCCESSFACTORS:
            jobs = await self._fetch_sap(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.TALEO:
            jobs = await self._fetch_taleo(base_url, board, session, now_iso)
        elif self.SOURCE_TYPE == SourceType.DAYFORCE:
            jobs = await self._fetch_dayforce(base_url, board, session, now_iso)
        else:
            payload = await fetch_ats_payload(
                base_url, source_type=spec.source_type, label=spec.label, board=board, session=session, expect=spec.expect
            )
            if payload is None:
                return []
            if spec.expect == "json" and isinstance(payload, dict):
                jobs = self._parse_json_payload(payload, spec, board, base_url, now_iso)
            elif isinstance(payload, str):
                jobs = self._parse_html_payload(payload, spec, board, base_url, now_iso)
            else:
                jobs = []

        self.is_last_sync_complete = True
        return jobs

    async def _fetch_oracle(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        parsed = urlparse(base_url)
        host = parsed.netloc or f"{board}.oraclecloud.com"
        m = re.search(r"/sites/([^/?#]+)", parsed.path or "")
        site = m.group(1) if m else "CX"
        if "/hcmRestApi/" in base_url:
            api_url = base_url
        else:
            api_url = (
                f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                f"?onlyData=true&expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber={site},limit=50,offset=0"
            )
        payload = await fetch_ats_payload(
            api_url,
            source_type=SourceType.ORACLE_RECRUITING,
            label="Oracle Recruiting",
            board=board,
            session=session,
            expect="json",
        )
        if not isinstance(payload, dict):
            return []
        return self._parse_oracle_payload(payload, host, site, board, now_iso)

    def _parse_oracle_payload(self, payload: Dict[str, Any], host: str, site: str, board: str, now_iso: str) -> List[NormalizedJob]:
        items: List[Dict[str, Any]] = []
        for top in payload.get("items") or []:
            if isinstance(top, dict) and isinstance(top.get("requisitionList"), list):
                items.extend(r for r in top["requisitionList"] if isinstance(r, dict))
        out: List[NormalizedJob] = []
        for item in items:
            jid = str(item.get("Id") or item.get("requisitionId") or "").strip()
            title = str(item.get("Title") or "").strip()
            if not jid or not title:
                continue
            loc = str(item.get("PrimaryLocation") or "").strip()
            country = str(item.get("PrimaryLocationCountry") or resolve_job_country(loc, title) or "").strip()
            desc = strip_html(str(item.get("ShortDescriptionStr") or title))
            wp_code = str(item.get("WorkplaceTypeCode") or "")
            workplace = detect_workplace_type(f"{loc} {wp_code}", title)
            posted = parse_iso_timestamp(item.get("PostedDate"))
            expires = parse_iso_timestamp(item.get("PostingEndDate"))
            job_url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{jid}"
            job = NormalizedJob(
                stable_id=f"oracle_recruiting:{board}:{jid}",
                source_name=self.config.name or "Oracle Recruiting",
                source_type=SourceType.ORACLE_RECRUITING,
                title=title,
                company=self.config.name or board,
                description=desc,
                employment_type=classify_employment_type(title),
                location=loc,
                country=country,
                is_remote=workplace == "remote" or detect_remote(loc, wp_code),
                workplace_type=workplace,
                publication_date=posted,
                discovered_at=now_iso,
                last_verified_at=now_iso,
                expires_at=expires,
                application_url=job_url,
                raw_data={**item, "requisition_id": jid, "posted_at": posted, "expires_at": expires, "auth_required": True},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)
        return out

    async def _fetch_adp(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        parsed = urlparse(base_url)
        qs = parse_qs(parsed.query)
        cid = (qs.get("cid") or [board])[0]
        ccid = (qs.get("ccId") or ["19000101_000001"])[0]
        if not cid or cid.lower() == "workforcenow":
            return []
        api_url = (
            f"https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
            f"?cid={cid}&ccId={ccid}&%24top=50"
        )
        payload = await fetch_ats_payload(
            api_url,
            source_type=SourceType.ADP_RECRUITING,
            label="ADP Recruiting",
            board=cid[:16],
            session=session,
            expect="json",
        )
        if not isinstance(payload, dict):
            return []
        reqs = payload.get("jobRequisitions") or []
        out: List[NormalizedJob] = []
        for item in reqs:
            if not isinstance(item, dict):
                continue
            jid = str(item.get("itemID") or "").strip()
            req_id = str(item.get("clientRequisitionID") or jid).strip()
            title = str(item.get("requisitionTitle") or "").strip()
            if not jid or not title:
                continue
            locs = item.get("requisitionLocations") or []
            loc_str = ""
            country = ""
            if isinstance(locs, list) and locs:
                l0 = locs[0] if isinstance(locs[0], dict) else {}
                nc = l0.get("nameCode") if isinstance(l0.get("nameCode"), dict) else {}
                addr = l0.get("address") if isinstance(l0.get("address"), dict) else {}
                loc_str = str(nc.get("shortName") or addr.get("cityName") or "").strip()
                country = str((addr.get("countryCode") or "") if isinstance(addr.get("countryCode"), str) else "").strip()
            if not country:
                country = resolve_job_country(loc_str, title) or ""
            posted = parse_iso_timestamp(item.get("postDate"))
            wl = item.get("workLevelCode") if isinstance(item.get("workLevelCode"), dict) else {}
            wl_name = str(wl.get("shortName") or "")
            app_url = f"https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid={cid}&ccId={ccid}&jobId={jid}&lang=en_US"
            job = NormalizedJob(
                stable_id=f"adp_recruiting:{cid[:16]}:{jid}",
                source_name=self.config.name or "ADP Recruiting",
                source_type=SourceType.ADP_RECRUITING,
                title=title,
                company=self.config.name or cid[:12],
                description=f"{title} | {loc_str} | {wl_name}".strip(" |"),
                employment_type=classify_employment_type(f"{title} {wl_name}"),
                location=loc_str,
                country=country,
                is_remote=detect_remote(loc_str, title),
                workplace_type=detect_workplace_type(loc_str, title),
                publication_date=posted,
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=app_url,
                raw_data={**item, "requisition_id": req_id, "posted_at": posted, "auth_required": True},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)
        return out

    async def _fetch_ukg(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        parsed = urlparse(base_url)
        host = parsed.netloc or "recruiting.ultipro.com"
        parts = [p for p in (parsed.path or "").split("/") if p]
        if "JobBoard" in parts:
            idx = parts.index("JobBoard")
            comp = parts[idx - 1] if idx > 0 else board
            bid = parts[idx + 1] if idx + 1 < len(parts) else ""
        elif len(parts) >= 2:
            comp, bid = parts[0], parts[1]
        else:
            return []
        if not bid:
            return []
        api_url = f"https://{host}/{comp}/JobBoard/{bid}/JobBoardView/LoadSearchResults"
        body = {
            "opportunitySearch": {
                "Top": 50,
                "Skip": 0,
                "QueryString": "",
                "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}],
                "Filters": [],
            },
            "matchCriteria": {
                "PreferredJobs": [],
                "Educations": [],
                "LicenseAndCertifications": [],
                "Skills": [],
                "hasNoLicenses": False,
                "EducationalLevel": "",
            },
        }
        payload = await fetch_ats_payload(
            api_url,
            source_type=SourceType.UKG,
            label="UKG",
            board=comp,
            session=session,
            expect="json",
            method="POST",
            json_body=body,
            extra_headers={"Accept": "application/json", "Content-Type": "application/json", "Referer": base_url},
        )
        if not isinstance(payload, dict):
            return []
        out: List[NormalizedJob] = []
        for op in payload.get("opportunities") or []:
            if not isinstance(op, dict):
                continue
            oid = str(op.get("Id") or "").strip()
            title = str(op.get("Title") or "").strip()
            if not oid or not title:
                continue
            req_num = str(op.get("RequisitionNumber") or oid).strip()
            locs = op.get("Locations") or []
            loc_str = ""
            country = ""
            if isinstance(locs, list) and locs and isinstance(locs[0], dict):
                addr = locs[0].get("Address") if isinstance(locs[0].get("Address"), dict) else {}
                city = addr.get("City") or ""
                state = (addr.get("State") or {}).get("Code") or ""
                cobj = addr.get("Country") or {}
                country = str(cobj.get("Name") or cobj.get("Code") or "").strip()
                loc_str = ", ".join(p for p in (city, state, country) if p) or str(locs[0].get("LocalizedName") or "")
            posted = parse_iso_timestamp(op.get("PostedDate"))
            desc = strip_html(str(op.get("BriefDescription") or title))
            jlt = str(op.get("JobLocationType") or "")
            app_url = f"https://{host}/{comp}/JobBoard/{bid}/OpportunityDetail?opportunityId={oid}"
            job = NormalizedJob(
                stable_id=f"ukg:{comp}:{oid}",
                source_name=self.config.name or "UKG",
                source_type=SourceType.UKG,
                title=title,
                company=self.config.name or comp,
                description=desc,
                employment_type=EmploymentType.FULL_TIME if op.get("FullTime", True) else EmploymentType.PART_TIME,
                location=loc_str,
                country=country or resolve_job_country(loc_str, desc) or "",
                is_remote=detect_remote(loc_str, f"{jlt} {title}"),
                workplace_type=detect_workplace_type(loc_str, f"{jlt} {title}"),
                publication_date=posted,
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=app_url,
                raw_data={**op, "requisition_id": req_num, "posted_at": posted, "auth_required": True},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)
        return out

    async def _fetch_zoho(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        parsed = urlparse(base_url)
        host = parsed.netloc or f"{board}.zohorecruit.com"
        rss_url = f"https://{host}/jobs/Careers/rss"
        rss_text = await fetch_ats_payload(
            rss_url, source_type=SourceType.ZOHO_RECRUIT, label="Zoho Recruit", board=board, session=session, expect="text"
        )
        out: List[NormalizedJob] = []
        if isinstance(rss_text, str) and "<item>" in rss_text:
            try:
                root = ET.fromstring(rss_text.encode("utf-8", errors="ignore"))
                ch_title = (root.findtext("./channel/title") or "").replace(" - Careers", "").strip()
                for item in root.findall("./channel/item"):
                    title = html_lib.unescape(str(item.findtext("title") or "").strip())
                    link = str(item.findtext("link") or "").strip()
                    desc = strip_html(str(item.findtext("description") or title))
                    pub = parse_iso_timestamp(item.findtext("pubDate"))
                    m_id = re.search(r"/Careers/(\d+)", link)
                    jid = m_id.group(1) if m_id else hashlib.sha256(link.encode()).hexdigest()[:16]
                    if not title or not link:
                        continue
                    clean_link = link.split("?")[0]
                    loc_m = re.search(r"Location:\s*([^\n<]+)", desc, re.I)
                    loc = loc_m.group(1).strip() if loc_m else ""
                    job = NormalizedJob(
                        stable_id=f"zoho_recruit:{board}:{jid}",
                        source_name=self.config.name or ch_title or "Zoho Recruit",
                        source_type=SourceType.ZOHO_RECRUIT,
                        title=title,
                        company=self.config.name or ch_title or board,
                        description=desc,
                        employment_type=classify_employment_type(title),
                        location=loc,
                        country=resolve_job_country(loc, desc) or "",
                        is_remote=detect_remote(loc, f"{title} {desc}"),
                        workplace_type=detect_workplace_type(loc, f"{title} {desc}"),
                        publication_date=pub,
                        discovered_at=now_iso,
                        last_verified_at=now_iso,
                        application_url=clean_link,
                        raw_data={"link": link, "posted_at": pub, "auth_required": False},
                    )
                    job.fingerprint = job.compute_fingerprint()
                    out.append(job)
                if out:
                    return out
            except ET.ParseError:
                pass
        return []

    async def _fetch_sap(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        parsed = urlparse(base_url)
        host = parsed.netloc or f"{board}.jobs2web.com"
        out: List[NormalizedJob] = []
        if host.endswith(".jobs2web.com"):
            sm_url = f"https://{host}/sitemap.xml"
            sm_text = await fetch_ats_payload(
                sm_url, source_type=SourceType.SAP_SUCCESSFACTORS, label="SAP SuccessFactors", board=board, session=session, expect="text"
            )
            if isinstance(sm_text, str) and "<loc>" in sm_text:
                seen: set[str] = set()
                for loc_url in re.findall(r"<loc>\s*([^<]+)\s*</loc>", sm_text):
                    if "/job/" not in loc_url or loc_url in seen:
                        continue
                    seen.add(loc_url)
                    parts = [p for p in urlparse(loc_url).path.split("/") if p]
                    jid = parts[-1] if parts else hashlib.sha256(loc_url.encode()).hexdigest()[:12]
                    slug_part = unquote(parts[-2] if len(parts) >= 2 else "Open Role").replace("-", " ")
                    title = slug_part.strip() or f"Job {jid}"
                    loc_hint = parts[-2].split("-")[0] if "-" in parts[-2] else ""
                    job = NormalizedJob(
                        stable_id=f"sap_successfactors:{board}:{jid}",
                        source_name=self.config.name or "SAP SuccessFactors",
                        source_type=SourceType.SAP_SUCCESSFACTORS,
                        title=title,
                        company=self.config.name or board,
                        description=f"{title} ({loc_url})",
                        employment_type=classify_employment_type(title),
                        location=loc_hint,
                        country=resolve_job_country(loc_hint, title) or "",
                        is_remote=detect_remote(title),
                        workplace_type=detect_workplace_type(title),
                        discovered_at=now_iso,
                        last_verified_at=now_iso,
                        application_url=loc_url,
                        raw_data={"requisition_id": jid, "auth_required": True},
                    )
                    job.fingerprint = job.compute_fingerprint()
                    out.append(job)
                if out:
                    return out

        payload = await fetch_ats_payload(
            base_url, source_type=SourceType.SAP_SUCCESSFACTORS, label="SAP SuccessFactors", board=board, session=session, expect="text"
        )
        if isinstance(payload, str):
            return self._parse_html_payload(payload, ENTERPRISE_SPECS[SourceType.SAP_SUCCESSFACTORS], board, base_url, now_iso)
        return []

    async def _fetch_taleo(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        payload = await fetch_ats_payload(
            base_url, source_type=SourceType.TALEO, label="Taleo", board=board, session=session, expect="text"
        )
        if not isinstance(payload, str):
            return []
        soup = BeautifulSoup(payload, "html.parser")
        apply_by_rid: Dict[str, str] = {}
        view_items: List[tuple[str, str, str]] = []
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            full = urljoin(base_url, href)
            qs = parse_qs(urlparse(full).query)
            rid = (qs.get("rid") or [""])[0]
            txt = a.get_text(" ", strip=True)
            if "applyrequisition" in href.lower() and rid:
                apply_by_rid[rid] = full
            elif ("viewrequisition" in href.lower() or "jobdetail" in href.lower()) and txt and len(txt) >= 3:
                if txt.lower() not in ("apply", "view", "details"):
                    view_items.append((rid or hashlib.sha256(full.encode()).hexdigest()[:12], txt, full))
        out: List[NormalizedJob] = []
        seen_rids: set[str] = set()
        for rid, title, view_url in view_items:
            if rid in seen_rids:
                continue
            seen_rids.add(rid)
            app_url = apply_by_rid.get(rid, view_url)
            job = NormalizedJob(
                stable_id=f"taleo:{board}:{rid}",
                source_name=self.config.name or "Taleo",
                source_type=SourceType.TALEO,
                title=title,
                company=self.config.name or board,
                description=title,
                employment_type=classify_employment_type(title),
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=app_url,
                raw_data={"requisition_id": rid, "job_url": view_url, "apply_url": apply_by_rid.get(rid, ""), "auth_required": True},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)
        if not out:
            return self._parse_html_payload(payload, ENTERPRISE_SPECS[SourceType.TALEO], board, base_url, now_iso)
        return out

    async def _fetch_dayforce(self, base_url: str, board: str, session: Optional[aiohttp.ClientSession], now_iso: str) -> List[NormalizedJob]:
        # Static HTTP first (Schema.org or SSR HTML)
        payload = await fetch_ats_payload(
            base_url, source_type=SourceType.DAYFORCE, label="Dayforce", board=board, session=session, expect="text", allow_redirects=True
        )
        if isinstance(payload, str):
            static_jobs = self._parse_html_payload(payload, ENTERPRISE_SPECS[SourceType.DAYFORCE], board, base_url, now_iso)
            if static_jobs:
                return static_jobs
            # If 200 OK Next.js SPA shell on permitted dayforcehcm.com, perform read-only card listing extraction
            if "__NEXT_DATA__" in payload:
                try:
                    validate_ats_url(base_url, expected_source_type=SourceType.DAYFORCE)
                    from playwright.async_api import async_playwright
                    async with async_playwright() as p:
                        browser = await p.chromium.launch(headless=True)
                        try:
                            page = await browser.new_page()
                            await page.goto(base_url, wait_until="domcontentloaded", timeout=15000)
                            await page.wait_for_timeout(2500)
                            links = await page.eval_on_selector_all(
                                "a[href]",
                                "els => els.map(e => ({href: e.href, text: (e.innerText||'').trim()})).filter(x => x.href.includes('/jobs/') || x.href.includes('/Posting/'))",
                            )
                        finally:
                            await browser.close()
                    out: List[NormalizedJob] = []
                    seen_urls: set[str] = set()
                    for item in links or []:
                        href = str(item.get("href") or "").strip()
                        raw_txt = str(item.get("text") or "").strip()
                        if not href or href in seen_urls or raw_txt.lower() in ("read more", "view job", "apply"):
                            continue
                        seen_urls.add(href)
                        lines = [l.strip() for l in raw_txt.splitlines() if l.strip()]
                        title = lines[0] if lines else ""
                        if not title:
                            continue
                        req_id = ""
                        for l in lines[1:]:
                            m_req = re.search(r"Req#?\s*([A-Za-z0-9\-]+)", l, re.I)
                            if m_req:
                                req_id = m_req.group(1)
                        jid = href.rstrip("/").rsplit("/", 1)[-1] or hashlib.sha256(href.encode()).hexdigest()[:12]
                        job = NormalizedJob(
                            stable_id=f"dayforce:{board}:{jid}",
                            source_name=self.config.name or "Dayforce",
                            source_type=SourceType.DAYFORCE,
                            title=title,
                            company=self.config.name or board,
                            description=raw_txt,
                            employment_type=classify_employment_type(title),
                            discovered_at=now_iso,
                            last_verified_at=now_iso,
                            application_url=href,
                            raw_data={"requisition_id": req_id or jid, "auth_required": True},
                        )
                        job.fingerprint = job.compute_fingerprint()
                        out.append(job)
                    return out
                except Exception as exc:
                    logger.debug(f"[discovery] Dayforce read-only browser fallback skipped for '{board}': {exc}")
        return []

    def _parse_json_payload(
        self, payload: Dict[str, Any], spec: EnterpriseProviderSpec, board: str, base_url: str, now_iso: str
    ) -> List[NormalizedJob]:
        items: List[Dict[str, Any]] = []
        if isinstance(payload.get("items"), list):
            for top in payload["items"]:
                if isinstance(top, dict) and isinstance(top.get("requisitionList"), list):
                    items.extend(r for r in top["requisitionList"] if isinstance(r, dict))
                elif isinstance(top, dict):
                    items.append(top)
        elif isinstance(payload.get("jobRequisitions"), list):
            items.extend(r for r in payload["jobRequisitions"] if isinstance(r, dict))

        out: List[NormalizedJob] = []
        for item in items:
            jid = str(item.get("Id") or item.get("requisitionId") or item.get("itemID") or "").strip()
            title = str(item.get("Title") or item.get("requisitionTitle") or item.get("title") or "").strip()
            if not jid or not title:
                continue
            loc = str(item.get("PrimaryLocation") or item.get("location") or "").strip()
            desc = strip_html(str(item.get("ShortDescriptionStr") or item.get("description") or title))
            app_url = str(item.get("ExternalApplyUrl") or item.get("applyUrl") or "").strip() or base_url
            job = NormalizedJob(
                stable_id=f"{spec.source_type.value}:{board}:{jid}",
                source_name=self.config.name or spec.label,
                source_type=spec.source_type,
                title=title,
                company=self.config.name or board,
                description=desc,
                employment_type=classify_employment_type(title),
                location=loc,
                country=resolve_job_country(loc, desc) or "",
                is_remote=detect_remote(loc, desc),
                workplace_type=detect_workplace_type(loc, desc),
                publication_date=parse_iso_timestamp(item.get("PostedDate") or item.get("postDate")),
                discovered_at=now_iso,
                last_verified_at=now_iso,
                application_url=app_url,
                raw_data={**item, "requisition_id": jid, "auth_required": spec.auth_required},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)
        return out

    def _parse_html_payload(
        self, html_text: str, spec: EnterpriseProviderSpec, board: str, base_url: str, now_iso: str
    ) -> List[NormalizedJob]:
        out: List[NormalizedJob] = []
        seen: set[str] = set()

        for item in extract_schema_org_job_postings(html_text, page_url=base_url):
            title = str(item.get("title") or item.get("name") or "").strip()
            job_url = str(item.get("url") or base_url).strip()
            jid = hashlib.sha256(f"{job_url}|{title}".encode()).hexdigest()[:16]
            if not title or jid in seen:
                continue
            seen.add(jid)
            desc = strip_html(str(item.get("description") or title))
            posted = parse_iso_timestamp(item.get("datePosted"))
            expires = parse_iso_timestamp(item.get("validThrough"))
            job = NormalizedJob(
                stable_id=f"{spec.source_type.value}:{board}:{jid}",
                source_name=self.config.name or spec.label,
                source_type=spec.source_type,
                title=title,
                company=self.config.name or board,
                description=desc,
                employment_type=classify_employment_type(title),
                publication_date=posted,
                discovered_at=now_iso,
                last_verified_at=now_iso,
                expires_at=expires,
                application_url=urljoin(base_url, job_url),
                raw_data={**item, "posted_at": posted, "expires_at": expires, "auth_required": spec.auth_required},
            )
            job.fingerprint = job.compute_fingerprint()
            out.append(job)

        if not out:
            soup = BeautifulSoup(html_text, "html.parser")
            pat = re.compile(spec.job_href_pattern, re.IGNORECASE)
            for a in soup.find_all("a", href=True):
                href = str(a["href"]).strip()
                title = a.get_text(" ", strip=True)
                if not title or len(title) < 4 or not pat.search(href):
                    continue
                if title.lower() in ("apply", "read more", "learn more", "view all"):
                    continue
                full_url = urljoin(base_url, href)
                jid = hashlib.sha256(full_url.encode()).hexdigest()[:16]
                if jid in seen:
                    continue
                seen.add(jid)
                job = NormalizedJob(
                    stable_id=f"{spec.source_type.value}:{board}:{jid}",
                    source_name=self.config.name or spec.label,
                    source_type=spec.source_type,
                    title=title,
                    company=self.config.name or board,
                    description=title,
                    employment_type=classify_employment_type(title),
                    discovered_at=now_iso,
                    last_verified_at=now_iso,
                    application_url=full_url,
                    raw_data={"href": href, "title": title, "auth_required": spec.auth_required},
                )
                job.fingerprint = job.compute_fingerprint()
                out.append(job)

        return out


class ICIMSAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.ICIMS


class OracleRecruitingAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.ORACLE_RECRUITING


class SAPSuccessFactorsAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.SAP_SUCCESSFACTORS


class TaleoAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.TALEO


class JobviteAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.JOBVITE


class JazzHRAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.JAZZHR


class UKGAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.UKG


class DayforceAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.DAYFORCE


class ADPRecruitingAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.ADP_RECRUITING


class ZohoRecruitAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.ZOHO_RECRUIT


class RecruitCRMAdapter(EnterprisePortalAdapter):
    SOURCE_TYPE = SourceType.RECRUIT_CRM
