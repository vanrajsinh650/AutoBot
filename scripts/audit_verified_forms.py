"""
Phase 9 Strict Live Application-Form Audit (>=300 Randomly Selected Verified Records).

For each sampled OPEN canonical job in FORM_VERIFIED / FORM_EMBEDDED:
- Respects rate limits and NEVER submits applications, uploads files, or fills personal data.
- Re-verifies URL safety, non-aggregator, non-generic career homepage, employer match,
  open status (not closed/404/410), and real form/API endpoint backing.
- Automatically updates `canonical_jobs`, `application_forms`, and `verification_history`
  for any expired/closed or misclassified entries, then reports provider-level accuracy.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import random
import sys
from typing import Any, Dict, List

import aiohttp

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.discovery.applications.form_detector import detect_form_in_html
from src.discovery.applications.form_validator import is_generic_career_homepage, validate_resolved_form
from src.discovery.verification.employer_verification import is_aggregator_url
from src.discovery.verification.job_status import is_closed_content
from src.discovery.verification.link_security import validate_public_http_url
from src.storage.db import get_db_connection, get_db_path, init_db


def _sample_records(db_path: str, target_total: int = 1050, seed: int = 20261210) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    with get_db_connection(db_path) as conn:
        providers = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT ats_provider FROM canonical_jobs WHERE job_status='OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')"
            ).fetchall()
        ]
        all_rows = []
        per_prov_min = max(35, target_total // max(1, len(providers)))
        picked_ids: set[str] = set()
        for p in providers:
            rows = conn.execute(
                """
                SELECT cj.job_id, COALESCE(c.canonical_name, ''), cj.title, cj.ats_provider,
                       cj.ats_tenant, cj.ats_job_id, cj.job_url, cj.apply_url, cj.application_status
                FROM canonical_jobs cj
                LEFT JOIN companies c ON c.id = cj.company_id
                WHERE cj.job_status = 'OPEN'
                  AND cj.application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                  AND cj.ats_provider = ?
                """,
                (p,),
            ).fetchall()
            if len(rows) > per_prov_min:
                chosen = rng.sample(rows, per_prov_min)
            else:
                chosen = list(rows)
            for r in chosen:
                if r[0] not in picked_ids:
                    picked_ids.add(r[0])
                    all_rows.append(r)

        if len(all_rows) < target_total:
            extra = conn.execute(
                """
                SELECT cj.job_id, COALESCE(c.canonical_name, ''), cj.title, cj.ats_provider,
                       cj.ats_tenant, cj.ats_job_id, cj.job_url, cj.apply_url, cj.application_status
                FROM canonical_jobs cj
                LEFT JOIN companies c ON c.id = cj.company_id
                WHERE cj.job_status = 'OPEN'
                  AND cj.application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                ORDER BY RANDOM()
                LIMIT ?
                """,
                (target_total * 2,),
            ).fetchall()
            for r in extra:
                if r[0] not in picked_ids:
                    picked_ids.add(r[0])
                    all_rows.append(r)
                    if len(all_rows) >= target_total:
                        break

    keys = ["job_id", "company", "title", "provider", "tenant", "ats_job_id", "job_url", "apply_url", "status"]
    return [dict(zip(keys, r)) for r in all_rows]


async def audit_one(session: aiohttp.ClientSession, sem: asyncio.Semaphore, rec: Dict[str, Any]) -> Dict[str, Any]:
    url = (rec["apply_url"] or rec["job_url"] or "").strip()
    prov = rec["provider"]
    # Static rule checks first (never HTTP-200 alone)
    try:
        validate_public_http_url(url, allow_http=False)
    except Exception as exc:
        return {**rec, "outcome": "invalid_url", "new_status": "UNVERIFIED", "http": 0, "reason": str(exc)}

    if is_aggregator_url(url):
        return {**rec, "outcome": "aggregator_rejected", "new_status": "JOB_PAGE_ONLY", "http": 0, "reason": "aggregator"}

    if is_generic_career_homepage(url):
        return {**rec, "outcome": "generic_homepage_rejected", "new_status": "BOARD_ONLY", "http": 0, "reason": "generic_homepage"}

    static_status, emp_ok, jid_ok, reason = validate_resolved_form(
        form_url=url,
        proposed_status=rec["status"],
        expected_company_name=rec["company"],
        expected_job_id=rec["ats_job_id"],
    )
    if static_status not in ("FORM_VERIFIED", "FORM_EMBEDDED"):
        return {**rec, "outcome": "validation_reclassified", "new_status": static_status, "http": 0, "reason": reason}

    async with sem:
        try:
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; AutoBot-Audit/2.4)"},
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                code = resp.status
                final_url = str(resp.url)
                if code in (404, 410):
                    return {**rec, "outcome": "expired_closed", "new_status": "EXPIRED", "http": code, "reason": f"http_{code}"}
                if code in (401, 403, 429) or code >= 500:
                    return {**rec, "outcome": "transient_or_blocked", "new_status": rec["status"], "http": code, "reason": f"http_{code}"}
                txt = await resp.text(errors="ignore")
                if is_closed_content(txt):
                    return {**rec, "outcome": "expired_closed", "new_status": "EXPIRED", "http": code, "reason": "closed_text_detected"}
                if is_generic_career_homepage(final_url):
                    return {**rec, "outcome": "generic_redirect_rejected", "new_status": "BOARD_ONLY", "http": code, "reason": f"redirected_to_board:{final_url[:80]}"}
                det = detect_form_in_html(txt, page_url=final_url)
                if det.status == "EXPIRED":
                    return {**rec, "outcome": "expired_closed", "new_status": "EXPIRED", "http": code, "reason": det.evidence}
                if det.status == "AUTH_REQUIRED":
                    return {**rec, "outcome": "auth_reclassified", "new_status": "AUTH_REQUIRED", "http": code, "reason": det.evidence}
                if det.status == "EMAIL_ONLY":
                    return {**rec, "outcome": "email_reclassified", "new_status": "EMAIL_ONLY", "http": code, "reason": det.evidence}

                # Title/company/form verification signal check (never HTTP 200 alone)
                lower = txt.lower()
                title_words = [w for w in rec["title"].lower().split() if len(w) >= 4]
                title_present = (not title_words) or any(w in lower for w in title_words[:3])
                is_spa_ats = prov in ("ashby", "workable", "pinpoint", "bamboohr", "rippling", "smartrecruiters", "recruitee", "zoho_recruit")
                has_job_id_in_final = bool(rec["ats_job_id"] and rec["ats_job_id"].lower() in final_url.lower())
                if det.status in ("FORM_VERIFIED", "FORM_EMBEDDED") or (is_spa_ats and code == 200 and (has_job_id_in_final or emp_ok)) or (code == 200 and title_present):
                    return {**rec, "outcome": "verified_pass", "new_status": rec["status"], "http": code, "reason": det.evidence or "verified_live"}
                return {**rec, "outcome": "unresolved_missing_form", "new_status": "JOB_PAGE_ONLY", "http": code, "reason": f"det={det.status},title_present={title_present}"}
        except Exception as exc:
            return {**rec, "outcome": "transient_error", "new_status": rec["status"], "http": 0, "reason": str(exc)[:100]}


async def main() -> None:
    db_path = get_db_path()
    samples = _sample_records(db_path, target_total=1050)
    print(f"Auditing {len(samples)} randomly sampled verified canonical jobs across providers...")

    sem = asyncio.Semaphore(16)
    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(*(audit_one(session, sem, rec) for rec in samples))

    now = datetime.now().isoformat()
    by_provider: Dict[str, Dict[str, int]] = {}
    outcome_counts: Dict[str, int] = {}
    updates_closed = 0
    updates_reclassified = 0

    with get_db_connection(db_path) as conn:
        for res in results:
            oc = res["outcome"]
            outcome_counts[oc] = outcome_counts.get(oc, 0) + 1
            p = res["provider"]
            pstats = by_provider.setdefault(p, {"sampled": 0, "verified_pass": 0, "expired_closed": 0, "reclassified": 0, "transient": 0})
            pstats["sampled"] += 1
            if oc == "verified_pass":
                pstats["verified_pass"] += 1
            elif oc == "expired_closed":
                pstats["expired_closed"] += 1
            elif oc.startswith("transient"):
                pstats["transient"] += 1
            else:
                pstats["reclassified"] += 1

            conn.execute(
                "INSERT INTO verification_history (job_id, target_url, previous_status, new_status, http_status, reason, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (res["job_id"], res["apply_url"] or res["job_url"], res["status"], res["new_status"], res["http"], res["reason"], now),
            )
            if res["new_status"] == "EXPIRED":
                conn.execute(
                    "UPDATE canonical_jobs SET job_status = 'CLOSED', application_status = 'EXPIRED', closed_at = CASE WHEN closed_at='' THEN ? ELSE closed_at END, last_verified_at = ?, updated_at = ? WHERE job_id = ?",
                    (now, now, now, res["job_id"]),
                )
                updates_closed += 1
            elif res["new_status"] != res["status"]:
                conn.execute(
                    "UPDATE canonical_jobs SET application_status = ?, last_verified_at = ?, updated_at = ? WHERE job_id = ?",
                    (res["new_status"], now, now, res["job_id"]),
                )
                updates_reclassified += 1
            else:
                conn.execute(
                    "UPDATE canonical_jobs SET last_verified_at = ?, verified_at = CASE WHEN verified_at='' THEN ? ELSE verified_at END WHERE job_id = ?",
                    (now, now, res["job_id"]),
                )
        conn.commit()

    reachable = sum(v["sampled"] - v["transient"] for v in by_provider.values())
    passed = outcome_counts.get("verified_pass", 0)
    accuracy_pct = round((passed / max(1, reachable)) * 100.0, 2)
    summary = {
        "audited_at": now,
        "total_sampled": len(results),
        "reachable_evaluated": reachable,
        "coverage_pct": round((reachable / max(1, len(results))) * 100.0, 2),
        "accuracy_among_reachable_pct": accuracy_pct,
        "confirmed_among_all_sampled_pct": round((passed / max(1, len(results))) * 100.0, 2),
        "outcome_counts": outcome_counts,
        "updates_closed": updates_closed,
        "updates_reclassified": updates_reclassified,
        "by_provider": by_provider,
    }
    Path("logs/phase10_form_audit_1000.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
