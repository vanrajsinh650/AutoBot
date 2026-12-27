"""
Direct ATS Application-Form Resolver Orchestrator.
Resolves candidate URLs through SSRF-safe redirects, provider handlers,
HTML form inspection, and strict validation, recording verification history.
"""

from dataclasses import dataclass
from datetime import datetime
import json
import sqlite3
from typing import Optional

import aiohttp

from src.discovery.applications.form_detector import detect_form_in_html
from src.discovery.applications.form_validator import validate_resolved_form
from src.discovery.applications.provider_handlers import resolve_provider_apply_hint
from src.discovery.applications.redirect_resolver import resolve_redirects_safely
from src.discovery.identity.board_resolver import detect_board_from_url
from src.discovery.identity.url_normalizer import normalize_job_url
from src.discovery.verification.job_status import classify_http_status


@dataclass(frozen=True)
class ResolvedApplication:
    form_url: str
    normalized_form_url: str
    provider: str
    form_kind: str
    verification_status: str
    employer_verified: bool
    job_id_verified: bool
    reason: str
    http_status: int = 0


class ApplicationFormResolver:
    """Resolves and persists verified official application destinations."""

    async def resolve(
        self,
        *,
        job_url: str,
        apply_url_hint: str = "",
        provider_hint: str = "",
        expected_company_name: str = "",
        expected_company_domain: str = "",
        expected_job_id: str = "",
        raw_data: dict | None = None,
        live_fetch: bool = False,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> ResolvedApplication:
        target = apply_url_hint or job_url
        board = detect_board_from_url(target)
        provider = (provider_hint or board.provider or "custom_website").lower()

        hint = resolve_provider_apply_hint(
            provider,
            job_url=job_url,
            apply_url_hint=apply_url_hint,
            raw_data=raw_data,
        )
        candidate_url = hint.form_url or target
        proposed_status = hint.default_status
        form_kind = hint.form_kind
        http_status = 0

        if live_fetch and candidate_url and not candidate_url.lower().startswith("mailto:"):
            redir, html = await resolve_redirects_safely(candidate_url, session=session, fetch_html=True)
            http_status = redir.http_status
            if redir.blocked_reason:
                return ResolvedApplication(
                    form_url=redir.final_url,
                    normalized_form_url=normalize_job_url(redir.final_url).canonical_url,
                    provider=detect_board_from_url(redir.final_url).provider,
                    form_kind="blocked",
                    verification_status="BLOCKED",
                    employer_verified=False,
                    job_id_verified=False,
                    reason=redir.blocked_reason,
                    http_status=http_status,
                )
            candidate_url = redir.final_url
            provider = detect_board_from_url(candidate_url).provider
            http_class = classify_http_status(http_status, html)
            if http_class in ("EXPIRED", "BLOCKED", "UNVERIFIED"):
                return ResolvedApplication(
                    form_url=candidate_url,
                    normalized_form_url=normalize_job_url(candidate_url).canonical_url,
                    provider=provider,
                    form_kind="http_check",
                    verification_status=http_class,
                    employer_verified=False,
                    job_id_verified=False,
                    reason=f"http_status_{http_status}",
                    http_status=http_status,
                )
            if html:
                det = detect_form_in_html(html, page_url=candidate_url)
                if det.status in ("EXPIRED", "BLOCKED", "AUTH_REQUIRED", "EMAIL_ONLY"):
                    proposed_status = det.status
                    form_kind = det.form_kind
                elif det.status in ("FORM_VERIFIED", "FORM_EMBEDDED"):
                    proposed_status = det.status
                    form_kind = det.form_kind
                    if det.discovered_apply_url:
                        candidate_url = det.discovered_apply_url
                        provider = detect_board_from_url(candidate_url).provider
                elif proposed_status not in ("FORM_VERIFIED", "FORM_EMBEDDED", "AUTH_REQUIRED"):
                    # Keep API-verified SPA endpoints (e.g. Ashby applyUrl, BambooHR React) when 200 OK
                    proposed_status = det.status
                    form_kind = det.form_kind

        final_status, emp_ok, job_id_ok, reason = validate_resolved_form(
            form_url=candidate_url,
            proposed_status=proposed_status,
            expected_company_name=expected_company_name,
            expected_company_domain=expected_company_domain,
            expected_job_id=expected_job_id,
        )
        norm = normalize_job_url(candidate_url).canonical_url or candidate_url
        return ResolvedApplication(
            form_url=candidate_url,
            normalized_form_url=norm,
            provider=provider,
            form_kind=form_kind,
            verification_status=final_status,
            employer_verified=emp_ok,
            job_id_verified=job_id_ok,
            reason=reason,
            http_status=http_status,
        )

    def record_resolution(self, conn: sqlite3.Connection, job_id: str, resolved: ResolvedApplication) -> None:
        """Persist application form verification result and audit trail."""
        now = datetime.now().isoformat()
        prev_row = conn.execute(
            "SELECT application_status FROM canonical_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        prev_status = prev_row[0] if prev_row else ""

        conn.execute(
            """
            INSERT INTO application_forms (
                job_id, form_url, normalized_form_url, provider, form_kind,
                verification_status, employer_verified, job_id_verified, evidence_json, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, normalized_form_url) DO UPDATE SET
                verification_status = excluded.verification_status,
                employer_verified = excluded.employer_verified,
                job_id_verified = excluded.job_id_verified,
                evidence_json = excluded.evidence_json,
                verified_at = excluded.verified_at
            """,
            (
                job_id,
                resolved.form_url,
                resolved.normalized_form_url,
                resolved.provider,
                resolved.form_kind,
                resolved.verification_status,
                int(resolved.employer_verified),
                int(resolved.job_id_verified),
                json.dumps({"reason": resolved.reason, "http_status": resolved.http_status}),
                now,
            ),
        )

        new_job_status = "CLOSED" if resolved.verification_status == "EXPIRED" else "OPEN"
        closed_at_val = now if new_job_status == "CLOSED" else ""
        conn.execute(
            """
            UPDATE canonical_jobs
            SET apply_url = CASE WHEN ? != '' THEN ? ELSE apply_url END,
                application_status = ?,
                job_status = ?,
                verified_at = ?,
                last_verified_at = ?,
                closed_at = CASE WHEN ? = 'CLOSED' AND closed_at = '' THEN ? WHEN ? = 'OPEN' THEN '' ELSE closed_at END,
                updated_at = ?
            WHERE job_id = ?
            """,
            (
                resolved.normalized_form_url,
                resolved.form_url,
                resolved.verification_status,
                new_job_status,
                now,
                now,
                new_job_status,
                closed_at_val,
                new_job_status,
                now,
                job_id,
            ),
        )
        conn.execute(
            """
            INSERT INTO verification_history
                (job_id, target_url, previous_status, new_status, http_status, reason, checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                resolved.form_url,
                prev_status,
                resolved.verification_status,
                resolved.http_status,
                resolved.reason,
                now,
            ),
        )
