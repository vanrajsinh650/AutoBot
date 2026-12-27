"""Direct ATS application-form resolution and verification."""

from src.discovery.applications.form_detector import FormDetectionResult, detect_form_in_html
from src.discovery.applications.form_resolver import ApplicationFormResolver, ResolvedApplication
from src.discovery.applications.form_validator import (
    PUBLISHABLE_STRICT_STATES,
    SEPARATE_AUTH_STATES,
    is_generic_career_homepage,
    validate_resolved_form,
)
from src.discovery.applications.redirect_resolver import RedirectResolution, resolve_redirects_safely

__all__ = [
    "ApplicationFormResolver",
    "FormDetectionResult",
    "PUBLISHABLE_STRICT_STATES",
    "RedirectResolution",
    "ResolvedApplication",
    "SEPARATE_AUTH_STATES",
    "detect_form_in_html",
    "is_generic_career_homepage",
    "resolve_redirects_safely",
    "validate_resolved_form",
]
