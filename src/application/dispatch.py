"""Fenced claim and transmission journal for the reviewed queue only."""

import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from src.storage.db import get_db_connection
from src.storage.pg_compat import acquire_user_tx_lock

VERSION = "reviewed/2"


def digest(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def transport_enabled():
    return os.getenv("AUTOBOT_LIVE_SEND") == "1"


def window(zone, now=None):
    here = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(zone))
    start = here.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


def policy(db, uid):
    row = db.execute("select * from dispatch_policy where user_id=?", (uid,)).fetchone()
    if not row:
        return {
            "zone": "Asia/Kolkata",
            "goal": 150,
            "cap": 0,
            "paused": 0,
            "fixture": 0,
            "window_hours": None,
            "application_mode": "manual",
            "auto_scope": "{}",
            "authorized_at": None,
            "scope_revision": "",
            "onboarding_completed": 0,
        }
    d = dict(row)
    d.setdefault("application_mode", "manual")
    d.setdefault("auto_scope", "{}")
    d.setdefault("authorized_at", None)
    d.setdefault("scope_revision", "")
    d.setdefault("onboarding_completed", 0)
    return d


def scope_matches(conf: dict[str, Any], job: dict[str, Any]) -> tuple[bool, str]:
    """Verify a candidate's authorized Automatic mode scope matches the job & resume version."""
    if conf.get("application_mode") != "automatic" or not conf.get("authorized_at"):
        return False, "Automatic mode is not authorized."
    try:
        raw_scope = json.loads(conf.get("auto_scope") or "{}")
    except (ValueError, TypeError):
        raw_scope = {}
    if not isinstance(raw_scope, dict):
        return True, ""
    pinned_ver = raw_scope.get("resume_version")
    if pinned_ver is not None and str(pinned_ver).strip():
        try:
            if int(job.get("version") or 0) != int(pinned_ver):
                return False, "Active resume version changed after authorization."
        except (ValueError, TypeError):
            pass
    providers = [str(p).strip().casefold() for p in (raw_scope.get("providers") or []) if str(p).strip()]
    if providers:
        prov = str(job.get("ats_provider") or "").strip().casefold()
        if prov not in providers:
            return False, f"Provider '{prov}' is outside authorized Automatic scope."
    title = str(job.get("title") or "").casefold()
    if raw_scope.get("entry_only"):
        if re.search(
            r"\b(?:senior|sr\.?|staff|principal|princ|lead|manager|director|architect|vp|head of|founding|iii|iv|ii|l3|nurse|recruiter|recruitment|talent acquisition|counsel|physician|doctor|medicine|sales|accountant|designer|estimator|finance|regulatory|marketing|hr|people|legal|bioinformatics|aerospace|quantum|cad|mechanical|civil|electrical|sap|workday|edi|pharma|creative|social media|public relation|customer|growth|mba|evangelist)\b",
            title,
        ):
            return False, "Senior/non-target role excluded by entry-level Automatic scope."
    roles = [str(r).strip().casefold() for r in (raw_scope.get("roles") or []) if str(r).strip()]
    if roles:
        if not any(r in title or title in r for r in roles):
            return False, "Job title outside authorized Automatic scope."
    min_score = raw_scope.get("min_score")
    if min_score is not None:
        try:
            if float(job.get("score") or 0.0) < float(min_score):
                return False, "Match score below authorized Automatic scope threshold."
        except (ValueError, TypeError):
            pass
    return True, ""


def totals(db, uid, conf):
    start, end = window(conf["zone"])
    used, confirmed = db.execute(
        """select count(*),coalesce(sum(state='submitted' and receipt!=''),0)
        from application_queue where user_id=? and coalesce(sent_at,updated)>=? and coalesce(sent_at,updated)<?
        and (sent_at is not null or state in ('submitted','uncertain','rejected','waiting_email_code','waiting_email'))""",
        (uid, start, end),
    ).fetchone()
    return used, confirmed


