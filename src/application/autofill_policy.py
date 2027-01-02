"""Conservative policy for pre-filling candidate contact fields."""

import re

_CONTACT_FIELDS = {
    "first name": "first_name", "given name": "first_name",
    "last name": "last_name", "surname": "last_name", "family name": "last_name",
    "full name": "full_name", "legal full name": "full_name", "name": "full_name",
    "email": "email", "email address": "email", "e-mail address": "email",
    "phone": "phone", "phone number": "phone", "mobile number": "phone",
    "linkedin": "linkedin", "linkedin profile": "linkedin", "linkedin url": "linkedin",
    "linkedln": "linkedin", "linkedln profile": "linkedin",
    "github": "github", "github url": "github", "github profile": "github",
    "portfolio": "portfolio", "portfolio url": "portfolio",
}

REVIEW_REQUIRED = {
    "success": False,
    "status": "requires_manual",
    "reason_code": "REVIEW_ONLY",
    "description": "Review the draft and submit it yourself on the employer's site.",
}


def verified_contact_answer(question, candidate, options=None, field_type="text"):
    """Use only an exact contact label and a supplied candidate value."""
    if options or field_type not in {"text", "email", "tel", "url"}:
        return ""
    label = re.sub(r"\s+", " ", (question or "").strip().casefold())
    label = re.sub(r"\s*\(required\)$", "", label.rstrip(" *:").rstrip())
    key = _CONTACT_FIELDS.get(label)
    value = candidate.get(key) if key else None
    if not isinstance(value, str) or value.strip().casefold() in {
        "", "unknown", "candidate", "user a", "user b", "n/a",
    }:
        return ""
    return value.strip()
