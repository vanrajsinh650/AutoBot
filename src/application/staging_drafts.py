"""
Synthetic draft generation for the AutoBot v2 staging vertical slice.

The staging worker must NEVER contact employers, open browsers, or call LLM
providers. It produces deterministic, clearly-labelled synthetic drafts from
the persisted request payload so the durable queue can be exercised end to
end (enqueue -> lease -> draft -> read back) offline.

Review-only policy is preserved: unknown facts stay blank, and every draft
states that a candidate must submit it manually.
"""

from __future__ import annotations

from typing import Any, Dict

from src.storage.draft_queue import get_request_payload


def synthetic_draft_handler(item: Dict[str, Any], conn: Any) -> Dict[str, Any]:
    """
    Build a deterministic synthetic draft for a leased queue item.

    Raises nothing on its own; the worker's bounded-retry path handles any
    unexpected error. Never performs network, browser, or model calls.
    """
    payload = get_request_payload(conn, int(item["id"]))

    title = str(payload.get("title") or "").strip()
    company = str(payload.get("company") or "").strip()
    location = str(payload.get("location") or "").strip()

    role_part = title or "the posted role"
    company_part = f" at {company}" if company else ""
    location_part = f" in {location}" if location else ""

    return {
        "draft_type": item.get("draft_type") or "cover_letter",
        "title": title,
        "company": company,
        "location": location,
        "body": (
            f"Synthetic staging draft for {role_part}{company_part}{location_part}. "
            "This draft was generated offline by the staging worker for queue "
            "verification only. It contains no real candidate facts; unknown "
            "fields are intentionally left blank. Review-only: a candidate must "
            "open the employer form and submit this manually."
        ),
        "unknown_facts_blank": True,
        "generated_by": "staging-synthetic-worker",
        "review_required": True,
    }