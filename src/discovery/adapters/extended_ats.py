"""
Provider-specific adapters for 30+ Permanently Free Public ATS Platforms (Phase 11).

Covers:
- Direct public JSON APIs: PeopleForce, Manatal, Talexio, Jibe, Eightfold (PCSX)
- SSR JSON / __NEXT_DATA__ / Schema.org / DOM career boards:
  CareerPlug, Loxo, ApplicantPro, ClearCompany (incl. hrmdirect), Freshteam, Avature,
  CareersPage, ApplicantAI, Gem, Join, JobAps, Paylocity, Paycom, BrassRing,
  TalentLyft, Getro, Softgarden, d.vinci, Trakstar, Homerun, Dover, Comeet,
  TalentReef, Paycor, HireHive, Paradox, SageHR.

Strict invariants:
- SSRF validation via `validate_ats_url` before every network request.
- NEVER invent missing `publication_date` values (`""` when unavailable).
- Respects HTTP 403/429/202 WAF barriers without circumvention.
"""

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from src.discovery.adapters.base import (
    BaseJobSourceAdapter,
    classify_employment_type,
    detect_remote,
    detect_workplace_type,
    extract_schema_org_job_postings,
    fetch_ats_payload,
    parse_safe_xml,
    strip_html,
)
from src.discovery.models import EmploymentType, NormalizedJob, SourceType
from src.discovery.security import SSRFValidationError, validate_ats_url
from src.discovery.verification.freshness_intl import parse_iso_timestamp, utc_now_iso
from src.matching.eligibility import resolve_job_country
from src.utils.logger import logger


@dataclass(frozen=True)
class ExtendedProviderSpec:
    source_type: SourceType
    label: str
    url_template: str
    expect: str = "text"  # "json" | "text"
    job_href_pattern: str = r"/(job|jobs|vacancy|vacancies|career|opening|position|p)/"


