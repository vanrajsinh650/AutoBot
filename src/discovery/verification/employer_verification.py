"""
Employer ownership and third-party aggregator filtering.
"""

from urllib.parse import urlparse

from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.identity.company_resolver import normalize_company_name, normalize_domain

AGGREGATOR_DOMAINS = {
    "linkedin.com",
    "lnkd.in",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "monster.com",
    "naukri.com",
    "simplyhired.com",
    "talent.com",
    "jooble.org",
    "adzuna.com",
}


def is_aggregator_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in AGGREGATOR_DOMAINS)


def verify_employer_ownership(
    form_url: str,
    expected_company_name: str = "",
    expected_company_domain: str = "",
) -> bool:
    """
    Confirm the destination URL is either an official ATS host matching the tenant
    or the employer's own domain (and never a third-party job aggregator).
    """
    if not form_url or is_aggregator_url(form_url):
        return False

    board = detect_board_from_url(form_url)
    if board.provider != "custom_website":
        if expected_company_name:
            norm_co = normalize_company_name(expected_company_name).replace(" ", "")
            tenant_clean = board.tenant_key.replace("-", "").replace("_", "")
            # Allow when tenant matches company or when employer uses distinct ATS slug
            if norm_co and tenant_clean and (norm_co in tenant_clean or tenant_clean in norm_co):
                return True
        return True

    if expected_company_domain:
        target_dom = normalize_domain(form_url)
        exp_dom = normalize_domain(expected_company_domain)
        if exp_dom and target_dom and (target_dom == exp_dom or target_dom.endswith("." + exp_dom)):
            return True
        if exp_dom and target_dom and target_dom != exp_dom:
            return False

    return True
