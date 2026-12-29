"""
Deterministic Freshness Timestamp & International Eligibility Extractors.

Rules enforced:
- Never invent a publication date (`posted_at`). Missing or unparseable dates remain "".
- Never reset `posted_at` when re-observing or editing an existing vacancy.
- Never infer visa sponsorship or international eligibility merely because a job is remote.
- Preserve verbatim evidence snippets for any non-unknown eligibility classification.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import re
from typing import Any


_COUNTRY_ALIASES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:united states|u\.s\.a?\.|usa)\b|,\s*(?:al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc)\b", re.I), "United States"),
    (re.compile(r"\b(?:new york|san francisco|seattle|austin|boston|chicago|los angeles|denver|atlanta|miami|california|texas|washington)\b", re.I), "United States"),
    (re.compile(r"\b(?:united kingdom|u\.k\.|england|scotland|wales|london|manchester|edinburgh|bristol|cambridge uk)\b", re.I), "United Kingdom"),
    (re.compile(r"\b(?:canada|toronto|vancouver|montreal|ottawa|calgary|waterloo)\b", re.I), "Canada"),
    (re.compile(r"\b(?:germany|deutschland|berlin|munich|münchen|frankfurt|hamburg|cologne|köln|stuttgart)\b", re.I), "Germany"),
    (re.compile(r"\b(?:france|paris|lyon|marseille|toulouse|nantes)\b", re.I), "France"),
    (re.compile(r"\b(?:japan|tokyo|osaka|kyoto|yokohama|fukuoka)\b", re.I), "Japan"),
    (re.compile(r"\b(?:singapore)\b", re.I), "Singapore"),
    (re.compile(r"\b(?:australia|sydney|melbourne|brisbane|perth|adelaide)\b", re.I), "Australia"),
    (re.compile(r"\b(?:united arab emirates|uae|u\.a\.e\.|dubai|abu dhabi)\b", re.I), "UAE"),
    (re.compile(r"\b(?:india|bengaluru|bangalore|hyderabad|mumbai|pune|chennai|gurugram|gurgaon|noida|new delhi|delhi|kolkata|ahmedabad)\b", re.I), "India"),
    (re.compile(r"\b(?:netherlands|amsterdam|rotterdam|utrecht|eindhoven)\b", re.I), "Netherlands"),
    (re.compile(r"\b(?:ireland|dublin|cork|galway)\b", re.I), "Ireland"),
    (re.compile(r"\b(?:spain|madrid|barcelona)\b", re.I), "Spain"),
    (re.compile(r"\b(?:italy|milan|rome|turin)\b", re.I), "Italy"),
    (re.compile(r"\b(?:switzerland|zurich|zürich|geneva|basel)\b", re.I), "Switzerland"),
    (re.compile(r"\b(?:sweden|stockholm|gothenburg)\b", re.I), "Sweden"),
    (re.compile(r"\b(?:poland|warsaw|krakow|wroclaw)\b", re.I), "Poland"),
    (re.compile(r"\b(?:brazil|são paulo|sao paulo|rio de janeiro)\b", re.I), "Brazil"),
    (re.compile(r"\b(?:mexico|mexico city|guadalajara|monterrey)\b", re.I), "Mexico"),
    (re.compile(r"\b(?:south korea|seoul)\b", re.I), "South Korea"),
    (re.compile(r"\b(?:israel|tel aviv)\b", re.I), "Israel"),
    (re.compile(r"\b(?:worldwide|global|anywhere)\b", re.I), "Worldwide"),
]

_ISO_COUNTRY_MAP = {
    "US": "United States",
    "USA": "United States",
    "GB": "United Kingdom",
    "UK": "United Kingdom",
    "CA": "Canada",
    "DE": "Germany",
    "FR": "France",
    "JP": "Japan",
    "SG": "Singapore",
    "AU": "Australia",
    "AE": "UAE",
    "UAE": "UAE",
    "IN": "India",
    "NL": "Netherlands",
    "IE": "Ireland",
    "ES": "Spain",
    "IT": "Italy",
    "CH": "Switzerland",
    "SE": "Sweden",
    "PL": "Poland",
    "BR": "Brazil",
    "MX": "Mexico",
    "KR": "South Korea",
    "IL": "Israel",
}

_VISA_POSITIVE_RE = re.compile(
    r"(?:visa\s+sponsorship\s+(?:is\s+)?(?:available|provided|offered)|we\s+(?:offer|provide|support)\s+visa\s+sponsorship|"
    r"(?:h-?1b|tier\s*2|skilled\s+worker|eu\s+blue\s+card)\s+sponsorship|will\s+sponsor\s+(?:a\s+)?(?:work\s+)?visa)",
    re.I,
)
_VISA_NEGATIVE_RE = re.compile(
    r"(?:no\s+visa\s+sponsorship|unable\s+to\s+sponsor|cannot\s+sponsor|does?\s+not\s+(?:offer|provide)\s+(?:visa\s+)?sponsorship|"
    r"without\s+(?:visa\s+)?sponsorship|sponsorship\s+is\s+not\s+available|not\s+eligible\s+for\s+(?:visa\s+)?sponsorship|"
    r"(?:u\.s\.|us)\s+citizens?\s+only|security\s+clearance\s+required)",
    re.I,
)
_RELOC_POSITIVE_RE = re.compile(
    r"(?:relocation\s+(?:assistance|package|support|bonus|stipend)\s+(?:is\s+)?(?:available|provided|offered|included)|"
    r"we\s+(?:offer|provide|support|include)\s+(?:[\w\s,]{0,40}\s+)?relocation(?:\s+(?:assistance|package|support|bonus|stipend))?|"
    r"relocation\s+(?:assistance|package|support)\s+(?:available|offered|provided))",
    re.I,
)
_RELOC_NEGATIVE_RE = re.compile(
    r"(?:no\s+relocation|relocation\s+(?:is\s+)?not\s+(?:available|offered|provided))",
    re.I,
)
_WORK_AUTH_RE = re.compile(
    r"((?:authorized|authorization|eligible|right)\s+to\s+work\s+in\s+[A-Za-z\s\.]{2,35}(?:without\s+sponsorship)?|"
    r"(?:u\.s\.|us|uk|eu|canadian|australian|indian|singapore)\s+(?:work\s+)?(?:authorization|citizenship|permanent\s+residen[cy]|visa)\s+required)",
    re.I,
)
_REMOTE_GEO_RE = re.compile(
    r"(remote\s*(?:\(|[-–—:]\s*|\bin\b\s+)(?:us\s*only|usa\s*only|united states\s*only|uk\s*only|canada\s*only|india\s*only|"
    r"eu\s*only|emea\s*only|apac\s*only|north\s*america\s*only|europe\s*only|latam\s*only|us\s*or\s*canada)\)?|"
    r"(?:must\s+(?:be\s+based|reside|live)\s+in\s+(?:the\s+)?[A-Za-z\s]{2,35})|"
    r"(?:worldwide\s+remote|remote\s*[-–—(]?\s*(?:global|worldwide|anywhere)\)?|work\s+from\s+anywhere))",
    re.I,
)
_INTL_POSITIVE_RE = re.compile(
    r"(?:international\s+applicants?\s+(?:are\s+)?(?:welcome|encouraged|eligible)|"
    r"worldwide\s+remote|remote\s*[-–—(]?\s*(?:global|worldwide|anywhere)\)?|work\s+from\s+anywhere)",
    re.I,
)
_CURRENCY_PATTERNS = [
    ("USD", re.compile(r"(?:USD|\$)\s*\d[\d,]*(?:\.\d+)?(?:\s*[kKmM])?(?:\s*[-–—to]+\s*(?:USD|\$)?\s*\d[\d,]*(?:\.\d+)?(?:\s*[kKmM])?)?")),
    ("EUR", re.compile(r"(?:EUR|€)\s*\d[\d,\.]*(?:\s*[kKmM])?(?:\s*[-–—to]+\s*(?:EUR|€)?\s*\d[\d,\.]*(?:\s*[kKmM])?)?")),
    ("GBP", re.compile(r"(?:GBP|£)\s*\d[\d,]*(?:\s*[kKmM])?(?:\s*[-–—to]+\s*(?:GBP|£)?\s*\d[\d,]*(?:\s*[kKmM])?)?")),
    ("INR", re.compile(r"(?:INR|₹|Rs\.?)\s*\d[\d,]*(?:\s*(?:LPA|lac|lakhs?|Cr))?(?:\s*[-–—to]+\s*\d[\d,]*(?:\s*(?:LPA|lac|lakhs?|Cr))?)?", re.I)),
    ("JPY", re.compile(r"(?:JPY|¥)\s*\d[\d,]*(?:\s*[万kKmM])?")),
    ("CAD", re.compile(r"CAD\s*\$?\s*\d[\d,]*(?:\s*[kKmM])?")),
    ("AUD", re.compile(r"AUD\s*\$?\s*\d[\d,]*(?:\s*[kKmM])?")),
    ("SGD", re.compile(r"SGD\s*\$?\s*\d[\d,]*(?:\s*[kKmM])?")),
    ("AED", re.compile(r"AED\s*\d[\d,]*(?:\s*[kKmM])?")),
    ("CHF", re.compile(r"CHF\s*\d[\d,\']*(?:\s*[kKmM])?")),
]


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as UTC-naive ISO-8601 seconds."""
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def parse_iso_timestamp(raw: Any) -> str:
    """
    Parse an employer/API timestamp into UTC-naive ISO-8601 string, or return '' if unknown.
    Never returns datetime.now() as a fallback.
    """
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return ""
        # Milliseconds vs seconds heuristic (anything > year 2100 in seconds is ms)
        if val > 4_102_444_800:
            val = val / 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc).replace(tzinfo=None)
            if 2005 <= dt.year <= 2035:
                return dt.isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            return ""
        return ""

    text = str(raw).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{10,13}(?:\.\d+)?", text):
        return parse_iso_timestamp(float(text))

    # Standard ISO formats
    norm = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        if 2005 <= dt.year <= 2035:
            return dt.isoformat(timespec="seconds")
        return ""
    except ValueError:
        pass

    # Date-only YYYY-MM-DD
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if m:
        try:
            dt = datetime.fromisoformat(m.group(1))
            if 2005 <= dt.year <= 2035:
                return dt.isoformat(timespec="seconds")
        except ValueError:
            pass

    # RFC 2822 / HTTP date
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            if 2005 <= dt.year <= 2035:
                return dt.isoformat(timespec="seconds")
    except (TypeError, ValueError):
        pass

    return ""