EXTENDED_SPECS: Dict[SourceType, ExtendedProviderSpec] = {
    SourceType.PEOPLEFORCE: ExtendedProviderSpec(
        SourceType.PEOPLEFORCE, "PeopleForce", "https://{board}.peopleforce.io/careers", "json", r"/careers/v/\d+"
    ),
    SourceType.MANATAL: ExtendedProviderSpec(
        SourceType.MANATAL, "Manatal", "https://api.manatal.com/open/v3/career-page/{board}/jobs/", "json", r"/job/"
    ),
    SourceType.TALEXIO: ExtendedProviderSpec(
        SourceType.TALEXIO, "Talexio", "https://{board}.talexio.com/api/jobs", "json", r"/jobs/\d+"
    ),
    SourceType.JIBE: ExtendedProviderSpec(
        SourceType.JIBE, "Jibe", "https://{board}.jibeapply.com/api/jobs?page=1&limit=50", "json", r"/jobs/"
    ),
    SourceType.EIGHTFOLD: ExtendedProviderSpec(
        SourceType.EIGHTFOLD, "Eightfold AI", "https://{board}.eightfold.ai/api/pcsx/search?domain={board}.com&query=&location=&start=0", "json", r"/careers/job/"
    ),
    SourceType.CAREERPLUG: ExtendedProviderSpec(
        SourceType.CAREERPLUG, "CareerPlug", "https://{board}.careerplug.com/jobs?locale=en-US", "text", r"/jobs/\d+"
    ),
    SourceType.LOXO: ExtendedProviderSpec(
        SourceType.LOXO, "Loxo", "https://app.loxo.co/{board}", "text", r"/job/[a-zA-Z0-9\-]+"
    ),
    SourceType.APPLICANTPRO: ExtendedProviderSpec(
        SourceType.APPLICANTPRO, "ApplicantPro", "https://{board}.applicantpro.com/jobs/", "text", r"/jobs/\d+"
    ),
    SourceType.CLEARCOMPANY: ExtendedProviderSpec(
        SourceType.CLEARCOMPANY, "ClearCompany", "https://apply.clearcompany.com/{board}", "text", r"/(job|jobs|job-openings)/"
    ),
    SourceType.FRESHTEAM: ExtendedProviderSpec(
        SourceType.FRESHTEAM, "Freshteam", "https://{board}.freshteam.com/jobs", "text", r"/jobs/[a-zA-Z0-9\-]+"
    ),
    SourceType.AVATURE: ExtendedProviderSpec(
        SourceType.AVATURE, "Avature", "https://{board}.avature.net/careers", "text", r"/(JobDetail|jobdetail|careers/JobDetail)/"
    ),
    SourceType.CAREERSPAGE: ExtendedProviderSpec(
        SourceType.CAREERSPAGE, "CareersPage.io", "https://careerspage.io/{board}", "text", r"/job/"
    ),
    SourceType.APPLICANTAI: ExtendedProviderSpec(
        SourceType.APPLICANTAI, "ApplicantAI", "https://applicantai.com/{board}", "text", r"/[a-zA-Z0-9_\-]+/[a-zA-Z0-9_\-]+"
    ),
    SourceType.GEM: ExtendedProviderSpec(
        SourceType.GEM, "Gem", "https://api.gem.com/job_board/v0/{board}/job_posts/", "json", r"jobs\.gem\.com/|/[a-zA-Z0-9\-]{8,}"
    ),
    SourceType.JOIN: ExtendedProviderSpec(
        SourceType.JOIN, "JOIN", "https://join.com/companies/{board}", "text", r"/companies/[^/]+/\d+"
    ),
    SourceType.JOBAPS: ExtendedProviderSpec(
        SourceType.JOBAPS, "JobAps", "https://www.jobapscloud.com/{board}/", "text", r"(bulpreview\.asp|JobDetail)"
    ),
    SourceType.PAYLOCITY: ExtendedProviderSpec(
        SourceType.PAYLOCITY, "Paylocity", "https://recruiting.paylocity.com/recruiting/jobs/All/{board}", "text", r"/recruiting/jobs/Details/"
    ),
    SourceType.PAYCOM: ExtendedProviderSpec(
        SourceType.PAYCOM, "Paycom", "https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey={board}", "text", r"(jobdetail|ViewJob|clientkey=)"
    ),
    SourceType.BRASSRING: ExtendedProviderSpec(
        SourceType.BRASSRING, "BrassRing", "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid={board}", "text", r"(jobdetail|JobDetails|requisition)"
    ),
    SourceType.TALENTLYFT: ExtendedProviderSpec(
        SourceType.TALENTLYFT, "TalentLyft", "https://{board}.talentlyft.com/", "text", r"/Jobs/|/o/"
    ),
    SourceType.GETRO: ExtendedProviderSpec(
        SourceType.GETRO, "Getro", "https://{board}.getro.com/jobs", "text", r"/(companies/[^/]+/jobs|jobs/\d+|jobs/[a-z0-9\-]+)"
    ),
    SourceType.SOFTGARDEN: ExtendedProviderSpec(
        SourceType.SOFTGARDEN, "Softgarden", "https://{board}.softgarden.io/en/vacancies", "text", r"/job/\d+"
    ),
    SourceType.DVINCI: ExtendedProviderSpec(
        SourceType.DVINCI, "d.vinci", "https://{board}.dvinci-hr.com/p/job_portals", "text", r"/jobs/\d+"
    ),
    SourceType.TRAKSTAR: ExtendedProviderSpec(
        SourceType.TRAKSTAR, "Trakstar Hire", "https://jsapi.recruiterbox.com/v1/openings?client_name={board}&limit=50", "json", r"/jobs/fk[a-zA-Z0-9]+"
    ),
    SourceType.HOMERUN: ExtendedProviderSpec(
        SourceType.HOMERUN, "Homerun", "https://feed.homerun.co/{board}", "text", r"/en/|/[a-z0-9\-]+/en"
    ),
    SourceType.DOVER: ExtendedProviderSpec(
        SourceType.DOVER, "Dover", "https://jobs.dover.com/{board}", "text", r"/apply/|jobs\.dover\.com/"
    ),
    SourceType.COMEET: ExtendedProviderSpec(
        SourceType.COMEET, "Comeet", "https://www.comeet.com/jobs/{board}", "text", r"/jobs/[^/]+/[^/]+/[^/]+"
    ),
    SourceType.TALENTREEF: ExtendedProviderSpec(
        SourceType.TALENTREEF, "TalentReef", "https://apply.jobappnetwork.com/{board}/en", "text", r"/clients/\d+|/jobs/"
    ),
    SourceType.PAYCOR: ExtendedProviderSpec(
        SourceType.PAYCOR, "Paycor Recruiting", "https://recruitingbypaycor.com/career/CareerHome.action?clientId={board}", "text", r"JobIntroduction\.action|requisitionId="
    ),
    SourceType.HIREHIVE: ExtendedProviderSpec(
        SourceType.HIREHIVE, "HireHive", "https://my.hirehive.io/{board}", "text", r"/job/\d+"
    ),
    SourceType.PARADOX: ExtendedProviderSpec(
        SourceType.PARADOX, "Paradox", "https://{board}.paradox.ai/", "text", r"/Job\?job_id="
    ),
    SourceType.SAGEHR: ExtendedProviderSpec(
        SourceType.SAGEHR, "SageHR", "https://{board}.sage.hr/jobs", "text", r"/jobs/[a-zA-Z0-9\-]+"
    ),
    SourceType.PYJAMAHR: ExtendedProviderSpec(
        SourceType.PYJAMAHR, "PyjamaHR", "https://api.pyjamahr.com/api/career/jobs/?company_slug={board}", "json", r"/[a-z0-9\-]+/[a-z0-9\-]+"
    ),
    SourceType.GOHIRE: ExtendedProviderSpec(
        SourceType.GOHIRE, "GoHire", "https://jobs.gohire.io/{board}/", "text", r"jobs\.gohire\.io/.+/.+-\d+"
    ),
    SourceType.ACQUIRETM: ExtendedProviderSpec(
        SourceType.ACQUIRETM, "AcquireTM", "https://{board}.acquiretm.com/", "text", r"job_details(?:_clean)?\.aspx\?ID=\d+"
    ),
}


