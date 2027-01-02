"""5-Layer Intelligent Screening Question Engine (Profile -> Evidence -> Memory -> Groq -> User)."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from src.application.autofill_policy import verified_contact_answer
from src.application.preflight import address_parts, phone_pair
from src.application.screening import QUESTIONS, normalize, screening_key, valid_city
from src.utils.groq_client import (
    call_groq_structured,
    validate_screening_interpretation,
    wrap_untrusted_text,
)

ATTEST_RE = re.compile(
    r"\b(agree|acknowledge|consent|certify|declare|confirm|attest|authorize|privacy policy|terms and conditions)\b",
    re.IGNORECASE,
)
SENSITIVE_RE = re.compile(
    r"\b(race|gender|ethnic|veteran|disability|religion|health|passport|national id|ssn|password|sexual)\b",
    re.IGNORECASE,
)


def _clean_label(label: str) -> str:
    return " ".join((label or "").casefold().strip(" *?:.").split())


def detect_currency_and_units(label: str, country: str = "") -> tuple[str, str]:
    low = (label or "").casefold()
    currency = ""
    if "inr" in low or "₹" in low or "lpa" in low or "ctc" in low or (country or "").casefold() == "india":
        currency = "INR"
    elif "usd" in low or "$" in low or "united states" in (country or "").casefold():
        currency = "USD"
    elif "eur" in low or "€" in low:
        currency = "EUR"
    units = ""
    if "lpa" in low or "lakhs" in low:
        units = "LPA"
    elif "month" in low or "monthly" in low:
        units = "monthly"
    elif "year" in low or "annual" in low:
        units = "annual"
    elif "day" in low:
        units = "days"
    elif "week" in low:
        units = "weeks"
    return currency, units


def analyze_question(
    field: dict[str, Any],
    *,
    location: str = "",
    country: str = "",
    company: str = "",
) -> dict[str, Any]:
    """Extract question intent, expected data type, currency, units, and risk metadata."""
    label = field.get("label") or ""
    clean = _clean_label(label)
    currency, units = detect_currency_and_units(label, country)
    is_attest = bool(ATTEST_RE.search(label))
    is_sensitive = bool(SENSITIVE_RE.search(label))
    intent = screening_key(label, location) or clean
    if field.get("type") == "city" or clean in ("current city", "current location"):
        intent = "current_city"
    elif "current" in clean and any(k in clean for k in ("salary", "ctc", "compensation")):
        intent = "current_salary"
    elif "expected" in clean and any(k in clean for k in ("salary", "ctc", "compensation")):
        intent = "expected_salary"
    elif "graduation" in clean:
        intent = "graduation_status"
    elif "notice" in clean:
        intent = "notice_period"
    elif "sponsor" in clean:
        intent = "visa_sponsorship"
    elif "authoriz" in clean or "permitted to work" in clean:
        intent = "work_authorization"
    return {
        "intent": intent,
        "data_type": field.get("type") or "text",
        "required": bool(field.get("required")),
        "options": list(field.get("options") or []),
        "country": country,
        "currency": currency,
        "units": units,
        "employer_context": company,
        "is_attestation": is_attest,
        "is_sensitive": is_sensitive,
        "is_negative_phrasing": bool(re.search(r"\b(not|never|unable|cannot|decline|opt[- ]?out)\b", clean)),
    }


def _layer1_profile_match(
    field: dict[str, Any],
    profile: dict[str, Any],
    *,
    location: str = "",
) -> tuple[str, str]:
    """Layer 1: Exact verified profile field matching (no fabrication)."""
    label = field.get("label") or ""
    clean = _clean_label(label)
    ftype = field.get("type") or "text"
    options = field.get("options") or []

    candidate = {
        **profile,
        "linkedin": profile.get("linkedin_url", ""),
        "github": profile.get("github_url", ""),
        "portfolio": profile.get("portfolio_url", ""),
    }
    direct = verified_contact_answer(label, candidate, options=options, field_type=ftype)
    if direct:
        return direct, "Verified candidate profile"

    prev_emp = (profile.get("previous_employers") or [""])[0] if isinstance(profile.get("previous_employers"), list) else ""
    recent_title = (profile.get("job_titles") or [""])[0] if isinstance(profile.get("job_titles"), list) else ""
    extra_map = {
        "name": profile.get("full_name", ""),
        "preferred first name": profile.get("first_name", ""),
        "what's your preferred first name": profile.get("first_name", ""),
        "what is your preferred first name": profile.get("first_name", ""),
        "middle name": profile.get("middle_name", ""),
        "personal website": profile.get("personal_website") or profile.get("portfolio_url", ""),
        "website": profile.get("personal_website") or profile.get("portfolio_url", ""),
        "current company": profile.get("current_employer") or prev_emp,
        "current employer": profile.get("current_employer") or prev_emp,
        "most recent employer": profile.get("current_employer") or prev_emp,
        "current job title": profile.get("headline") or recent_title,
        "most recent job title": profile.get("headline") or recent_title,
        "current title": profile.get("headline") or recent_title,
        "years of full-time professional experience": profile.get("explicit_years_experience", ""),
        "years of professional experience": profile.get("explicit_years_experience", ""),
    }
    val = str(extra_map.get(clean) or "").strip()
    if val and ftype in ("text", "url", "number") and (not options or val in options):
        return val, "Verified candidate profile"

    loc = str(profile.get("location") or "").strip()
    if valid_city(loc) and loc.count(",") == 2 and ftype == "text" and not options:
        city_part, state_part, _ = [x.strip() for x in loc.split(",")]
        if clean == "city":
            return city_part, "Verified location from profile"
        if clean in ("state", "state province"):
            return state_part, "Verified location from profile"

    if clean in ("country", "country code", "phone country", "country calling code") and options:
        code = str(profile.get("country_calling_code") or "").strip()
        if not code and str(profile.get("phone") or "").startswith("+"):
            m_code = re.match(r"(\+\d{1,4})", str(profile["phone"]).strip())
            if m_code:
                code = m_code.group(1)
        if code:
            dial_matches = [o for o in options if re.search(rf"\s{re.escape(code)}$", o.strip())]
            if len(dial_matches) == 1:
                return dial_matches[0], "Verified phone country code"
        country_name = str(profile.get("country") or "").strip()
        if country_name:
            exact_country = [o for o in options if o.strip().casefold() == country_name.casefold()]
            if len(exact_country) == 1:
                return exact_country[0], "Verified candidate country"

    # Education exact fields
    edus = profile.get("education") or []
    if isinstance(edus, list) and edus and isinstance(edus[0], dict):
        edu0 = edus[0]
        edu_val = ""
        if clean in ("university", "university name"):
            edu_val = edu0.get("university") or edu0.get("institution", "")
        elif clean in ("college", "college name"):
            edu_val = edu0.get("college") or edu0.get("institution", "")
        elif clean in ("degree", "degree program"):
            edu_val = edu0.get("degree", "")
        elif clean in ("specialization", "major", "field of study"):
            edu_val = edu0.get("specialization", "")
        elif clean in ("cgpa", "gpa", "percentage"):
            edu_val = edu0.get("cgpa_or_percentage", "")
        elif clean in ("graduation date", "graduation year") and edu0.get("graduation_date"):
            edu_val = edu0.get("graduation_date", "")
        elif clean in ("expected graduation date", "expected graduation year") and edu0.get("expected_graduation_date"):
            edu_val = edu0.get("expected_graduation_date", "")
        if edu_val and ftype in ("text", "number") and (not options or edu_val in options):
            return str(edu_val), "Verified education record"

    if ftype == "city" and profile.get("location") and valid_city(profile["location"]):
        return profile["location"], "Explicit location from profile"
    return "", ""


def _layer2_resume_evidence(
    field: dict[str, Any],
    facts: list[dict[str, Any]],
) -> tuple[str, str]:
    """Layer 2: Verified resume provenance facts (never guess)."""
    clean = _clean_label(field.get("label") or "")
    ftype = field.get("type") or "text"
    options = field.get("options") or []
    if ftype in ("file", "omit-file", "checkbox"):
        return "", ""

    key_map = {
        "first name": "first_name",
        "middle name": "middle_name",
        "last name": "last_name",
        "full name": "full_name",
        "email": "email",
        "phone": "phone",
        "country calling code": "country_calling_code",
        "linkedin": "linkedin_url",
        "github": "github_url",
        "portfolio": "portfolio_url",
        "personal website": "personal_website",
        "current employer": "current_employer",
        "years of professional experience": "explicit_years_experience",
    }
    target_key = key_map.get(clean)
    if not target_key:
        return "", ""
    for fact in facts:
        if fact.get("fact_key") == target_key and fact.get("verification_status") in ("verified", "user_confirmed"):
            val = fact.get("value")
            if isinstance(val, str) and val.strip() and (not options or val.strip() in options):
                return val.strip(), f"Resume evidence ({fact.get('source', 'resume')})"
    return "", ""


def _layer3_memory_match(
    field: dict[str, Any],
    scope_key: str | None,
    memory_rows: dict[str, dict[str, Any]],
    preferences_answers: dict[str, Any],
    *,
    location: str = "",
) -> tuple[str, str, bool]:
    """
    Layer 3: Exact scoped matches from approved answer memory.
    Returns (value, source, force_ask_every_time).
    """
    if scope_key and scope_key in memory_rows:
        row = memory_rows[scope_key]
        if row.get("reuse_mode") == "ask_every_time":
            return "", "Marked 'Ask me every time'", True
        val = str(row.get("answer") or "")
        opts = field.get("options") or []
        if val and (not opts or val in opts):
            return val, "Approved answer memory", False

    # Also check global screening templates saved in job_preferences
    key = screening_key(field.get("label") or "", location)
    if field.get("type") == "city":
        key = "current_city"
    if key and preferences_answers.get(key):
        val = str(preferences_answers[key]).strip()
        opts = field.get("options") or []
        if opts:
            exact = [o for o in opts if o.casefold() == val.casefold()]
            if len(exact) == 1:
                return exact[0], "Saved job preference", False
        elif field.get("type") in ("text", "city", "number"):
            return val, "Saved job preference", False
    return "", "", False


def _layer4_groq_interpret(
    field: dict[str, Any],
    meta: dict[str, Any],
    facts: list[dict[str, Any]],
    *,
    user_id: int | None = None,
) -> dict[str, Any] | None:
    """
    Layer 4: Semantic interpretation using Groq (openai/gpt-oss-20b -> 120b).
    Never returns unverified guesses as auto-approved answers — only suggestions with evidence.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("AUTOBOT_ENABLE_GROQ_IN_TESTS") != "1":
        return None
    if meta["is_attestation"] or meta["is_sensitive"] or field.get("type") in ("file", "omit-file"):
        return None

    fact_summary = [
        {"key": f.get("fact_key"), "value": f.get("value"), "status": f.get("verification_status")}
        for f in facts[:30]
        if f.get("verification_status") in ("verified", "user_confirmed", "extracted")
    ]
    options_json = json.dumps(meta["options"][:40])
    prompt = (
        "Interpret this job application form question using ONLY the verified candidate facts below.\n"
        "Distinguish carefully between: current salary vs expected salary, monthly vs annual compensation, "
        "professional vs academic experience, current residence vs preferred work location, "
        "current work authorization vs future visa sponsorship, graduation status, notice period, and negative phrasing.\n"
        "If options are given and no option exactly matches verified facts, set requires_user_input=true and suggested_answer=''.\n"
        "NEVER fabricate values.\n\n"
        f"Candidate facts: {json.dumps(fact_summary)}\n"
        f"Country: {meta['country']} | Currency: {meta['currency']} | Units: {meta['units']}\n"
        f"Question field type: {meta['data_type']} | Required: {meta['required']} | Options: {options_json}\n"
        f"Question label: {wrap_untrusted_text(field.get('label') or '', 'question_label')}\n"
        f"Employer context: {wrap_untrusted_text(meta['employer_context'] or '', 'employer_name')}\n\n"
        "Return strict JSON with keys: field_intent, suggested_answer, evidence_reference, requires_user_input, reason."
    )
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["field_intent", "suggested_answer", "evidence_reference", "requires_user_input", "reason"],
        "properties": {
            "field_intent": {"type": "string"},
            "suggested_answer": {"type": "string"},
            "evidence_reference": {"type": "string"},
            "requires_user_input": {"type": "boolean"},
            "reason": {"type": "string"},
        },
    }
    res = call_groq_structured(
        task="screening_interpretation",
        system_prompt="You are a strict form-question interpreter.",
        user_prompt=prompt,
        schema_name="screening_interpretation",
        json_schema=schema,
        user_id=user_id,
        validator=validate_screening_interpretation,
    )
    if not res:
        return None
    # Verify independently: option must exist verbatim if options are constrained,
    # and suggestion is NEVER auto-filled if evidence_reference is empty.
    if meta["options"] and res["suggested_answer"] and res["suggested_answer"] not in meta["options"]:
        res["suggested_answer"] = ""
        res["requires_user_input"] = True
    if not res["evidence_reference"].strip():
        res["suggested_answer"] = ""
        res["requires_user_input"] = True
    return res