def normalize_country(location_text: str, explicit_country: str = "") -> str:
    """Normalize explicit country code or location phrase into canonical country label."""
    exp = (explicit_country or "").strip()
    if exp:
        upper = exp.upper()
        if upper in _ISO_COUNTRY_MAP:
            return _ISO_COUNTRY_MAP[upper]
        if len(exp) > 2:
            for pat, label in _COUNTRY_ALIASES:
                if pat.search(exp):
                    return label
            return exp

    loc = (location_text or "").strip()
    if not loc:
        return ""
    for pat, label in _COUNTRY_ALIASES:
        if pat.search(loc):
            return label
    return ""


def detect_language_code(text: str) -> str:
    """Lightweight deterministic script/stopword language hint."""
    sample = (text or "")[:1200]
    if not sample.strip():
        return ""
    if re.search(r"[\u3040-\u30ff\u4e00-\u9faf]", sample):
        if re.search(r"[\u3040-\u30ff]", sample):
            return "ja"
        return "zh"
    if re.search(r"[\uac00-\ud7af]", sample):
        return "ko"
    lower = f" {sample.lower()} "
    if sum(w in lower for w in (" stellenanzeige ", " aufgaben ", " voraussetzungen ", " wir suchen ", " unbefristet ")) >= 2:
        return "de"
    if sum(w in lower for w in (" poste ", " missions ", " profil recherché ", " entreprise ", " nous recrutons ")) >= 2:
        return "fr"
    if re.search(r"\b(?:the|and|with|experience|responsibilities|requirements)\b", lower):
        return "en"
    return ""