def _safe_host_or_slug(raw_slug: str, base_url: Optional[str]) -> str:
    """Resolve clean subdomain/slug from config even when base_url holds full URL."""
    clean = (raw_slug or "").strip()
    if "." in clean and not clean.startswith("http") and base_url:
        host = (urlparse(base_url).hostname or "").lower()
        return host.split(".")[0] if host else clean
    return re.sub(r"[^a-zA-Z0-9_\-./=]", "", clean)


def _norm_job(
    *,
    source_type: SourceType,
    company: str,
    title: str,
    url: str,
    location: str = "",
    description: str = "",
    emp_raw: str = "",
    posted_at: str = "",
    raw_id: str = "",
    raw_data: Optional[Dict[str, Any]] = None,
) -> NormalizedJob:
    now_iso = utc_now_iso()
    jid = str(raw_id or hashlib.sha1(url.encode("utf-8")).hexdigest()[:12])
    clean_desc = strip_html(description) if description else f"Official posting via {source_type.value}: {url}"
    return NormalizedJob(
        stable_id=f"{source_type.value}_{jid}",
        source_name=company or source_type.value.title(),
        source_type=source_type,
        title=title.strip()[:240],
        company=(company or source_type.value.title())[:160],
        description=clean_desc[:4000],
        employment_type=classify_employment_type(f"{title} {emp_raw}"),
        location=location.strip()[:200],
        country=resolve_job_country(location or "", clean_desc) or "",
        is_remote=detect_remote(location, clean_desc),
        workplace_type=detect_workplace_type(location, clean_desc),
        publication_date=parse_iso_timestamp(posted_at),
        discovered_at=now_iso,
        source_updated_at="",
        application_url=url,
        raw_data=raw_data or {"url": url},
    )


