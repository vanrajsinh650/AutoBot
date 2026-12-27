"""
Provider-aware URL normalization for job postings and application links.
Strips marketing/tracking parameters while preserving job-identifying query params.
"""

from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "fbclid",
    "gclid",
    "msclkid",
    "dclid",
    "mc_cid",
    "mc_eid",
    "gh_src",
    "lever-source",
    "lever-origin",
    "ref",
    "referrer",
    "source",
    "src",
    "trk",
    "trackingid",
    "icid",
    "s",
    "si",
    "v",
}

IDENTITY_QUERY_PARAMS = {
    "jobid",
    "job_id",
    "gh_jid",
    "ashby_jid",
    "requisitionid",
    "reqid",
    "rid",
    "postingid",
    "jk",
    "jid",
    "id",
    "oid",
    "language",
    "lang",
    "ss",
}


@dataclass(frozen=True)
class NormalizedURL:
    """Stores both the canonical comparison URL and original navigable URL."""

    original_url: str
    canonical_url: str
    host: str
    path: str
    preserved_params: tuple[tuple[str, str], ...]


def normalize_job_url(raw_url: str) -> NormalizedURL:
    """
    Normalize a job or application URL deterministically.
    - Lowercases scheme and host, removes default ports (:80, :443)
    - Strips tracking parameters while preserving essential job ID parameters
    - Normalizes trailing slash (except root '/') and drops URL fragments
    """
    original = str(raw_url or "").strip()
    if not original:
        return NormalizedURL(original_url="", canonical_url="", host="", path="", preserved_params=())

    parsed = urlparse(original)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower().strip()
    if netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    elif netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]

    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")

    kept: list[tuple[str, str]] = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl.startswith("utm_") or kl in TRACKING_PARAMS:
            continue
        if kl in IDENTITY_QUERY_PARAMS or len(kl) <= 24:
            # Keep non-tracking params (sorted for deterministic canonical comparison)
            kept.append((k, v))
    kept.sort(key=lambda pair: (pair[0].lower(), pair[1]))

    query = urlencode(kept, doseq=True)
    canonical = urlunparse((scheme, netloc, path, "", query, ""))
    host = netloc.split("@")[-1].split(":")[0]
    return NormalizedURL(
        original_url=original,
        canonical_url=canonical,
        host=host,
        path=path,
        preserved_params=tuple(kept),
    )