def extract_international_eligibility(
    *,
    title: str = "",
    description: str = "",
    location: str = "",
    workplace_type: str = "",
    explicit_country: str = "",
    raw_meta: dict[str, Any] | None = None,
) -> dict[str, str]:
    """
    Deterministically extract country and international applicant eligibility signals.
    Never infers visa sponsorship or international eligibility solely from `workplace_type == "remote"`.
    """
    meta = raw_meta or {}
    country = normalize_country(location, explicit_country or str(meta.get("country", "") or ""))
    combined = "\n".join(p for p in (title, location, description[:4500]) if p)
    evidence_parts: list[str] = []

    visa = "unknown"
    m_neg = _VISA_NEGATIVE_RE.search(combined)
    m_pos = _VISA_POSITIVE_RE.search(combined)
    if m_neg:
        visa = "unavailable"
        evidence_parts.append(f"visa: {m_neg.group(0).strip()}")
    elif m_pos:
        visa = "available"
        evidence_parts.append(f"visa: {m_pos.group(0).strip()}")

    reloc = "unknown"
    mr_neg = _RELOC_NEGATIVE_RE.search(combined)
    mr_pos = _RELOC_POSITIVE_RE.search(combined)
    if mr_neg:
        reloc = "unavailable"
        evidence_parts.append(f"reloc: {mr_neg.group(0).strip()}")
    elif mr_pos:
        reloc = "available"
        evidence_parts.append(f"reloc: {mr_pos.group(0).strip()}")

    work_auth = ""
    ma = _WORK_AUTH_RE.search(combined)
    if ma:
        work_auth = ma.group(1).strip()[:120]
        evidence_parts.append(f"auth: {work_auth}")

    remote_geo = ""
    mg = _REMOTE_GEO_RE.search(combined)
    if mg:
        remote_geo = mg.group(0).strip()[:120]
        evidence_parts.append(f"geo: {remote_geo}")

    # Strict international eligibility logic
    intl = "unknown"
    mi = _INTL_POSITIVE_RE.search(combined)
    if visa == "unavailable" or (remote_geo and re.search(r"only|must\s+(?:be\s+based|reside|live)", remote_geo, re.I) and not re.search(r"worldwide|global|anywhere", remote_geo, re.I)):
        intl = "no"
    elif visa == "available" or mi or (remote_geo and re.search(r"worldwide|global|anywhere", remote_geo, re.I)):
        intl = "yes"
        if mi:
            evidence_parts.append(f"intl: {mi.group(0).strip()}")

    salary_text = str(meta.get("salary_info") or meta.get("salary_text") or "")[:120]
    salary_currency = str(meta.get("currency") or meta.get("salary_currency") or "")[:10]
    if not salary_text:
        for curr, pat in _CURRENCY_PATTERNS:
            ms = pat.search(combined[:2500])
            if ms:
                salary_text = ms.group(0).strip()[:100]
                if not salary_currency:
                    salary_currency = curr
                break

    employer_location = str(meta.get("employer_location") or "")[:120]
    lang = detect_language_code(f"{title} {description[:1000]}")

    return {
        "country": country,
        "employer_location": employer_location,
        "job_location": (location or "")[:180],
        "visa_sponsorship": visa,
        "relocation_assistance": reloc,
        "work_authorization": work_auth,
        "remote_geo_restrictions": remote_geo,
        "international_eligible": intl,
        "eligibility_evidence": " | ".join(evidence_parts)[:240],
        "salary_text": salary_text,
        "salary_currency": salary_currency,
        "language_code": lang,
    }

def publication_bucket(raw, precision, now=None):
    """Use only explicitly sourced instants for rolling windows."""
    stamp = parse_iso_timestamp(raw)
    if not stamp:
        return "unknown"
    age = (datetime.fromisoformat(parse_iso_timestamp(now or utc_now_iso()))
           - datetime.fromisoformat(stamp)).total_seconds()
    if age < 0:
        return "future"
    if precision == "date":
        return "date_only"
    if precision != "instant":
        return "unknown"
    return "last_hour" if age <= 3600 else "day" if age <= 86400 else "older"


def publication_origin(metadata, stamp):
    for key in ("first_published", "publishedAt", "datePosted", "published_at", "published_date", "publicationDate"):
        raw = metadata.get(key)
        if not raw or not stamp or parse_iso_timestamp(raw) != stamp:
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(raw)):
            return key, "date"
        if re.fullmatch(r"\d{10}|\d{13}", str(raw)):
            return key, "instant"
        try:
            dt = datetime.fromisoformat(str(raw))
            if dt.tzinfo and ":" in str(raw):
                return key, "instant"
        except ValueError:
            continue
    return "", "unknown"
