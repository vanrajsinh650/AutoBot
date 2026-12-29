"""
Job identity extraction and zero-AI fuzzy/shingle duplicate similarity helpers.
"""

from difflib import SequenceMatcher
import hashlib
from urllib.parse import urlsplit
import re

from src.discovery.identity.url_normalizer import normalize_job_url


def build_job_identities(
    *,
    company_id: str,
    ats_provider: str,
    ats_tenant: str,
    ats_job_id: str = "",
    requisition_id: str = "",
    job_url: str = "",
    apply_url: str = "",
) -> list[tuple[str, str]]:
    """
    Build deterministic (identity_namespace, identity_value) pairs for Levels 3-5 deduplication.
    Never creates an identity purely from job title.
    """
    identities: list[tuple[str, str]] = []
    prov = (ats_provider or "custom_website").strip().lower()
    tenant = (ats_tenant or "default").strip().lower()

    host = urlsplit(apply_url or job_url or "").hostname
    if host in {"jobs.eu.lever.co", "job-boards.eu.greenhouse.io", "boards.eu.greenhouse.io", "job-boards.anz.greenhouse.io"}:
        tenant = host.split(".")[1] + ":" + tenant

    if ats_job_id:
        identities.append((f"ats:{prov}:{tenant}", str(ats_job_id).strip()))

    if requisition_id and company_id:
        identities.append((f"req:{company_id}", str(requisition_id).strip()))

    for raw in (apply_url, job_url):
        norm = normalize_job_url(raw).canonical_url
        if norm:
            identities.append(("canonical_url", norm))

    # Deduplicate preserving order
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for pair in identities:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


def normalized_text_hash(company_id: str, title: str, location: str, description: str) -> str:
    """Normalized SHA-256 fingerprint for candidate similarity grouping (not auto-merge)."""
    norm_t = re.sub(r"[^a-z0-9\s]", "", title.lower()).strip()
    norm_l = re.sub(r"[^a-z0-9\s]", "", location.lower()).strip()
    norm_d = re.sub(r"\s+", " ", description[:400].lower()).strip()
    payload = f"{company_id}|{norm_t}|{norm_l}|{norm_d}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def text_shingle_similarity(text_a: str, text_b: str) -> float:
    """Fast deterministic similarity score combining token Jaccard and SequenceMatcher."""
    a = re.sub(r"\s+", " ", (text_a or "").lower()).strip()
    b = re.sub(r"\s+", " ", (text_b or "").lower()).strip()
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    tokens_a = set(re.findall(r"[a-z0-9]+", a))
    tokens_b = set(re.findall(r"[a-z0-9]+", b))
    jaccard = len(tokens_a & tokens_b) / max(1, len(tokens_a | tokens_b))
    seq = SequenceMatcher(None, a[:600], b[:600]).ratio()
    return round(0.5 * jaccard + 0.5 * seq, 4)