def resolve_form_fields(
    fields: list[dict[str, Any]],
    *,
    uid: int,
    profile: dict[str, Any],
    facts: list[dict[str, Any]],
    memory_rows: dict[str, dict[str, Any]],
    preferences_answers: dict[str, Any],
    scope_fn: Any,
    suggest_fn: Any,
    location: str = "",
    company: str = "",
    country: str = "",
    allow_groq: bool = True,
) -> dict[str, Any]:
    """
    Run the 5-layer resolution pipeline across all form fields.
    Returns unresolved questions metadata and counts without fabricating answers.
    """
    suggest_fn(fields, preferences_answers, location)
    for index, value in address_parts(fields, preferences_answers).items():
        part = fields[index]
        if part["type"] == "text" or value in part.get("options", []):
            part.update(value=value, source="Current city from your profile", layer=1)

    pair = phone_pair(fields, profile.get("phone"))
    if pair:
        pos, dial, national = pair
        for idx, val in ((pos, dial), (pos + 1, national)):
            fields[idx].update(value=val, source="Phone number from your profile", layer=1)

    unresolved: list[dict[str, Any]] = []
    for idx, f in enumerate(fields):
        meta = analyze_question(f, location=location, country=country, company=company)
        f["question_meta"] = meta

        if meta["is_attestation"]:
            f["attestation"] = True
            f["value"] = ""
            if f.get("required"):
                unresolved.append({
                    "index": idx,
                    "label": f.get("label") or "",
                    "reason": "Explicit legal consent or attestation required.",
                    "meta": meta,
                })
            continue
        if meta["is_sensitive"]:
            f["value"] = ""
            if f.get("required"):
                unresolved.append({
                    "index": idx,
                    "label": f.get("label") or "",
                    "reason": "Sensitive demographic or identity field requires your direct input.",
                    "meta": meta,
                })
            continue

        scope_key = scope_fn(uid, f, location, company, country)
        if scope_key:
            f["scope"] = scope_key

        # Layer 3 check first if marked "ask_every_time" so we don't auto-fill
        val3, src3, force_ask = _layer3_memory_match(
            f, scope_key, memory_rows, preferences_answers, location=location
        )
        if force_ask:
            f["value"] = ""
            f["ask_every_time"] = True
            f["source"] = src3
            if f.get("required"):
                unresolved.append({
                    "index": idx,
                    "label": f.get("label") or "",
                    "scope": scope_key,
                    "reason": "Configured as 'Ask me every time'.",
                    "meta": meta,
                })
            continue

        if not f.get("value"):
            val1, src1 = _layer1_profile_match(f, profile, location=location)
            if val1:
                f["value"] = val1
                f["source"] = src1
                f["layer"] = 1
        if not f.get("value"):
            val2, src2 = _layer2_resume_evidence(f, facts)
            if val2:
                f["value"] = val2
                f["source"] = src2
                f["layer"] = 2
        if not f.get("value") and val3:
            f["value"] = val3
            f["source"] = src3
            f["layer"] = 3

        if not f.get("value") and f.get("required"):
            suggestion = ""
            reason = f"Missing required {meta['intent'].replace('_', ' ')} answer."
            if allow_groq:
                interp = _layer4_groq_interpret(f, meta, facts, user_id=uid)
                if interp:
                    f["groq_interpretation"] = interp
                    if interp.get("suggested_answer"):
                        f["suggestion"] = interp["suggested_answer"]
                        f["suggestion_evidence"] = interp.get("evidence_reference", "")
                        suggestion = interp["suggested_answer"]
                    if interp.get("reason"):
                        reason = interp["reason"]
            f["needs_attention_reason"] = reason
            unresolved.append({
                "index": idx,
                "label": f.get("label") or "",
                "scope": scope_key,
                "suggestion": suggestion,
                "reason": reason,
                "meta": meta,
            })

    return {
        "unresolved": unresolved,
        "all_resolved": len(unresolved) == 0,
    }