def pending_assisted(db, uid, excluding=""):
    """Unexpired assisted plans occupy capacity until confirmed or marked uncertain."""
    return db.execute(
        """SELECT COUNT(*) FROM dispatch_attempts d
           WHERE d.user_id=? AND d.job_key!=? AND d.sent_at=0 AND d.confirmed_at IS NULL
             AND CAST(json_extract(d.snapshot,'$.expires') AS BIGINT)>?
             AND NOT EXISTS (SELECT 1 FROM application_queue q WHERE q.user_id=d.user_id
                             AND q.job_key=d.job_key AND q.state='uncertain')""",
        (uid, excluding, int(time.time())),
    ).fetchone()[0]


def identity(url):
    u = urlsplit(url or "")
    host = u.netloc.lower()
    path = u.path.rstrip("/")
    if host == "boards.greenhouse.io":
        host = "job-boards.greenhouse.io"
    if host.endswith(".greenhouse.io") and path == "/embed/job_app":
        args = parse_qs(u.query)
        path = "/" + args.get("for", [""])[0] + "/jobs/" + args.get("token", [""])[0]
    if host in ("jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com"):
        path = re.sub(r"/(application|apply)$", "", path)
    if host == "jobs.smartrecruiters.com":
        path = re.sub(r"(/\d+)-.*$", r"\1", path)
    return (host + path).casefold()


def job_keys(db, job):
    keys = {identity(job["apply_url"])}
    for r in db.execute(
        "select alias_url from job_aliases where job_id=?", (job["job_id"],)
    ):
        u = urlsplit(r[0])
        if (
            u.hostname
            and u.hostname.endswith((".greenhouse.io", ".lever.co", ".ashbyhq.com"))
            and len(u.path.strip("/").split("/")) >= 2
        ):
            keys.add(identity(r[0]))
    if job["company_id"] and job["requisition_id"]:
        keys.add(f"req:{job['company_id']}:{job['requisition_id']}")
    return keys


def check_unique(db, uid, key, job):
    keys = job_keys(db, job)
    for table, col, url, predicate in (
        ("application_queue", "job_key", "target", "job_key!=?"),
        (
            "applications",
            "job_id",
            "url",
            "status in ('applied','applying','submitted','interview','offer','rejected')",
        ),
    ):
        rows = db.execute(
            f"""select t.{url},c.company_id,c.requisition_id,t.{col} as k
          from {table} t left join canonical_jobs c on c.job_id=substr(t.{col},3) and substr(t.{col},1,2)='c:'
          where t.user_id=? and t.{predicate}""",
            (uid, key) if table == "application_queue" else (uid,),
        )
        for r in rows:
            if identity(r[0]) in keys or f"req:{r[1]}:{r[2]}" in keys:
                raise ValueError("Duplicate job or unresolved application alias.")
    for alias in keys:
        if db.execute(
            "select 1 from dispatch_keys where user_id=? and identity=?", (uid, alias)
        ).fetchone():
            raise ValueError("Duplicate transmission or unresolved receipt.")


def reason(state, detail):
    if state in ("submitted", "uncertain", "rejected"):
        return {"submitted": "confirmed", "rejected": "explicit_rejection"}.get(
            state, state
        )
    if state in ("waiting_email", "waiting_email_code"):
        return "email_verification"
    if state == "review":
        return "missing_answer"
    low = (detail or "").lower()
    for needle, code in (
        ("employer explicitly rejected", "employer_blocked"),
        ("http 403", "employer_blocked"),
        ("http 401", "employer_blocked"),
        ("access denied", "employer_blocked"),
        ("you have been blocked", "employer_blocked"),
        ("bot protection", "employer_blocked"),
        ("429", "rate_limited"),
        ("rate limit", "rate_limited"),
        ("captcha", "captcha"),
        ("interactive human verification", "captcha"),
        ("human verification", "login_or_challenge"),
        ("sign-in", "login"),
        ("email verification", "email_verification"),
        ("expired", "closed"),
        ("closed", "closed"),
        ("duplicate", "duplicate"),
        ("eligibility", "eligibility_unknown"),
        ("redirect", "redirect_mismatch"),
        ("destination", "redirect_mismatch"),
        ("contents did not match", "payload_mismatch"),
        ("failed employer validation", "validation_error"),
        ("validation did not pass", "validation_error"),
        ("invalid field", "validation_error"),
        ("please correct", "validation_error"),
        ("requires an answer", "validation_error"),
        ("no application post", "unsupported_form"),
        ("unsupported headless", "unsupported_form"),
        ("unsupported submission", "unsupported_form"),
        ("different submission method", "unsupported_form"),
        ("custom or multi-step", "unsupported_form"),
        ("hidden fields", "unsupported_widget"),
        ("choices", "unsupported_widget"),
        ("unsupported", "unsupported_form"),
        ("timeout", "timeout_before_send"),
        ("no supported", "unsupported_form"),
        ("ambiguous", "unsupported_widget"),
        ("duplicate form field", "unsupported_widget"),
        ("consent", "consent_needed"),
        ("revoked", "revoked"),
        ("mismatch", "payload_mismatch"),
        ("unavailable", "unsupported_url"),
        ("changed", "dynamic_change"),
        ("additional questions", "dynamic_change"),
        ("unlabeled", "ambiguous_label"),
    ):
        if needle in low:
            return code
    return "policy_restriction" if state == "manual" else state


