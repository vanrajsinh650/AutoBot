"""Independent two-pass form validation (Pass A: Expected Values, Pass B: Actual Browser Values)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from src.application.preflight import preflight


@dataclass
class ValidationReport:
    passed: bool
    pass_a_errors: list[str] = field(default_factory=list)
    pass_b_errors: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return [*self.pass_a_errors, *self.pass_b_errors]


def pass_a_expected_values(
    job: dict[str, Any],
    fields: list[dict[str, Any]],
    answers: list[str],
    *,
    authorized: bool = True,
) -> ValidationReport:
    """
    PASS A: Validate expected answers against candidate evidence, question meaning,
    formats, allowed options, eligibility, authorization, and active resume version.
    """
    errors: list[str] = []
    if not authorized:
        errors.append("Candidate authorization is missing or revoked.")
    if job.get("eligibility") not in ("eligible", "manual_confirmed", None, ""):
        if job.get("eligibility") == "ineligible":
            errors.append("Job is marked ineligible for candidate.")

    try:
        preflight(job, fields, answers)
    except ValueError as exc:
        errors.append(str(exc))

    for idx, (f, val) in enumerate(zip(fields, answers, strict=True), start=1):
        kind = f.get("type") or "text"
        if not val:
            continue
        if kind == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", val.strip()):
            errors.append(f"Field {idx} (email) has an invalid email format.")
        elif kind == "url" and not val.strip().lower().startswith(("http://", "https://")):
            errors.append(f"Field {idx} (url) must start with http:// or https://.")
        elif kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val.strip()):
            errors.append(f"Field {idx} (date) must use YYYY-MM-DD format.")
        elif kind == "number" and not re.fullmatch(r"-?\d+(?:\.\d+)?", val.strip()):
            errors.append(f"Field {idx} (number) must be numeric.")

    return ValidationReport(passed=not errors, pass_a_errors=errors)


def _normalized_dest(url: str) -> tuple[str, str, str, str]:
    parsed = urlsplit((url or "").strip())
    return (
        parsed.scheme.lower(),
        parsed.netloc.lower(),
        parsed.path.rstrip("/"),
        parsed.query,
    )


def pass_b_actual_browser_values(
    *,
    fields: list[dict[str, Any]],
    answers: list[str],
    readback_values: list[str],
    validity_ok: list[bool],
    file_ok: bool,
    current_url: str,
    expected_url: str,
    form_changed: bool = False,
) -> ValidationReport:
    """
    PASS B: Verify rendered browser state matches Pass A expectations,
    every required field is complete, no validation errors remain,
    the right resume is attached, and destination URL is unchanged.
    """
    errors: list[str] = []
    if form_changed:
        errors.append("Conditional or dynamic form controls changed after filling.")
    cur_dest = _normalized_dest(current_url)
    exp_dest = _normalized_dest(expected_url)
    if (
        cur_dest[:3] != exp_dest[:3]
        or (exp_dest[3] and cur_dest[3] != exp_dest[3])
        or not cur_dest[1]
    ):
        errors.append("Application destination changed unexpectedly.")
    if not file_ok:
        errors.append("Attached resume file name or SHA-256 digest does not match.")

    for idx, (f, expected_val, actual_val, is_valid) in enumerate(
        zip(fields, answers, readback_values, validity_ok, strict=True),
        start=1,
    ):
        kind = f.get("type") or "text"
        if not is_valid:
            errors.append(f"Field {idx} ({kind}) failed browser validation.")
        if f.get("required") and (not actual_val or (kind == "checkbox" and actual_val != "Yes")):
            errors.append(f"Field {idx} ({kind}) is incomplete in the rendered form.")
        if kind == "tel":
            norm_exp = re.sub(r"[ ().-]", "", expected_val)
            norm_act = re.sub(r"[ ().-]", "", actual_val)
            if norm_exp != norm_act:
                errors.append(f"Field {idx} (tel) readback '{actual_val}' != '{expected_val}'.")
        elif kind != "file" and kind != "omit-file":
            if actual_val != expected_val:
                errors.append(f"Field {idx} ({kind}) readback '{actual_val}' != '{expected_val}'.")

    return ValidationReport(passed=not errors, pass_b_errors=errors)
