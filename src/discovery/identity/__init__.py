"""Canonical identity resolution and 5-level deduplication for AutoBot discovery."""

from src.discovery.identity.board_resolver import BoardIdentity, BoardResolver
from src.discovery.identity.company_resolver import CompanyResolver, normalize_company_name, normalize_domain
from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.discovery.identity.job_identity import build_job_identities, text_shingle_similarity
from src.discovery.identity.url_normalizer import NormalizedURL, normalize_job_url

__all__ = [
    "BoardIdentity",
    "BoardResolver",
    "CanonicalDeduplicator",
    "CompanyResolver",
    "NormalizedURL",
    "build_job_identities",
    "normalize_company_name",
    "normalize_domain",
    "normalize_job_url",
    "text_shingle_similarity",
]