def event(db, task, state, detail="", elapsed=None, code=None):
    if not task["attempt"]:
        return
    db.execute(
        """insert into attempt_events(user_id,job_key,attempt,provider,stage,reason,elapsed_ms,adapter,evidence)
     values(?,?,?,?,?,?,?,?,?)""",
        (
            task["user_id"],
            task["job_key"],
            task["attempt"],
            task["provider"],
            state,
            code or reason(state, detail),
            elapsed,
            VERSION,
            task["attempt"] if state == "submitted" else None,
        ),
    )


def signature(job, form, answers):
    return digest(
        [
            VERSION,
            job["job_id"],
            job["version"],
            job["file_hash"],
            job["apply_url"],
            job["generation"],
            job["title"],
            job["company"],
            job["location"],
            job["email"],
            job["phone"],
            job["full_name"],
            job["linkedin_url"],
            job["github_url"],
            job["portfolio_url"],
            job["version_name"],
            job["screening_answers"],
            job["eligibility"],
            form,
            answers,
        ]
    )


def approve(db, task, job, form, answers):
    approval = uuid.uuid4().hex
    db.execute(
        """update application_queue set approval=?,expires=unixepoch()+3600,signature=? where id=? and user_id=?""",
        (approval, signature(job, form, answers), task["id"], task["user_id"]),
    )


def check_approval(task, job):
    if (
        not task["approval"]
        or task["expires"] <= time.time()
        or task["signature"] != signature(job, task["form"], task["answers"])
    ):
        raise ValueError(
            "Approval expired, revoked or changed. Review the application again."
        )


def reserve(task):
    """The last synchronous step before releasing the one validated POST."""
    from src.application.reviewed import validate_current

    with get_db_connection() as db:
        db.execute("begin immediate")
        acquire_user_tx_lock(db, task["user_id"])
        row = db.execute(
            """select * from application_queue where id=? and user_id=? and state='sending'
            and lease=? and approval=? and sent_at is null and updated>unixepoch()-600""",
            (task["id"], task["user_id"], task["lease"], task["approval"]),
        ).fetchone()
        if not row or not transport_enabled():
            raise ValueError("Dispatch disabled or consent revoked.")
        uid = row["user_id"]
        job = validate_current(db, row)
        check_approval(row, job)
        from src.storage.object_store import materialize_object

        if row["signature"] != task["signature"]:
            raise ValueError("Resume or approval changed.")
        try:
            with materialize_object(
                local_path=job["file_path"],
                object_key=job.get("object_key", ""),
                expected_sha256=job["file_hash"],
            ):
                pass
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise ValueError("Resume or approval changed.") from exc
        conf = policy(db, uid)
        used, verified = totals(db, uid, conf)
        if db.execute(
            "select 1 from origin_cooldown where origin=? and until_ts>unixepoch()",
            (urlsplit(job["apply_url"]).netloc.lower(),),
        ).fetchone():
            raise ValueError("HTTP 429 cooldown.")
        pending = pending_assisted(db, uid)
        if conf["paused"] or used + pending >= conf["cap"] or verified + pending >= conf["goal"]:
            raise ValueError("Paused or daily limit reached.")
        try:
            form_meta = json.loads(row["form"] or "{}")
        except ValueError:
            form_meta = {}
        if "automatic" in form_meta:
            from src.application.reviewed import auto_preview

            per_job_rev = auto_preview(job, row["job_key"])["revision"]
            if form_meta["automatic"] != per_job_rev:
                if form_meta["automatic"] != conf.get("scope_revision"):
                    raise ValueError("Automatic mode authorization revoked.")
                ok_scope, scope_err = scope_matches(conf, job)
                if not ok_scope:
                    raise ValueError(scope_err)
        for alias in job_keys(db, job):
            db.execute(
                "insert into dispatch_keys values(?,?,?)", (uid, alias, row["attempt"])
            )
        now = int(time.time())
        frozen = {
            k: job[k]
            for k in (
                "job_id",
                "title",
                "company",
                "location",
                "score",
                "version",
                "file_hash",
                "apply_url",
            )
        }
        frozen.update(
            approval=row["approval"],
            expires=row["expires"],
            form=digest(row["form"]),
            answers=digest(row["answers"]),
            signature=row["signature"],
            submission_mode="automatic" if "automatic" in form_meta else "reviewed",
            adapter=VERSION,
        )
        db.execute(
            "insert into dispatch_attempts(attempt,user_id,job_key,snapshot,sent_at) values(?,?,?,?,?)",
            (row["attempt"], uid, row["job_key"], json.dumps(frozen), now),
        )
        db.execute(
            "update application_queue set sent_at=? where id=?", (now, row["id"])
        )
        event(db, row, "transmitted")
    task["sent_at"] = now


