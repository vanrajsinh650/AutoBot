"""
Secure API Credential Store & Provider Metadata Manager.

Security invariants:
- NEVER returns raw API keys in API responses, logs, or browser storage.
- Stores user-provided credentials in a local `0600` `.env.secrets` file and loads them into `os.environ`.
- Paid API spending remains disabled ($0.00 default limit) unless explicitly configured.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional

import aiohttp

from src.discovery.sources.manifest import load_source_manifest
from src.storage.db import get_db_connection, get_db_path, init_db
from src.utils.logger import logger

PROJECT_ROOT = Path(__file__).resolve().parents[4]
SECRETS_FILE = PROJECT_ROOT / ".env.secrets"

PROVIDER_CATALOG: List[Dict[str, str]] = [
    {
        "provider_id": "headcount_labs",
        "name": "Headcount Labs",
        "env_var": "HEADCOUNT_LABS_API_KEY",
        "signup_url": "https://api.headcountlabs.com/data/signup",
        "docs_url": "https://headcountlabs.com/docs/",
        "free_tier_note": "100,000 free job records/month (no card required; commercial ODbL w/ attribution)",
        "test_url": "https://api.headcountlabs.com/v1/jobs?limit=1",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "theirstack",
        "name": "TheirStack",
        "env_var": "THEIRSTACK_API_KEY",
        "signup_url": "https://app.theirstack.com/signup",
        "docs_url": "https://theirstack.com/en/docs/api-reference",
        "free_tier_note": "350 free credits/month (1 job = 1 credit)",
        "test_url": "https://api.theirstack.com/v1/jobs/search",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "usajobs",
        "name": "USAJOBS",
        "env_var": "USAJOBS_API_KEY",
        "signup_url": "https://developer.usajobs.gov/apirequest/",
        "docs_url": "https://developer.usajobs.gov/",
        "free_tier_note": "Free US Federal government jobs API (also needs USAJOBS_USER_AGENT email)",
        "test_url": "https://data.usajobs.gov/api/search?ResultsPerPage=1",
        "auth_header": "Authorization-Key",
        "auth_prefix": "",
    },
    {
        "provider_id": "brave_search",
        "name": "Brave Search API",
        "env_var": "BRAVE_SEARCH_API_KEY",
        "signup_url": "https://brave.com/search/api/",
        "docs_url": "https://api.search.brave.com/app/documentation/web-search/get-started",
        "free_tier_note": "$5/month free credits for discovering unknown career pages",
        "test_url": "https://api.search.brave.com/res/v1/web/search?q=greenhouse+careers&count=1",
        "auth_header": "X-Subscription-Token",
        "auth_prefix": "",
    },
    {
        "provider_id": "tavily",
        "name": "Tavily",
        "env_var": "TAVILY_API_KEY",
        "signup_url": "https://app.tavily.com/",
        "docs_url": "https://docs.tavily.com/",
        "free_tier_note": "1,000 free credits/month for career page discovery",
        "test_url": "https://api.tavily.com/search",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "firecrawl",
        "name": "Firecrawl",
        "env_var": "FIRECRAWL_API_KEY",
        "signup_url": "https://www.firecrawl.dev/",
        "docs_url": "https://docs.firecrawl.dev/",
        "free_tier_note": "1,000 free credits for career site extraction",
        "test_url": "https://api.firecrawl.dev/v1/credit-usage",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "fantastic_jobs",
        "name": "Fantastic.jobs",
        "env_var": "FANTASTIC_JOBS_API_KEY",
        "signup_url": "https://fantastic.jobs/api",
        "docs_url": "https://developer.fantastic.jobs/",
        "free_tier_note": "Free trial available; paid plans ($45+/mo) remain disabled by default",
        "test_url": "",
        "auth_header": "X-RapidAPI-Key",
        "auth_prefix": "",
    },
    {
        "provider_id": "predictleads",
        "name": "PredictLeads",
        "env_var": "PREDICTLEADS_API_KEY",
        "signup_url": "https://predictleads.com/",
        "docs_url": "https://docs.predictleads.com/",
        "free_tier_note": "Trial/credit-based hiring signals; paid spend disabled by default",
        "test_url": "",
        "auth_header": "X-Api-Key",
        "auth_prefix": "",
    },
    {
        "provider_id": "coresignal",
        "name": "Coresignal",
        "env_var": "CORESIGNAL_API_KEY",
        "signup_url": "https://coresignal.com/",
        "docs_url": "https://coresignal.com/solutions/jobs-data-api/",
        "free_tier_note": "Free trial available; paid spend disabled by default",
        "test_url": "",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "apify",
        "name": "Apify",
        "env_var": "APIFY_API_TOKEN",
        "signup_url": "https://console.apify.com/sign-up",
        "docs_url": "https://docs.apify.com/api/v2",
        "free_tier_note": "Free monthly platform credits ($5) for ATS detection actors",
        "test_url": "https://api.apify.com/v2/users/me",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "hirebase",
        "name": "Hirebase",
        "env_var": "HIREBASE_API_KEY",
        "signup_url": "https://app.hirebase.org/signup",
        "docs_url": "https://docs.hirebase.org/",
        "free_tier_note": "Permanently Free: 1,000 jobs/month free, no card required",
        "test_url": "https://api.hirebase.org/v2/jobs/search",
        "auth_header": "x-api-key",
        "auth_prefix": "",
    },
    {
        "provider_id": "career_amplifier",
        "name": "Career Amplifier",
        "env_var": "CAREER_AMPLIFIER_API_KEY",
        "signup_url": "https://careeramplifier.com/pricing",
        "docs_url": "https://careeramplifier.com/api/docs",
        "free_tier_note": "Permanently Free ($0/mo): 5,000 credits = up to 100,000 jobs/mo (Personal Use Only; paid $5+/mo for public commercial product)",
        "test_url": "https://careeramplifier.com/api/v1/account/usage",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "serpapi",
        "name": "SerpAPI (Google Jobs & ATS Site Search)",
        "env_var": "SERPAPI_API_KEY",
        "signup_url": "https://serpapi.com/users/sign_up",
        "docs_url": "https://serpapi.com/google-jobs-api",
        "free_tier_note": "Permanently Free ($0/mo): 250 searches/month",
        "test_url": "https://serpapi.com/account.json",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "techmap",
        "name": "Techmap / JobDataFeeds (RapidAPI Free)",
        "env_var": "TECHMAP_RAPIDAPI_KEY",
        "signup_url": "https://jobdatafeeds.com/job-api",
        "docs_url": "https://jobdatafeeds.com/job-api",
        "free_tier_note": "WARNING — RapidAPI charges automatic overages past 100 req / 1,000 jobs/mo; AutoBot enforces a 900-job hard cap",
        "test_url": "",
        "auth_header": "X-RapidAPI-Key",
        "auth_prefix": "",
    },
    {
        "provider_id": "jobvetta",
        "name": "Jobvetta Free Jobs API",
        "env_var": "JOBVETTA_API_KEY",
        "signup_url": "https://www.jobvetta.com/api",
        "docs_url": "https://www.jobvetta.com/openapi.json",
        "free_tier_note": "Permanently Free ($0/mo): 25 requests/UTC day, direct employer apply_url",
        "test_url": "https://www.jobvetta.com/api/v1/jobs?limit=1",
        "auth_header": "X-API-Key",
        "auth_prefix": "",
    },
    {
        "provider_id": "active_vacancies",
        "name": "Active Vacancies Public API",
        "env_var": "ACTIVE_VACANCIES_API_KEY",
        "signup_url": "https://activevacancies.com/developers",
        "docs_url": "https://activevacancies.com/developers",
        "free_tier_note": "Permanently Free: 50 requests/day (up to 50 career-site jobs/request)",
        "test_url": "https://activevacancies.com/api/v1/jobs?limit=1",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "api_sh",
        "name": "API.SH Career Pages API",
        "env_var": "APISH_API_KEY",
        "signup_url": "https://api.sh/career-pages-api",
        "docs_url": "https://api.sh/career-pages-api",
        "free_tier_note": "Permanently Free: 1,000 free calls/month (company domain -> ATS detection & jobs)",
        "test_url": "",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
    {
        "provider_id": "nav_norway",
        "name": "NAV Arbeidsplassen Public Stilling Feed (Norway)",
        "env_var": "NAV_API_TOKEN",
        "signup_url": "https://navikt.github.io/pam-stilling-feed/",
        "docs_url": "https://navikt.github.io/pam-stilling-feed/",
        "free_tier_note": "Permanently Free ($0/mo): official Norwegian public job feed via free consumer Bearer token & ETag/If-Modified-Since",
        "test_url": "https://pam-stilling-feed.ekstern.dev.nav.no/api/v1/feed",
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
    },
]

_ALLOWED_ENV_VARS = {p["env_var"]: p for p in PROVIDER_CATALOG} | {
    "USAJOBS_USER_AGENT": {"provider_id": "usajobs", "env_var": "USAJOBS_USER_AGENT"}
}


def load_secure_env(secrets_path: Path = SECRETS_FILE) -> None:
    """Load credentials from `0600` `.env.secrets` into `os.environ` without logging values."""
    if not secrets_path.exists():
        return
    try:
        for line in secrets_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k in _ALLOWED_ENV_VARS and v and k not in os.environ:
                os.environ[k] = v
    except Exception as exc:
        logger.warning(f"[credentials] Note reading {secrets_path.name}: {exc}")


def mask_secret_hint(secret: str) -> str:
    """Return non-sensitive length/suffix hint only (never exposes the key)."""
    if not secret:
        return ""
    if len(secret) <= 4:
        return "••••"
    return f"••••{secret[-4:]}"


def save_api_credential(provider_id: str, api_key: str, *, secondary_value: str = "", db_path: Optional[str] = None, secrets_path: Path = SECRETS_FILE) -> Dict[str, Any]:
    """Persist an API key to `0600` `.env.secrets`, set `os.environ`, and update DB metadata cleanly."""
    spec = next((p for p in PROVIDER_CATALOG if p["provider_id"] == provider_id), None)
    if not spec:
        raise ValueError(f"Unknown provider_id: {provider_id}")
    env_var = spec["env_var"]
    clean_val = (api_key or "").strip()

    # Load existing .env.secrets entries
    entries: dict[str, str] = {}
    if secrets_path.exists():
        for line in secrets_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                entries[k.strip()] = v.strip()

    if clean_val:
        entries[env_var] = clean_val
        os.environ[env_var] = clean_val
    else:
        entries.pop(env_var, None)
        os.environ.pop(env_var, None)

    if provider_id == "usajobs" and secondary_value.strip():
        entries["USAJOBS_USER_AGENT"] = secondary_value.strip()
        os.environ["USAJOBS_USER_AGENT"] = secondary_value.strip()

    secrets_path.write_text("\n".join(f"{k}={v}" for k, v in sorted(entries.items())) + "\n", encoding="utf-8")
    os.chmod(secrets_path, 0o600)

    dbp = db_path or get_db_path()
    init_db(dbp)
    now = datetime.now().isoformat()
    hint = mask_secret_hint(clean_val)
    with get_db_connection(dbp) as conn:
        conn.execute(
            """
            INSERT INTO api_credentials_meta (
                provider_id, env_var, signup_url, docs_url, free_tier_note,
                configured, key_hint, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                configured = excluded.configured,
                key_hint = excluded.key_hint,
                updated_at = excluded.updated_at
            """,
            (provider_id, env_var, spec["signup_url"], spec["docs_url"], spec["free_tier_note"], 1 if clean_val else 0, hint, now),
        )
        conn.execute(
            "UPDATE source_registry SET availability = ?, updated_at = ? WHERE source_id = ?",
            ("available" if clean_val else "missing_credentials", now, provider_id),
        )
        conn.commit()
    return {"provider_id": provider_id, "configured": bool(clean_val), "key_hint": hint}


def list_api_credentials_status(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return safe status, signup links, free quota, usage & jobs contributed (NEVER exposes API keys)."""
    load_secure_env()
    dbp = db_path or get_db_path()
    init_db(dbp)
    manifest = load_source_manifest()
    period = datetime.now().strftime("%Y-%m")
    rows_out: List[Dict[str, Any]] = []

    with get_db_connection(dbp) as conn:
        meta_map = {
            r[0]: r
            for r in conn.execute(
                "SELECT provider_id, last_test_at, last_test_status, last_test_message, last_success_at FROM api_credentials_meta"
            ).fetchall()
        }
        usage_map = {
            r[0]: r
            for r in conn.execute(
                "SELECT source_id, records_retrieved, requests_made, estimated_cost_usd, quota_limit, updated_at FROM source_usage WHERE period_ym = ?",
                (period,),
            ).fetchall()
        }
        contrib_map = {
            r[0]: r[1]
            for r in conn.execute(
                """
                SELECT cjs.source_id, COUNT(DISTINCT cjs.job_id)
                FROM canonical_job_sources cjs
                JOIN canonical_jobs cj ON cj.job_id = cjs.job_id
                WHERE cj.job_status = 'OPEN' AND cj.application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                GROUP BY cjs.source_id
                """
            ).fetchall()
        }

    for spec in PROVIDER_CATALOG:
        pid = spec["provider_id"]
        env_var = spec["env_var"]
        raw_val = os.environ.get(env_var, "").strip()
        meta = meta_map.get(pid)
        usage = usage_map.get(pid)
        man = manifest.get(pid, {})
        quota = int(man.get("free_monthly_records") or (usage[4] if usage else 0) or 0)
        rows_out.append({
            "provider_id": pid,
            "name": spec["name"],
            "env_var": env_var,
            "signup_url": spec["signup_url"],
            "docs_url": spec["docs_url"],
            "free_tier_note": spec["free_tier_note"],
            "configured": bool(raw_val),
            "key_hint": mask_secret_hint(raw_val),
            "paid": bool(man.get("paid", False)),
            "quota_limit": quota,
            "records_used": int(usage[1]) if usage else 0,
            "requests_made": int(usage[2]) if usage else 0,
            "estimated_cost_usd": float(usage[3]) if usage else 0.0,
            "last_success_at": (meta[4] if meta and meta[4] else (usage[5] if usage else "")),
            "last_test_at": meta[1] if meta else "",
            "last_test_status": meta[2] if meta else "",
            "last_test_message": meta[3] if meta else "",
            "unique_verified_jobs": int(contrib_map.get(pid, 0)),
        })
    return rows_out


async def test_api_connection(provider_id: str, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Perform a read-only minimal API check for a configured credential (zero fabricated success)."""
    load_secure_env()
    spec = next((p for p in PROVIDER_CATALOG if p["provider_id"] == provider_id), None)
    if not spec:
        return {"provider_id": provider_id, "status": "error", "message": "Unknown provider"}
    key = os.environ.get(spec["env_var"], "").strip()
    if not key:
        return {"provider_id": provider_id, "status": "missing_credentials", "message": f"Set {spec['env_var']} first."}
    if not spec["test_url"]:
        return {"provider_id": provider_id, "status": "configured_untested", "message": "Key saved locally; paid/trial endpoint not auto-probed."}

    headers = {
        spec["auth_header"]: f"{spec['auth_prefix']}{key}",
        "Accept": "application/json",
        "User-Agent": os.environ.get("USAJOBS_USER_AGENT", "autobot-discovery@localhost"),
    }
    now = datetime.now().isoformat()
    status = "error"
    msg = ""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            if provider_id in ("theirstack", "tavily", "hirebase"):
                body = (
                    {"page": 0, "limit": 1}
                    if provider_id == "theirstack"
                    else ({"query": "jobs careers", "max_results": 1} if provider_id == "tavily" else {"size": 1})
                )
                async with s.post(spec["test_url"], headers=headers, json=body) as r:
                    status = "ok" if r.status == 200 else f"http_{r.status}"
                    msg = f"HTTP {r.status} from {spec['name']} endpoint."
            elif provider_id == "serpapi":
                async with s.get(f"{spec['test_url']}?api_key={key}") as r:
                    status = "ok" if r.status == 200 else f"http_{r.status}"
                    msg = f"HTTP {r.status} from {spec['name']} endpoint."
            else:
                async with s.get(spec["test_url"], headers=headers) as r:
                    status = "ok" if r.status == 200 else f"http_{r.status}"
                    msg = f"HTTP {r.status} from {spec['name']} endpoint."
    except Exception as exc:
        status = "network_error"
        msg = str(exc)[:160]

    dbp = db_path or get_db_path()
    init_db(dbp)
    with get_db_connection(dbp) as conn:
        conn.execute(
            """
            INSERT INTO api_credentials_meta (
                provider_id, env_var, signup_url, docs_url, free_tier_note,
                configured, key_hint, last_test_at, last_test_status, last_test_message,
                last_success_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider_id) DO UPDATE SET
                last_test_at = excluded.last_test_at,
                last_test_status = excluded.last_test_status,
                last_test_message = excluded.last_test_message,
                last_success_at = CASE WHEN excluded.last_test_status = 'ok' THEN excluded.last_success_at ELSE api_credentials_meta.last_success_at END,
                updated_at = excluded.updated_at
            """,
            (provider_id, spec["env_var"], spec["signup_url"], spec["docs_url"], spec["free_tier_note"], mask_secret_hint(key), now, status, msg, now if status == "ok" else "", now),
        )
        conn.commit()
    return {"provider_id": provider_id, "status": status, "message": msg, "tested_at": now}
