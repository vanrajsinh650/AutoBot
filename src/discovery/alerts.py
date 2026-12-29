"""
Phase 9 Deduplicated Job Alerts & Notifications Engine.
Prioritizes fresh matching canonical vacancies and enforces `UNIQUE(alert_id, canonical_job_id)`
so the same canonical job never produces duplicate notifications.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Any, Dict, List, Optional
import uuid

from src.storage.db import get_db_connection, get_db_path, init_db


def create_job_alert(
    *,
    name: str,
    keywords: str = "",
    country: str = "",
    ats_provider: str = "",
    visa_sponsorship: str = "",
    international_eligible: str = "",
    workplace_type: str = "",
    max_age_hours: int = 168,
    user_id: int = 1,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    dbp = db_path or get_db_path()
    init_db(dbp)
    alert_id = str(uuid.uuid4())
    now = datetime.now().isoformat()
    with get_db_connection(dbp) as conn:
        conn.execute(
            """
            INSERT INTO job_alerts (
                id, user_id, name, keywords, country, ats_provider,
                visa_sponsorship, international_eligible, workplace_type,
                max_age_hours, active, last_checked_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?)
            """,
            (
                alert_id,
                user_id,
                (name or keywords or "Custom Alert").strip(),
                keywords.strip(),
                country.strip(),
                ats_provider.strip().lower(),
                visa_sponsorship.strip().lower(),
                international_eligible.strip().lower(),
                workplace_type.strip().lower(),
                max(1, min(720, int(max_age_hours or 168))),
                now,
            ),
        )
        new_notifs = evaluate_alerts(conn, alert_id=alert_id, user_id=user_id)
        conn.commit()
    return {"id": alert_id, "name": name or keywords, "notifications_generated": new_notifs}


def evaluate_alerts(
    conn: sqlite3.Connection, *, alert_id: Optional[str] = None, user_id: int | None = None
) -> int:
    """Evaluate active job alerts against verified OPEN fresh jobs without creating duplicates."""
    now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
    now_iso = now_dt.isoformat(timespec="seconds")
    query = """
        SELECT id, keywords, country, ats_provider, visa_sponsorship, international_eligible,
               workplace_type, max_age_hours FROM job_alerts WHERE active = 1
    """
    filters: list[Any] = []
    if alert_id:
        query += " AND id = ?"
        filters.append(alert_id)
    if user_id is not None:
        query += " AND user_id = ?"
        filters.append(user_id)
    alerts = conn.execute(query, filters).fetchall()

    inserted_total = 0
    for aid, kw, country, prov, visa, intl, wt, max_age_h in alerts:
        cutoff = (now_dt - timedelta(hours=int(max_age_h or 168))).isoformat(timespec="seconds")
        where = [
            "cj.job_status = 'OPEN'",
            "cj.application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')",
            "((cj.posted_at != '' AND cj.posted_at >= ?) OR (cj.posted_at = '' AND COALESCE(NULLIF(cj.first_seen_at, ''), cj.discovered_at) >= ?))",
        ]
        params: list[Any] = [cutoff, cutoff]
        if kw:
            terms = [t.strip().lower() for t in kw.split(",") if t.strip()]
            if terms:
                kw_conds = []
                for t in terms:
                    kw_conds.append("(LOWER(cj.title) LIKE ? OR LOWER(cj.description) LIKE ?)")
                    params.extend([f"%{t}%", f"%{t}%"])
                where.append("(" + " OR ".join(kw_conds) + ")")
        if country:
            where.append("LOWER(cj.country) LIKE ?")
            params.append(f"%{country.lower()}%")
        if prov:
            where.append("LOWER(cj.ats_provider) = ?")
            params.append(prov.lower())
        if visa:
            where.append("LOWER(cj.visa_sponsorship) = ?")
            params.append(visa.lower())
        if intl:
            where.append("LOWER(cj.international_eligible) = ?")
            params.append(intl.lower())
        if wt:
            where.append("LOWER(cj.workplace_type) = ?")
            params.append(wt.lower())

        matches = conn.execute(
            f"""
            SELECT cj.job_id, cj.title, COALESCE(c.canonical_name, ''), cj.apply_url, cj.posted_at
            FROM canonical_jobs cj
            LEFT JOIN companies c ON c.id = cj.company_id
            WHERE {' AND '.join(where)}
            ORDER BY CASE WHEN cj.posted_at != '' THEN 0 ELSE 1 END, cj.posted_at DESC, cj.first_seen_at DESC
            LIMIT 50
            """,
            tuple(params),
        ).fetchall()

        for jid, title, comp, apply_u, posted in matches:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO alert_notifications (
                    alert_id, canonical_job_id, title, company_name, apply_url, posted_at, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'unread', ?)
                """,
                (aid, jid, title, comp, apply_u, posted, now_iso),
            )
            inserted_total += cur.rowcount

        conn.execute("UPDATE job_alerts SET last_checked_at = ? WHERE id = ?", (now_iso, aid))
    return inserted_total


def list_alerts_and_notifications(
    db_path: Optional[str] = None, limit: int = 50, *, user_id: int = 1
) -> Dict[str, Any]:
    dbp = db_path or get_db_path()
    init_db(dbp)
    with get_db_connection(dbp) as conn:
        alerts = [
            {
                "id": r[0], "name": r[1], "keywords": r[2], "country": r[3],
                "ats_provider": r[4], "visa_sponsorship": r[5], "international_eligible": r[6],
                "workplace_type": r[7], "max_age_hours": r[8], "active": bool(r[9]),
                "last_checked_at": r[10], "created_at": r[11],
            }
            for r in conn.execute(
                "SELECT id, name, keywords, country, ats_provider, visa_sponsorship, international_eligible, workplace_type, max_age_hours, active, last_checked_at, created_at FROM job_alerts WHERE user_id = ? ORDER BY created_at DESC LIMIT 50",
                (user_id,),
            ).fetchall()
        ]
        notifs = [
            {
                "id": r[0], "alert_id": r[1], "canonical_job_id": r[2], "title": r[3],
                "company": r[4], "apply_url": r[5], "posted_at": r[6], "status": r[7], "created_at": r[8],
            }
            for r in conn.execute(
                "SELECT id, alert_id, canonical_job_id, title, company_name, apply_url, posted_at, status, created_at FROM alert_notifications "
                "WHERE alert_id IN (SELECT id FROM job_alerts WHERE user_id = ?) ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        ]
        unread = conn.execute(
            "SELECT COUNT(*) FROM alert_notifications WHERE status = 'unread' "
            "AND alert_id IN (SELECT id FROM job_alerts WHERE user_id = ?)", (user_id,)
        ).fetchone()[0]
    return {"alerts": alerts, "notifications": notifs, "unread_count": unread}