def confirm(db, task, proof):
    row = db.execute(
        "select * from dispatch_attempts where attempt=? and user_id=? and job_key=?",
        (task["attempt"], task["user_id"], task["job_key"]),
    ).fetchone()
    if not row or not proof:
        raise ValueError("No matching transmission.")
    job = json.loads(row["snapshot"])
    if job["approval"] != task["approval"]:
        raise ValueError("Invalid receipt context.")
    apply_type = job.get("submission_mode") or "reviewed"
    if apply_type not in ("automatic", "assisted", "reviewed"):
        apply_type = "reviewed"
    db.execute(
        """insert into applications(user_id,job_id,job_title,company,location,apply_type,
       match_score,status,url,applied_at,proof_screenshot,notes)
       values(?,?,?,?,?,?,?,'submitted',?,datetime(?,'unixepoch'),'',?)
       on conflict(user_id,job_id) do update set apply_type=excluded.apply_type,status='submitted',url=excluded.url,
       applied_at=excluded.applied_at,proof_screenshot='',notes=excluded.notes""",
        (
            task["user_id"],
            task["job_key"],
            job["title"],
            job["company"],
            job["location"],
            apply_type,
            job["score"] / 100,
            job["apply_url"],
            row["sent_at"],
            proof,
        ),
    )
    db.execute(
        "update dispatch_attempts set confirmed_at=unixepoch(),proof_hash=? where attempt=? and confirmed_at is null",
        (digest(proof), task["attempt"]),
    )


def reconcile_journals(db, user_id: int | None = None) -> dict[str, int]:
    """
    Reconcile historical attempt-ID discrepancies between application_queue,
    dispatch_attempts, and applications without altering uncertain locks or receipts.
    """
    where_uid = "AND q.user_id = ?" if user_id is not None else ""
    params = (user_id,) if user_id is not None else ()
    rows = db.execute(
        f"""
        SELECT q.id AS queue_id, q.user_id, q.job_key, q.attempt AS queue_attempt,
               d.attempt AS journal_attempt, d.confirmed_at, d.sent_at
        FROM application_queue q
        JOIN dispatch_attempts d ON d.user_id = q.user_id AND d.job_key = q.job_key
        WHERE q.state = 'submitted'
          AND coalesce(q.receipt, '') != ''
          AND d.confirmed_at IS NOT NULL
          AND coalesce(q.attempt, '') != d.attempt
          {where_uid}
        """,
        params,
    ).fetchall()
    fixed_attempts = 0
    for r in rows:
        db.execute(
            "UPDATE application_queue SET attempt = ? WHERE id = ? AND user_id = ? AND state = 'submitted'",
            (r["journal_attempt"], r["queue_id"], r["user_id"]),
        )
        fixed_attempts += 1
    return {"reconciled_queue_attempts": fixed_attempts}
