"""
Provider-specific rules for extracting official application form destinations
without fabricating unverified URLs.
"""

from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class ProviderFormHint:
    form_url: str
    default_status: str
    form_kind: str


def resolve_provider_apply_hint(
    provider: str,
    *,
    job_url: str = "",
    apply_url_hint: str = "",
    raw_data: dict | None = None,
) -> ProviderFormHint:
    """
    Apply verified provider rules to locate the official application URL or auth state.
    Never invents /apply endpoints for enterprise portals like Workday or Taleo.
    """
    prov = (provider or "custom_website").strip().lower()
    raw = raw_data or {}

    if apply_url_hint:
        if prov in ("workday", "taleo", "icims", "sap_successfactors", "ukg", "dayforce", "adp_recruiting"):
            # Enterprise workflows may require candidate account / browser session
            return ProviderFormHint(apply_url_hint, "AUTH_REQUIRED", "enterprise_portal")
        return ProviderFormHint(apply_url_hint, "FORM_VERIFIED", f"{prov}_apply_url")

    if prov == "greenhouse":
        abs_url = str(raw.get("absolute_url") or job_url or "").strip()
        if abs_url:
            return ProviderFormHint(abs_url, "FORM_EMBEDDED", "greenhouse_embedded_form")

    if prov == "lever":
        lever_apply = str(raw.get("applyUrl") or "").strip()
        if lever_apply:
            return ProviderFormHint(lever_apply, "FORM_VERIFIED", "lever_apply_url")
        hosted = str(raw.get("hostedUrl") or job_url or "").strip()
        if hosted and "/apply" in hosted:
            return ProviderFormHint(hosted, "FORM_VERIFIED", "lever_apply_url")
        if hosted and len([p for p in urlparse(hosted).path.split("/") if p]) >= 2:
            return ProviderFormHint(hosted.rstrip("/") + "/apply", "FORM_VERIFIED", "lever_apply_url")

    if prov == "ashby":
        ashby_apply = str(raw.get("applyUrl") or raw.get("jobUrl") or job_url or "").strip()
        if ashby_apply:
            return ProviderFormHint(ashby_apply, "FORM_VERIFIED", "ashby_apply_url")

    if prov == "smartrecruiters":
        sr_apply = str(raw.get("applyUrl") or job_url or "").strip()
        if sr_apply:
            return ProviderFormHint(sr_apply, "FORM_VERIFIED", "smartrecruiters_apply_url")

    if prov == "workable":
        w_apply = str(raw.get("application_url") or raw.get("url") or job_url or "").strip()
        if w_apply:
            return ProviderFormHint(w_apply, "FORM_VERIFIED", "workable_application_url")

    if prov == "recruitee":
        r_apply = str(raw.get("careers_apply_url") or raw.get("careers_url") or job_url or "").strip()
        if r_apply:
            return ProviderFormHint(r_apply, "FORM_VERIFIED", "recruitee_careers_apply_url")

    if prov in ("pinpoint", "personio", "teamtailor", "bamboohr", "breezy", "rippling", "jobvite", "jazzhr", "zoho_recruit", "recruit_crm"):
        if job_url:
            return ProviderFormHint(job_url, "FORM_EMBEDDED", f"{prov}_posting_form")

    if prov in ("workday", "oracle_recruiting", "icims", "sap_successfactors", "taleo", "ukg", "dayforce", "adp_recruiting"):
        if job_url:
            return ProviderFormHint(job_url, "AUTH_REQUIRED", f"{prov}_enterprise_portal")

    return ProviderFormHint(job_url, "UNVERIFIED", "unknown")