class ExtendedPublicATSAdapter(BaseJobSourceAdapter):
    """Unified provider-specific adapter for all 32 extended permanently free public ATS platforms."""

    SOURCE_TYPE: SourceType = SourceType.PEOPLEFORCE

    def _resolve_target_url(self, spec: ExtendedProviderSpec) -> str:
        raw_slug = (self.config.board_token_or_slug or "").strip()
        if self.config.base_url and self.config.base_url.startswith("https://"):
            bu = self.config.base_url.strip()
            parsed = urlparse(bu)
            host = (parsed.hostname or "").lower()
            # Upgrade HTML board URLs to direct public JSON endpoints where verified
            if self.SOURCE_TYPE == SourceType.MANATAL and "careers-page.com" in host:
                parts = [p for p in parsed.path.split("/") if p]
                if parts:
                    return f"https://api.manatal.com/open/v3/career-page/{parts[0]}/jobs/"
            if self.SOURCE_TYPE == SourceType.TALEXIO and not parsed.path.endswith("/api/jobs"):
                return f"https://{host}/api/jobs"
            if self.SOURCE_TYPE == SourceType.JIBE and "/api/jobs" not in parsed.path:
                return f"https://{host}/api/jobs?page=1&limit=50"
            if self.SOURCE_TYPE == SourceType.EIGHTFOLD and "/api/pcsx/" not in parsed.path:
                sub = host.split(".")[0]
                return f"https://{host}/api/pcsx/search?domain={sub}.com&query=&location=&start=0"
            if self.SOURCE_TYPE == SourceType.GEM and "jobs.gem.com" in host:
                parts = [p for p in parsed.path.split("/") if p]
                if parts:
                    return f"https://api.gem.com/job_board/v0/{parts[0]}/job_posts/"
            if self.SOURCE_TYPE == SourceType.HOMERUN and host.endswith(".homerun.co"):
                sub = host.split(".")[0]
                return f"https://feed.homerun.co/{sub}"
            if self.SOURCE_TYPE == SourceType.TRAKSTAR and host.endswith(".hire.trakstar.com"):
                sub = host.split(".")[0]
                return f"https://jsapi.recruiterbox.com/v1/openings?client_name={sub}&limit=50"
            if self.SOURCE_TYPE == SourceType.PYJAMAHR and "jobs.pyjamahr.com" in host:
                parts = [p for p in parsed.path.split("/") if p]
                if parts:
                    return f"https://api.pyjamahr.com/api/career/jobs/?company_slug={parts[0]}"
            return bu
        clean = _safe_host_or_slug(raw_slug, self.config.base_url)
        return spec.url_template.format(board=clean)

    async def fetch_jobs(self, session: Optional[aiohttp.ClientSession] = None) -> List[NormalizedJob]:
        self.is_last_sync_complete = False
        spec = EXTENDED_SPECS[self.SOURCE_TYPE]
        target_url = self._resolve_target_url(spec)
        try:
            validate_ats_url(target_url, expected_source_type=self.SOURCE_TYPE)
        except SSRFValidationError as e:
            logger.error(f"[discovery]SSRF Blocked ({spec.label}): {e}")
            return []

        allow_redir = self.SOURCE_TYPE in (
            SourceType.CLEARCOMPANY,
            SourceType.AVATURE,
            SourceType.CAREERPLUG,
            SourceType.APPLICANTPRO,
            SourceType.PAYCOM,
            SourceType.JOBAPS,
            SourceType.GETRO,
            SourceType.TALENTLYFT,
            SourceType.SOFTGARDEN,
            SourceType.DVINCI,
            SourceType.JOIN,
            SourceType.FRESHTEAM,
            SourceType.ACQUIRETM,
            SourceType.GOHIRE,
            SourceType.HOMERUN,
        )
        extra_hdr = {"Accept": "application/json"} if self.SOURCE_TYPE == SourceType.PEOPLEFORCE else None
        payload = await fetch_ats_payload(
            target_url,
            source_type=self.SOURCE_TYPE,
            label=spec.label,
            board=self.config.board_token_or_slug or target_url,
            session=session,
            expect=spec.expect,
            extra_headers=extra_hdr,
            allow_redirects=allow_redir,
            adapter=self,
        )
        if self.last_not_modified:
            return []
        # HTML fallbacks when primary JSON/Atom endpoint is unavailable
        if payload is None and self.SOURCE_TYPE in (SourceType.EIGHTFOLD, SourceType.GEM, SourceType.TRAKSTAR, SourceType.HOMERUN):
            slug = _safe_host_or_slug(self.config.board_token_or_slug, self.config.base_url)
            host = (urlparse(target_url).hostname or "").lower()
            fallback_url = ""
            if self.SOURCE_TYPE == SourceType.EIGHTFOLD and host:
                fallback_url = f"https://{host}/careers"
            elif self.SOURCE_TYPE == SourceType.GEM and slug:
                fallback_url = f"https://jobs.gem.com/{slug}"
            elif self.SOURCE_TYPE == SourceType.TRAKSTAR and slug:
                fallback_url = f"https://{slug}.hire.trakstar.com/"
            elif self.SOURCE_TYPE == SourceType.HOMERUN and slug:
                fallback_url = f"https://{slug}.homerun.co/"
            if fallback_url:
                payload = await fetch_ats_payload(
                    fallback_url,
                    source_type=self.SOURCE_TYPE,
                    label=spec.label,
                    board=self.config.board_token_or_slug or fallback_url,
                    session=session,
                    expect="text",
                    allow_redirects=True,
                )
                if payload is not None:
                    target_url = fallback_url
        if payload is None:
            return []

        jobs = self._parse_payload(payload, target_url, spec)
        self.is_last_sync_complete = True
        return jobs

    def _parse_payload(self, payload: Any, base_url: str, spec: ExtendedProviderSpec) -> List[NormalizedJob]:
        st = self.SOURCE_TYPE
        comp = self.config.name or self.config.board_token_or_slug or spec.label
        out: List[NormalizedJob] = []
        seen_urls: set[str] = set()

        # ── 1. Direct JSON API Providers ───────────────────────────────────
        if isinstance(payload, list) and st == SourceType.GEM:
            for item in payload:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                j_url = str(item.get("absolute_url") or "").strip()
                if not title or not j_url:
                    continue
                loc_obj = item.get("location") or {}
                loc = str(loc_obj.get("name") if isinstance(loc_obj, dict) else loc_obj or "")
                out.append(_norm_job(
                    source_type=st,
                    company=comp,
                    title=title,
                    url=j_url,
                    location=loc,
                    description=str(item.get("content_plain") or item.get("content") or ""),
                    emp_raw=f"{item.get('employment_type') or ''} {item.get('location_type') or ''}",
                    posted_at=str(item.get("first_published_at") or item.get("created_at") or item.get("updated_at") or ""),
                    raw_id=str(item.get("id") or ""),
                    raw_data=item,
                ))
            return out

        if isinstance(payload, list) and st == SourceType.PEOPLEFORCE:
            for item in payload:
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                v_url = str(item.get("apply_url") or item.get("vacancy_url") or "").strip()
                if not title or not v_url:
                    continue
                loc = str(((item.get("location") or {}).get("name") if isinstance(item.get("location"), dict) else item.get("location")) or "")
                wtype = str(((item.get("work_type") or {}).get("name") if isinstance(item.get("work_type"), dict) else item.get("work_type")) or "")
                out.append(_norm_job(
                    source_type=st,
                    company=comp,
                    title=title,
                    url=v_url,
                    location=loc,
                    description=str(item.get("description") or ""),
                    emp_raw=wtype,
                    posted_at=str(item.get("created_at") or item.get("published_at") or ""),
                    raw_id=str(item.get("id") or ""),
                    raw_data=item,
                ))
            return out

        if isinstance(payload, dict):
            if st == SourceType.MANATAL:
                slug = (self.config.board_token_or_slug or "").split("/")[-1]
                for item in payload.get("results") or []:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("position_name") or item.get("title") or "").strip()
                    jhash = str(item.get("hash") or item.get("id") or "")
                    j_url = str(item.get("apply_url") or item.get("career_page_url") or (f"https://www.careers-page.com/{slug}/job/{jhash}" if slug and jhash else base_url))
                    if not title:
                        continue
                    loc = ", ".join(x for x in [str(item.get("city") or ""), str(item.get("state") or ""), str(item.get("country") or "")] if x)
                    out.append(_norm_job(
                        source_type=st,
                        company=str(item.get("organization_name") or comp),
                        title=title,
                        url=j_url,
                        location=loc,
                        description=str(item.get("description") or ""),
                        emp_raw="remote" if item.get("is_remote") else str(item.get("contract_details") or ""),
                        posted_at=str(item.get("created_at") or item.get("updated_at") or ""),
                        raw_id=jhash,
                        raw_data=item,
                    ))
                return out

            if st == SourceType.TALEXIO:
                origin = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
                for item in payload.get("vacancies") or []:
                    if not isinstance(item, dict):
                        continue
                    jid = str(item.get("id") or "")
                    title = str(item.get("title") or "").strip()
                    if not title or not jid:
                        continue
                    j_url = str(item.get("url") or f"{origin}/jobs/{jid}")
                    out.append(_norm_job(
                        source_type=st,
                        company=comp,
                        title=title,
                        url=j_url,
                        location=str(item.get("location") or ""),
                        description=str(item.get("description") or ""),
                        posted_at=str(item.get("publishDate") or ""),
                        raw_id=jid,
                        raw_data=item,
                    ))
                return out

            if st == SourceType.JIBE:
                origin = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
                for wrap in payload.get("jobs") or []:
                    item = wrap.get("data") if isinstance(wrap, dict) and isinstance(wrap.get("data"), dict) else wrap
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or "").strip()
                    slug = str(item.get("slug") or item.get("req_id") or "")
                    if not title or not slug:
                        continue
                    meta = item.get("meta_data") or {}
                    j_url = str(item.get("apply_url") or meta.get("canonical_url") or f"{origin}/jobs/{slug}")
                    loc = str(item.get("full_location") or item.get("location_name") or item.get("city") or "")
                    out.append(_norm_job(
                        source_type=st,
                        company=str(item.get("brand") or comp),
                        title=title,
                        url=j_url,
                        location=loc,
                        description=str(item.get("description") or ""),
                        emp_raw=str(item.get("employment_type") or ""),
                        posted_at=str(item.get("posted_date") or item.get("create_date") or ""),
                        raw_id=str(item.get("req_id") or slug),
                        raw_data={"id": slug, "req_id": item.get("req_id"), "url": j_url},
                    ))
                return out

            if st == SourceType.EIGHTFOLD:
                origin = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
                positions = (payload.get("data") or {}).get("positions") or []
                for pos in positions:
                    if not isinstance(pos, dict):
                        continue
                    jid = str(pos.get("id") or pos.get("displayJobId") or "")
                    title = str(pos.get("name") or pos.get("title") or "").strip()
                    if not title or not jid:
                        continue
                    locs = pos.get("locations") or []
                    loc_str = ", ".join(str(x) for x in locs if x) if isinstance(locs, list) else str(locs or "")
                    pts = pos.get("postedTs")
                    posted = datetime.fromtimestamp(int(pts)).isoformat() if isinstance(pts, (int, float)) and pts > 1e8 else ""
                    j_url = str(pos.get("canonicalPositionUrl") or f"{origin}/careers/job/{jid}")
                    out.append(_norm_job(
                        source_type=st,
                        company=comp,
                        title=title,
                        url=j_url,
                        location=loc_str,
                        description=str(pos.get("jobDescription") or pos.get("department") or ""),
                        emp_raw=str(pos.get("work_location_option") or ""),
                        posted_at=posted,
                        raw_id=jid,
                        raw_data=pos,
                    ))
                return out

            if st == SourceType.TRAKSTAR:
                for item in payload.get("objects") or []:
                    if not isinstance(item, dict):
                        continue
                    jid = str(item.get("id") or "").strip()
                    title = str(item.get("title") or "").strip()
                    j_url = str(item.get("hosted_url") or "").strip()
                    if not title or not j_url:
                        continue
                    loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
                    loc = ", ".join(str(loc_obj.get(k) or "").strip() for k in ("city", "state", "country") if loc_obj.get(k))
                    out.append(_norm_job(
                        source_type=st,
                        company=str(item.get("client_name") or comp),
                        title=title,
                        url=j_url,
                        location=loc,
                        description=str(item.get("description") or ""),
                        emp_raw="remote" if item.get("allows_remote") else str(item.get("position_type") or ""),
                        raw_id=jid,
                        raw_data=item,
                    ))
                return out

            if st == SourceType.PYJAMAHR:
                slug = _safe_host_or_slug(self.config.board_token_or_slug, self.config.base_url)
                if "company_slug=" in base_url:
                    slug = parse_qs(urlparse(base_url).query).get("company_slug", [slug])[0]
                for item in payload.get("results") or []:
                    if not isinstance(item, dict):
                        continue
                    jid = str(item.get("id") or item.get("slug") or "").strip()
                    jslug = str(item.get("slug") or jid).strip()
                    title = str(item.get("title") or "").strip()
                    if not title or not jslug:
                        continue
                    j_url = f"https://jobs.pyjamahr.com/{slug}/{jslug}"
                    out.append(_norm_job(
                        source_type=st,
                        company=comp,
                        title=title,
                        url=j_url,
                        location=str(item.get("location") or item.get("country") or ""),
                        description=str(item.get("department_name") or ""),
                        emp_raw=str(item.get("workplace_type") or ""),
                        raw_id=jid,
                        raw_data=item,
                    ))
                return out

        # ── 2. Atom XML Feeds (Homerun) & HTML / Schema.org Extractors ──
        raw_html = str(payload)
        if st == SourceType.HOMERUN and "<entry" in raw_html:
            root = parse_safe_xml(raw_html)
            if root is not None:
                ns = {"a": "http://www.w3.org/2005/Atom"}
                def _atom_find(node: Any, *tags: str) -> Any:
                    for tag in tags:
                        el = node.find(tag, ns) if ":" in tag else node.find(tag)
                        if el is not None:
                            return el
                    return None
                entries = root.findall(".//a:entry", ns)
                if not entries:
                    entries = root.findall(".//entry")
                for entry in entries:
                    t_el = _atom_find(entry, "a:title", "title")
                    title = (t_el.text or "").strip() if t_el is not None else ""
                    l_el = _atom_find(entry, "a:link", "link")
                    j_url = str(l_el.get("href") or "").strip() if l_el is not None else ""
                    if not title or not j_url or j_url in seen_urls:
                        continue
                    seen_urls.add(j_url)
                    id_el = _atom_find(entry, "a:id", "id")
                    pub_el = _atom_find(entry, "a:published", "published", "a:updated", "updated")
                    c_el = _atom_find(entry, "a:content", "content", "a:summary", "summary")
                    out.append(_norm_job(
                        source_type=st,
                        company=comp,
                        title=title,
                        url=j_url,
                        description=(c_el.text or "") if c_el is not None else "",
                        posted_at=(pub_el.text or "") if pub_el is not None else "",
                        raw_id=(id_el.text or "") if id_el is not None else "",
                        raw_data={"url": j_url, "id": (id_el.text or "") if id_el is not None else ""},
                    ))
                if out:
                    return out

        # Schema.org JobPosting JSON-LD (works on BrassRing, Eightfold HTML, TalentLyft, Softgarden, etc.)
        for ld in extract_schema_org_job_postings(raw_html, base_url):
            title = str(ld.get("title") or ld.get("name") or "").strip()
            j_url = urljoin(base_url, str(ld.get("url") or base_url))
            if not title or j_url in seen_urls:
                continue
            seen_urls.add(j_url)
            loc_obj = ld.get("jobLocation")
            loc_str = ""
            if isinstance(loc_obj, dict):
                addr = loc_obj.get("address") if isinstance(loc_obj.get("address"), dict) else {}
                loc_str = ", ".join(str(addr.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry") if addr.get(k))
            org = ld.get("hiringOrganization")
            org_name = org.get("name") if isinstance(org, dict) and org.get("name") else comp
            out.append(_norm_job(
                source_type=st,
                company=str(org_name),
                title=title,
                url=j_url,
                location=loc_str,
                description=str(ld.get("description") or ""),
                emp_raw=str(ld.get("employmentType") or ld.get("jobLocationType") or ""),
                posted_at=str(ld.get("datePosted") or ""),
                raw_data=ld,
            ))
        if out:
            return out

        soup = BeautifulSoup(raw_html, "html.parser")

        # Embedded Next.js __NEXT_DATA__ or JOIN SSR JSON
        next_script = soup.find("script", {"id": "__NEXT_DATA__"})
        if next_script and (next_script.string or next_script.get_text()):
            try:
                ndata = json.loads(next_script.string or next_script.get_text())
                pp = (ndata.get("props") or {}).get("pageProps") or {}
                candidates = pp.get("jobs") or pp.get("vacancies") or (pp.get("pageData") or {}).get("jobs", {}).get("items", [])
                if isinstance(candidates, dict):
                    candidates = candidates.get("items") or candidates.get("results") or []
                for idx, item in enumerate(candidates or []):
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title") or item.get("name") or "").strip()
                    slug = str(item.get("slug") or item.get("id") or idx)
                    j_url = urljoin(base_url, str(item.get("url") or item.get("applyUrl") or f"{base_url.rstrip('/')}/{slug}"))
                    if title and j_url not in seen_urls:
                        seen_urls.add(j_url)
                        out.append(_norm_job(
                            source_type=st,
                            company=comp,
                            title=title,
                            url=j_url,
                            location=str(item.get("location") or item.get("city") or ""),
                            posted_at=str(item.get("publishedAt") or item.get("createdAt") or ""),
                            raw_id=str(item.get("id") or slug),
                            raw_data=item,
                        ))
                if out:
                    return out
            except Exception:
                pass

        # Comeet embedded COMPANY_POSITIONS_DATA JS array
        if st == SourceType.COMEET:
            m = re.search(r"COMPANY_POSITIONS_DATA\s*=\s*(\[.*?\]);", raw_html, re.S)
            if m:
                try:
                    for item in json.loads(m.group(1)):
                        title = str(item.get("name") or "").strip()
                        j_url = str(item.get("url_comeet_hosted_page") or item.get("url_active_page") or "").strip()
                        if title and j_url and j_url not in seen_urls:
                            seen_urls.add(j_url)
                            loc = (item.get("location") or {}).get("name", "") if isinstance(item.get("location"), dict) else ""
                            out.append(_norm_job(
                                source_type=st,
                                company=str(item.get("company_name") or comp),
                                title=title,
                                url=j_url,
                                location=loc,
                                raw_id=str(item.get("uid") or ""),
                                raw_data=item,
                            ))
                    if out:
                        return out
                except Exception:
                    pass

        # Paylocity embedded pageData JSON
        if st == SourceType.PAYLOCITY:
            m = re.search(r"window\.pageData\s*=\s*(\{.*?\});", raw_html, re.S)
            if m:
                try:
                    pd = json.loads(m.group(1))
                    for item in pd.get("Jobs") or []:
                        title = str(item.get("JobTitle") or "").strip()
                        jid = str(item.get("JobId") or "")
                        if title and jid:
                            j_url = f"https://recruiting.paylocity.com/recruiting/jobs/Details/{jid}"
                            out.append(_norm_job(
                                source_type=st,
                                company=str(pd.get("CompanyName") or comp),
                                title=title,
                                url=j_url,
                                location=str(item.get("LocationName") or ""),
                                posted_at=str(item.get("PublishedDate") or ""),
                                raw_id=jid,
                                raw_data=item,
                            ))
                    if out:
                        return out
                except Exception:
                    pass

        # Provider-specific anchor regex fallback (CareerPlug, Loxo, ApplicantPro, Freshteam, Paycor, HireHive, Softgarden, d.vinci, Trakstar, Avature, JobAps, CareersPage)
        pat = re.compile(spec.job_href_pattern, re.IGNORECASE)
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            full = urljoin(base_url, href)
            if full == base_url or not pat.search(full):
                continue
            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if len(title) < 4 or title.lower() in {"apply", "apply now", "view all", "read more", "learn more", "login", "sign in"}:
                continue
            if full in seen_urls:
                continue
            seen_urls.add(full)
            out.append(_norm_job(source_type=st, company=comp, title=title, url=full))

        return out


def _make_adapter(st: SourceType) -> type[ExtendedPublicATSAdapter]:
    return type(f"{st.name.title().replace('_', '')}Adapter", (ExtendedPublicATSAdapter,), {"SOURCE_TYPE": st})


PeopleForceAdapter = _make_adapter(SourceType.PEOPLEFORCE)
ManatalAdapter = _make_adapter(SourceType.MANATAL)
TalexioAdapter = _make_adapter(SourceType.TALEXIO)
JibeAdapter = _make_adapter(SourceType.JIBE)
EightfoldAdapter = _make_adapter(SourceType.EIGHTFOLD)
CareerPlugAdapter = _make_adapter(SourceType.CAREERPLUG)
LoxoAdapter = _make_adapter(SourceType.LOXO)
ApplicantProAdapter = _make_adapter(SourceType.APPLICANTPRO)
ClearCompanyAdapter = _make_adapter(SourceType.CLEARCOMPANY)
FreshteamAdapter = _make_adapter(SourceType.FRESHTEAM)
AvatureAdapter = _make_adapter(SourceType.AVATURE)
CareersPageAdapter = _make_adapter(SourceType.CAREERSPAGE)
ApplicantAIAdapter = _make_adapter(SourceType.APPLICANTAI)
GemAdapter = _make_adapter(SourceType.GEM)
JoinAdapter = _make_adapter(SourceType.JOIN)
JobApsAdapter = _make_adapter(SourceType.JOBAPS)
PaylocityAdapter = _make_adapter(SourceType.PAYLOCITY)
PaycomAdapter = _make_adapter(SourceType.PAYCOM)
BrassRingAdapter = _make_adapter(SourceType.BRASSRING)
TalentLyftAdapter = _make_adapter(SourceType.TALENTLYFT)
GetroAdapter = _make_adapter(SourceType.GETRO)
SoftgardenAdapter = _make_adapter(SourceType.SOFTGARDEN)
DvinciAdapter = _make_adapter(SourceType.DVINCI)
TrakstarAdapter = _make_adapter(SourceType.TRAKSTAR)
HomerunAdapter = _make_adapter(SourceType.HOMERUN)
DoverAdapter = _make_adapter(SourceType.DOVER)
ComeetAdapter = _make_adapter(SourceType.COMEET)
TalentReefAdapter = _make_adapter(SourceType.TALENTREEF)
PaycorAdapter = _make_adapter(SourceType.PAYCOR)
HireHiveAdapter = _make_adapter(SourceType.HIREHIVE)
ParadoxAdapter = _make_adapter(SourceType.PARADOX)
SageHRAdapter = _make_adapter(SourceType.SAGEHR)
PyjamaHRAdapter = _make_adapter(SourceType.PYJAMAHR)
GoHireAdapter = _make_adapter(SourceType.GOHIRE)
AcquireTMAdapter = _make_adapter(SourceType.ACQUIRETM)

EXTENDED_ADAPTER_MAP = {st: _make_adapter(st) for st in EXTENDED_SPECS}
