"""Canonical 14-state durable application lifecycle and compatibility mapping."""

from __future__ import annotations

CANONICAL_STATES = (
    "discovered",
    "eligible",
    "inspecting",
    "needs_answer",
    "ready",
    "authorized",
    "filling",
    "sending",
    "awaiting_verification",
    "confirmed",
    "rejected",
    "uncertain",
    "manual_intervention",
    "cancelled",
)

_DB_TO_CANONICAL = {
    "queued": "eligible",
    "inspecting": "inspecting",
    "review": "needs_answer",
    "approved": "authorized",
    "filling": "filling",
    "sending": "sending",
    "waiting_email": "awaiting_verification",
    "waiting_email_code": "awaiting_verification",
    "submitted": "confirmed",
    "rejected": "rejected",
    "uncertain": "uncertain",
    "manual": "manual_intervention",
    "cancelled": "cancelled",
}


def canonical_state(row: dict) -> str:
    """Map internal queue row state + form completeness to the 14-state lifecycle."""
    state = (row.get("state") or "").strip().lower()
    if state == "review":
        form = row.get("form")
        if isinstance(form, dict):
            fields = form.get("fields") or []
            missing = any(
                f.get("required") and not str(f.get("value") or "").strip()
                for f in fields
            )
            return "needs_answer" if missing else "ready"
        if row.get("reason") == "awaiting_approval":
            return "ready"
        return "needs_answer"
    if state == "submitted" and not row.get("receipt"):
        return "uncertain"
    return _DB_TO_CANONICAL.get(state, "manual_intervention")
