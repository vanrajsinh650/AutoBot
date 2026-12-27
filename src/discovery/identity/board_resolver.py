"""
ATS Board Identity Resolution across 24+ ATS providers and custom career domains.
Ensures one unique verified board per (provider, tenant_key, career_site_key).
"""

from dataclasses import dataclass
from datetime import datetime
import sqlite3
from urllib.parse import urlparse
import uuid

from src.discovery.identity.url_normalizer import normalize_job_url


@dataclass(frozen=True)
class BoardIdentity:
    provider: str
    tenant_key: str
    career_site_key: str
    board_url: str
    api_url: str


def detect_board_from_url(raw_url: str) -> BoardIdentity:
    """Identify ATS provider, tenant slug, and career site key from a URL."""
    norm = normalize_job_url(raw_url)
    parsed = urlparse(norm.canonical_url or raw_url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in (parsed.path or "").split("/") if p]

    # Greenhouse
    if host in ("boards-api.greenhouse.io", "boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"):
        if "boards" in parts:
            idx = parts.index("boards")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else "default"
        else:
            tenant = parts[0] if parts else "default"
        return BoardIdentity("greenhouse", tenant.lower(), "default", f"https://boards.greenhouse.io/{tenant}", f"https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs?content=true&pay_transparency=true")

    # Lever
    if host in ("api.lever.co", "jobs.lever.co", "jobs.eu.lever.co", "api.eu.lever.co"):
        if "postings" in parts:
            idx = parts.index("postings")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else "default"
        else:
            tenant = parts[0] if parts else "default"
        return BoardIdentity("lever", tenant.lower(), "default", f"https://jobs.lever.co/{tenant}", f"https://api.lever.co/v0/postings/{tenant}?mode=json")

    # Ashby
    if host in ("api.ashbyhq.com", "jobs.ashbyhq.com"):
        if "job-board" in parts:
            idx = parts.index("job-board")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else "default"
        else:
            tenant = parts[0] if parts else "default"
        return BoardIdentity("ashby", tenant.lower(), "default", f"https://jobs.ashbyhq.com/{tenant}", f"https://api.ashbyhq.com/posting-api/job-board/{tenant}?includeCompensation=true")

    # SmartRecruiters
    if host in ("api.smartrecruiters.com", "jobs.smartrecruiters.com", "careers.smartrecruiters.com"):
        if "companies" in parts:
            idx = parts.index("companies")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else "default"
        else:
            tenant = parts[0] if parts else "default"
        return BoardIdentity("smartrecruiters", tenant.lower(), "default", f"https://jobs.smartrecruiters.com/{tenant}", f"https://api.smartrecruiters.com/v1/companies/{tenant}/postings")

    # Tenant-subdomained ATS platforms
    sub = host.split(".")[0] if "." in host else host
    if host.endswith(".pinpointhq.com"):
        return BoardIdentity("pinpoint", sub, "default", f"https://{sub}.pinpointhq.com", f"https://{sub}.pinpointhq.com/postings.json")
    if host.endswith(".jobs.personio.de") or host.endswith(".jobs.personio.com"):
        tld = "com" if host.endswith(".com") else "de"
        return BoardIdentity("personio", sub, tld, f"https://{sub}.jobs.personio.{tld}", f"https://{sub}.jobs.personio.{tld}/xml?language=en")
    if host.endswith(".teamtailor.com"):
        return BoardIdentity("teamtailor", sub, "default", f"https://{sub}.teamtailor.com", f"https://{sub}.teamtailor.com/jobs.rss")
    if host.endswith(".bamboohr.com"):
        return BoardIdentity("bamboohr", sub, "default", f"https://{sub}.bamboohr.com/careers", f"https://{sub}.bamboohr.com/careers/list")
    if host.endswith(".myworkdayjobs.com") or host.endswith(".myworkdaysite.com"):
        site_key = parts[0] if parts else "External"
        if "cxs" in parts:
            idx = parts.index("cxs")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else sub
            site_key = parts[idx + 2] if idx + 2 < len(parts) else "External"
        elif host.endswith(".myworkdaysite.com") and "recruiting" in parts:
            idx = parts.index("recruiting")
            tenant = parts[idx + 1] if idx + 1 < len(parts) else sub
            site_key = parts[idx + 2] if idx + 2 < len(parts) else "External"
        else:
            tenant = sub
        return BoardIdentity("workday", tenant.lower(), site_key, f"https://{host}/{site_key}", f"https://{host}/wday/cxs/{tenant}/{site_key}/jobs")
    if host == "apply.workable.com" or host.endswith(".workable.com"):
        tenant = parts[parts.index("accounts") + 1] if "accounts" in parts and parts.index("accounts") + 1 < len(parts) else (parts[0] if host == "apply.workable.com" and parts else sub)
        return BoardIdentity("workable", tenant.lower(), "default", f"https://apply.workable.com/{tenant}", f"https://apply.workable.com/api/v1/widget/accounts/{tenant}")
    if host.endswith(".recruitee.com"):
        return BoardIdentity("recruitee", sub, "default", f"https://{sub}.recruitee.com", f"https://{sub}.recruitee.com/api/offers/")
    if host == "ats.rippling.com":
        tenant = parts[0] if parts else "default"
        return BoardIdentity("rippling", tenant.lower(), "default", f"https://ats.rippling.com/{tenant}/jobs", f"https://ats.rippling.com/{tenant}/jobs")
    if host.endswith(".breezy.hr"):
        return BoardIdentity("breezy", sub, "default", f"https://{sub}.breezy.hr", f"https://{sub}.breezy.hr/json")
    if host.endswith(".icims.com"):
        tenant = sub.removeprefix("careers-")
        return BoardIdentity("icims", tenant, "default", f"https://{host}/jobs/search", f"https://{host}/jobs/search?ss=1")
    if host.endswith(".oraclecloud.com"):
        site_key = parts[parts.index("sites") + 1] if "sites" in parts and parts.index("sites") + 1 < len(parts) else "CX"
        return BoardIdentity("oracle_recruiting", sub, site_key, f"https://{host}", f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions")
    if host.endswith(".successfactors.com") or host.endswith(".successfactors.eu") or host.endswith(".jobs2web.com") or host == "jobs.sap.com":
        return BoardIdentity("sap_successfactors", sub, "default", f"https://{host}" if host.endswith(".jobs2web.com") else f"https://{host}/career", f"https://{host}/sitemap.xml" if host.endswith(".jobs2web.com") else f"https://{host}/career")
    if host.endswith(".taleo.net"):
        site_key = parts[parts.index("careersection") + 1] if "careersection" in parts and parts.index("careersection") + 1 < len(parts) else "ex"
        return BoardIdentity("taleo", sub, site_key, f"https://{host}/careersection/{site_key}/jobsearch.ftl", f"https://{host}/careersection/{site_key}/jobsearch.ftl")
    if host == "jobs.jobvite.com":
        tenant = parts[0] if parts else "default"
        return BoardIdentity("jobvite", tenant.lower(), "default", f"https://jobs.jobvite.com/{tenant}/jobs", f"https://jobs.jobvite.com/{tenant}/jobs")
    if host.endswith(".applytojob.com"):
        return BoardIdentity("jazzhr", sub, "default", f"https://{sub}.applytojob.com/apply", f"https://{sub}.applytojob.com/apply")
    if host.endswith(".ultipro.com") or host.endswith(".ultipro.ca") or host.endswith(".ukg.com"):
        tenant = parts[0] if parts else sub
        return BoardIdentity("ukg", tenant.lower(), "default", f"https://{host}/{tenant}", f"https://{host}/{tenant}")
    if host.endswith(".dayforcehcm.com"):
        tenant = parts[1] if len(parts) >= 2 else (parts[0] if parts else sub)
        return BoardIdentity("dayforce", tenant.lower(), "default", f"https://{host}", f"https://{host}")
    if host in ("workforcenow.adp.com", "recruiting.adp.com"):
        return BoardIdentity("adp_recruiting", sub, "default", f"https://{host}", f"https://{host}")
    if host.endswith(".zohorecruit.com") or host.endswith(".zohorecruit.in") or host.endswith(".zohorecruit.eu"):
        return BoardIdentity("zoho_recruit", sub, "default", f"https://{host}/jobs/Careers", f"https://{host}/jobs/Careers")
    if host.endswith(".recruitcrm.io"):
        tenant = parts[parts.index("jobs") + 1] if "jobs" in parts and parts.index("jobs") + 1 < len(parts) else sub
        return BoardIdentity("recruit_crm", tenant.lower(), "default", f"https://{host}", f"https://{host}")

    # Phase 11 permanently free public ATS platforms (50+ total ATS registry)
    if host.endswith(".peopleforce.io"):
        return BoardIdentity("peopleforce", sub, "default", f"https://{host}/careers", f"https://{host}/careers")
    if host in ("api.manatal.com", "core.api.manatal.com", "www.careers-page.com") or host.endswith(".careers-page.com"):
        tenant = parts[parts.index("career-page") + 1] if "career-page" in parts and parts.index("career-page") + 1 < len(parts) else (parts[0] if parts else sub)
        return BoardIdentity("manatal", tenant.lower(), "default", f"https://www.careers-page.com/{tenant}", f"https://api.manatal.com/open/v3/career-page/{tenant}/jobs/")
    if host.endswith(".talexio.com"):
        return BoardIdentity("talexio", sub, "default", f"https://{host}/jobs", f"https://{host}/api/jobs")
    if host.endswith(".jibeapply.com"):
        return BoardIdentity("jibe", sub, "default", f"https://{host}/jobs", f"https://{host}/api/jobs?page=1&limit=50")
    if host.endswith(".eightfold.ai"):
        return BoardIdentity("eightfold", sub, "default", f"https://{host}/careers", f"https://{host}/api/pcsx/search?domain={sub}.com&query=&location=&start=0")
    if host.endswith(".careerplug.com"):
        return BoardIdentity("careerplug", sub, "default", f"https://{host}/jobs", f"https://{host}/jobs")
    if host == "app.loxo.co":
        tenant = parts[0] if parts else "default"
        return BoardIdentity("loxo", tenant.lower(), "default", f"https://app.loxo.co/{tenant}", f"https://app.loxo.co/{tenant}")
    if host.endswith(".applicantpro.com"):
        return BoardIdentity("applicantpro", sub, "default", f"https://{host}/jobs/", f"https://{host}/jobs/")
    if host == "apply.clearcompany.com" or host.endswith(".hrmdirect.com"):
        tenant = parts[0].lower() if host == "apply.clearcompany.com" and parts else sub
        return BoardIdentity("clearcompany", tenant, "default", f"https://apply.clearcompany.com/{tenant}", f"https://apply.clearcompany.com/{tenant}")
    if host.endswith(".freshteam.com"):
        return BoardIdentity("freshteam", sub, "default", f"https://{host}/jobs", f"https://{host}/jobs")
    if host.endswith(".avature.net"):
        return BoardIdentity("avature", sub, "default", f"https://{host}/careers", f"https://{host}/careers")
    if host == "careerspage.io":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("careerspage", tenant, "default", f"https://careerspage.io/{tenant}", f"https://careerspage.io/{tenant}")
    if host == "applicantai.com":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("applicantai", tenant, "default", f"https://applicantai.com/{tenant}", f"https://applicantai.com/{tenant}")
    if host == "jobs.gem.com":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("gem", tenant, "default", f"https://jobs.gem.com/{tenant}", f"https://jobs.gem.com/{tenant}")
    if host == "join.com":
        tenant = parts[parts.index("companies") + 1].lower() if "companies" in parts and parts.index("companies") + 1 < len(parts) else (parts[0].lower() if parts else "default")
        return BoardIdentity("join", tenant, "default", f"https://join.com/companies/{tenant}", f"https://join.com/companies/{tenant}")
    if host.endswith(".jobapscloud.com") or host == "www.jobapscloud.com":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("jobaps", tenant, "default", f"https://{host}/{tenant}/", f"https://{host}/{tenant}/")
    if host == "recruiting.paylocity.com":
        tenant = parts[3] if len(parts) >= 4 else (parts[-1] if parts else "default")
        return BoardIdentity("paylocity", tenant, "default", norm.canonical_url, norm.canonical_url)
    if host == "www.paycomonline.net":
        return BoardIdentity("paycom", host, "default", norm.canonical_url, norm.canonical_url)
    if host.endswith(".brassring.com"):
        return BoardIdentity("brassring", sub, "default", norm.canonical_url, norm.canonical_url)
    if host.endswith(".talentlyft.com"):
        return BoardIdentity("talentlyft", sub, "default", f"https://{host}/", f"https://{host}/")
    if host.endswith(".getro.com") or host == "jobs.sequoiacap.com":
        return BoardIdentity("getro", host, "default", f"https://{host}/jobs", f"https://{host}/jobs")
    if host.endswith(".softgarden.io"):
        return BoardIdentity("softgarden", sub, "default", f"https://{host}/en/vacancies", f"https://{host}/en/vacancies")
    if host.endswith(".dvinci-hr.com") or host == "karriere.dvinci.de":
        return BoardIdentity("dvinci", sub, "default", f"https://{host}/p/job_portals", f"https://{host}/p/job_portals")
    if host.endswith(".hire.trakstar.com"):
        return BoardIdentity("trakstar", host.split(".")[0], "default", f"https://{host}/", f"https://{host}/")
    if host.endswith(".homerun.co"):
        return BoardIdentity("homerun", sub, "default", f"https://{host}/", f"https://{host}/")
    if host in ("jobs.dover.com", "app.dover.com"):
        tenant = parts[1].lower() if "jobs" in parts and parts.index("jobs") + 1 < len(parts) else (parts[0].lower() if parts else "default")
        return BoardIdentity("dover", tenant, "default", f"https://jobs.dover.com/{tenant}", f"https://jobs.dover.com/{tenant}")
    if host == "www.comeet.com":
        tenant = parts[2].lower() if len(parts) >= 3 else "default"
        return BoardIdentity("comeet", tenant, "default", norm.canonical_url, norm.canonical_url)
    if host == "apply.jobappnetwork.com":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("talentreef", tenant, "default", f"https://apply.jobappnetwork.com/{tenant}/en", f"https://apply.jobappnetwork.com/{tenant}/en")
    if host in ("recruitingbypaycor.com", "newton.newtonsoftware.com"):
        return BoardIdentity("paycor", sub, "default", norm.canonical_url, norm.canonical_url)
    if host == "my.hirehive.io" or host.endswith(".hirehive.com"):
        tenant = parts[0].lower() if host == "my.hirehive.io" and parts else sub
        return BoardIdentity("hirehive", tenant, "default", f"https://{host}/", f"https://{host}/")
    if host in ("jobs.gem.com", "api.gem.com"):
        tenant = parts[2].lower() if (host == "api.gem.com" and len(parts) >= 3) else (parts[0].lower() if parts else "default")
        return BoardIdentity("gem", tenant, "default", f"https://jobs.gem.com/{tenant}", f"https://api.gem.com/job_board/v0/{tenant}/job_posts/")
    if host == "feed.homerun.co" and parts:
        tenant = parts[0].lower()
        return BoardIdentity("homerun", tenant, "default", f"https://{tenant}.homerun.co/", f"https://feed.homerun.co/{tenant}")
    if host == "jsapi.recruiterbox.com":
        from urllib.parse import parse_qs
        qs = parse_qs(parsed.query)
        tenant = (qs.get("client_name") or [sub or "default"])[0].lower()
        return BoardIdentity("trakstar", tenant, "default", f"https://{tenant}.hire.trakstar.com/", norm.canonical_url)
    if host in ("api.pyjamahr.com", "jobs.pyjamahr.com"):
        from urllib.parse import parse_qs
        qs = parse_qs(parsed.query)
        tenant = ((qs.get("company_slug") or [None])[0] or (parts[0] if host == "jobs.pyjamahr.com" and parts else "") or "default").lower()
        return BoardIdentity("pyjamahr", tenant, "default", f"https://jobs.pyjamahr.com/{tenant}", f"https://api.pyjamahr.com/api/career/jobs/?company_slug={tenant}")
    if host == "jobs.gohire.io":
        tenant = parts[0].lower() if parts else "default"
        return BoardIdentity("gohire", tenant, "default", f"https://jobs.gohire.io/{tenant}/", f"https://jobs.gohire.io/{tenant}/")
    if host.endswith(".acquiretm.com") and sub:
        return BoardIdentity("acquiretm", sub, "default", f"https://{host}/", f"https://{host}/")

    # Custom employer website fallback
    site_key = parts[0] if parts else "careers"
    return BoardIdentity("custom_website", host or "unknown", site_key, norm.canonical_url, norm.canonical_url)


class BoardResolver:
    """Resolves and upserts unique ATS boards with database-enforced uniqueness."""

    def resolve_or_create(
        self,
        conn: sqlite3.Connection,
        company_id: str,
        provider: str,
        tenant_key: str,
        career_site_key: str = "default",
        board_url: str = "",
        api_url: str = "",
    ) -> str:
        prov = str(provider or "custom_website").strip().lower()
        tenant = str(tenant_key or "default").strip().lower()
        site = str(career_site_key or "default").strip() or "default"
        now = datetime.now().isoformat()

        row = conn.execute(
            "SELECT id FROM ats_boards WHERE provider = ? AND tenant_key = ? AND career_site_key = ? LIMIT 1",
            (prov, tenant, site),
        ).fetchone()
        if row:
            board_id = row[0]
            if board_url:
                conn.execute(
                    "INSERT OR IGNORE INTO board_aliases (board_id, alias_url, created_at) VALUES (?, ?, ?)",
                    (board_id, normalize_job_url(board_url).canonical_url or board_url, now),
                )
            return board_id

        board_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT OR IGNORE INTO ats_boards
                (id, company_id, provider, tenant_key, career_site_key, board_url, api_url, status, last_verified_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (board_id, company_id, prov, tenant, site, board_url, api_url, now, now),
        )
        row = conn.execute(
            "SELECT id FROM ats_boards WHERE provider = ? AND tenant_key = ? AND career_site_key = ? LIMIT 1",
            (prov, tenant, site),
        ).fetchone()
        resolved_id = row[0] if row else board_id
        if board_url:
            conn.execute(
                "INSERT OR IGNORE INTO board_aliases (board_id, alias_url, created_at) VALUES (?, ?, ?)",
                (resolved_id, normalize_job_url(board_url).canonical_url or board_url, now),
            )
        return resolved_id
