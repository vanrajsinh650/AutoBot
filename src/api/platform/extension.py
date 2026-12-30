"""Browser-Assisted Chrome Extension API routes (`/api/v1/extension/*`)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import time
import uuid
from urllib.parse import urlsplit

from aiohttp import web

from src.api.shared import get_current_user_id
from src.application import dispatch, questions, reviewed
from src.application.autofill_policy import verified_contact_answer
from src.application.preflight import contact, phone_pair
from src.application.providers import ADAPTERS
from src.application.question_engine import resolve_form_fields
from src.application.screening import screening_key
from src.application.validation import pass_a_expected_values
from src.storage.auth import create_session
from src.storage.db import get_candidate_profile, get_db_connection, get_profile_facts
from src.storage.object_store import materialize_object
from src.storage.pg_compat import acquire_user_tx_lock
from src.web.protection import local_request

_TOKEN_TTL_SECONDS = 3600


def _signing_secret() -> bytes:
    secret = (
        os.getenv("AUTOBOT_EXTENSION_SECRET")
        or os.getenv("AUTOBOT_SERVICE_TOKEN")
        or os.getenv("SECRET_KEY")
        or ""
    ).strip()
    if not secret:
        in_prod = (
            os.getenv("AUTOBOT_ENV", "").strip().lower() == "production"
            or os.getenv("AUTOBOT_STRICT_AUTH") == "1"
        )
        if in_prod and not os.getenv("PYTEST_CURRENT_TEST"):
            raise RuntimeError("Extension signing secret must be configured in production.")
        secret = os.getenv("AUTOBOT_DB_PATH") or "autobot-local-extension-signing-key"
    return hashlib.sha256(secret.encode("utf-8")).digest()


def _sign_attempt(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_signing_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_attempt(token: str, expected_uid: int) -> dict:
    if not isinstance(token, str) or "." not in token:
        raise ValueError("Invalid attempt token.")
    b64, sig = token.split(".", 1)
    expected_sig = hmac.new(_signing_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ValueError("Invalid attempt token signature.")
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except (ValueError, TypeError) as exc:
        raise ValueError("Malformed attempt token.") from exc
    if int(payload.get("uid") or 0) != expected_uid:
        raise ValueError("Attempt token belongs to a different candidate.")
    if int(payload.get("exp") or 0) < int(time.time()):
        raise ValueError("Attempt token expired. Re-inspect the form before syncing.")
    return payload


def _detect_provider(url: str) -> str | None:
    for provider in reviewed.ROUTES:
        if reviewed.application_url(provider, url):
            return provider
    return None


def _active_resume(db, uid: int) -> dict | None:
    row = db.execute(
        """SELECT id, id AS version_number, version_name AS file_name, file_path, file_hash, object_key
           FROM resume_versions
           WHERE user_id=? AND is_active=1
           ORDER BY id DESC LIMIT 1""",
        (uid,),
    ).fetchone()
    return dict(row) if row else None


def _resolve_job_for_url(db, uid: int, clean_url: str, provider: str, requested_key: str | None) -> dict:
    ident = dispatch.identity(clean_url)
    row = None
    if requested_key and requested_key.startswith("c:"):
        row = db.execute(
            """SELECT c.*, coalesce(co.canonical_name, c.ats_tenant) AS company,
                      coalesce(m.score, 0.0) AS score, coalesce(m.eligibility, 'unknown') AS eligibility,
                      coalesce(m.generation, 'extension') AS generation
               FROM canonical_jobs c
               LEFT JOIN companies co ON co.id=c.company_id
               LEFT JOIN job_matches m ON m.job_key='c:'||c.job_id AND m.user_id=?
               WHERE c.job_id=? LIMIT 1""",
            (uid, requested_key[2:]),
        ).fetchone()
    if not row:
        u = urlsplit(clean_url)
        parts = [p for p in u.path.strip("/").split("/") if p]
        tenant = (u.hostname or "").split(".")[0] if provider in ("pinpoint", "personio", "teamtailor", "breezy", "bamboohr", "jazzhr", "recruitee") else (parts[0] if parts else "")
        posting = parts[2] if provider in ("greenhouse", "workable", "pinpoint") and len(parts) >= 3 else (parts[1] if len(parts) >= 2 else "")
        rows = db.execute(
            """SELECT c.*, coalesce(co.canonical_name, c.ats_tenant) AS company,
                      coalesce(m.score, 0.0) AS score, coalesce(m.eligibility, 'unknown') AS eligibility,
                      coalesce(m.generation, 'extension') AS generation
               FROM canonical_jobs c
               LEFT JOIN companies co ON co.id=c.company_id
               LEFT JOIN job_matches m ON m.job_key='c:'||c.job_id AND m.user_id=?
               WHERE c.ats_provider=? AND (lower(c.ats_tenant)=lower(?) OR c.ats_job_id=?)
               ORDER BY CASE WHEN c.ats_job_id=? THEN 0 ELSE 1 END, c.updated_at DESC LIMIT 25""",
            (uid, provider, tenant, posting, posting),
        ).fetchall()
        for cand in rows:
            if dispatch.identity(ADAPTERS[provider].inspect_url(cand["apply_url"])) == ident:
                row = cand
                break
    if row:
        d = dict(row)
        d["job_key"] = f"c:{d['job_id']}"
        d["apply_url"] = ADAPTERS[provider].inspect_url(d["apply_url"])
        return d
    u = urlsplit(clean_url)
    parts = [p for p in u.path.strip("/").split("/") if p]
    tenant = (u.hostname or "").split(".")[0] if provider in ("pinpoint", "personio", "teamtailor", "breezy", "bamboohr", "jazzhr", "recruitee") else (parts[0] if parts else u.netloc)
    posting = parts[2] if provider in ("greenhouse", "workable", "pinpoint") and len(parts) >= 3 else (parts[1] if len(parts) >= 2 else uuid.uuid4().hex[:12])
    return {
        "job_id": f"ext:{ident}",
        "job_key": f"ext:{hashlib.sha256(ident.encode()).hexdigest()[:16]}",
        "title": f"{tenant} opening",
        "company": tenant,
        "location": "",
        "country": "",
        "ats_provider": provider,
        "ats_tenant": tenant,
        "ats_job_id": posting,
        "company_id": "",
        "requisition_id": "",
        "apply_url": clean_url,
        "job_status": "OPEN",
        "score": 0.0,
        "eligibility": "eligible",
        "generation": "extension",
    }


async def extension_session_handler(request: web.Request) -> web.Response:
    """Issue a short-lived Bearer token for the local extension when authenticated."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    if os.getenv("AUTOBOT_STRICT_AUTH") != "0" and not local_request(request):
        return web.json_response({"error": "Use /api/v1/auth/login for remote extension sign-in."}, status=403)
    email = request.get("user_email") or "local@autobot"
    token = await asyncio.to_thread(create_session, uid, email)
    return web.json_response({"authenticated": True, "user_id": uid, "email": email, "token": token})


async def extension_jobs_handler(request: web.Request) -> web.Response:
    """Return top open verified eligible jobs suitable for browser-assisted completion."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    with get_db_connection() as db:
        conf = dispatch.policy(db, uid)
        used, confirmed = dispatch.totals(db, uid, conf)
        rows = db.execute(
            """
            SELECT c.job_id, c.title, coalesce(co.canonical_name, c.ats_tenant) AS company,
                   c.location, c.country, c.ats_provider, c.apply_url, c.posted_at,
                   m.score, m.eligibility, q.state AS queue_state, q.reason AS queue_reason
            FROM job_matches m
            JOIN canonical_jobs c ON c.job_id=substr(m.job_key,3) AND m.revision=c.updated_at
            LEFT JOIN companies co ON co.id=c.company_id
            LEFT JOIN application_queue q ON q.user_id=m.user_id AND q.job_key=m.job_key
            LEFT JOIN job_preferences pref ON pref.user_id=m.user_id
            WHERE m.user_id=? AND m.job_key LIKE 'c:%'
              AND c.job_status='OPEN' AND m.eligibility='eligible'
              AND m.score>=coalesce(pref.min_fit_threshold, 45.0)
              AND NOT EXISTS (
                  SELECT 1 FROM applications a
                  WHERE a.user_id=m.user_id AND a.job_id=m.job_key
                    AND a.status IN ('applied','applying','submitted','interview','offer','rejected')
              )
              AND coalesce(q.state,'') NOT IN ('submitted','uncertain','rejected','cancelled')
            ORDER BY (q.state='manual') DESC, (q.state='review') DESC, m.score DESC, c.posted_at DESC
            LIMIT 40
            """,
            (uid,),
        ).fetchall()
    jobs = []
    for r in rows:
        prov = r["ats_provider"]
        adapter = ADAPTERS.get(prov)
        target_url = adapter.inspect_url(r["apply_url"]) if adapter else r["apply_url"]
        if not reviewed.application_url(prov, target_url):
            continue
        jobs.append(
            {
                "job_key": f"c:{r['job_id']}",
                "title": r["title"],
                "company": r["company"],
                "location": r["location"],
                "country": r["country"],
                "provider": prov,
                "apply_url": target_url,
                "match_score": round(float(r["score"] or 0.0), 1),
                "queue_state": r["queue_state"] or "eligible",
                "queue_reason": r["queue_reason"] or "",
            }
        )
    return web.json_response(
        {
            "jobs": jobs[:25],
            "limits": {"cap": conf["cap"], "goal": conf["goal"], "used": used, "confirmed": confirmed},
        }
    )


async def extension_prepare_handler(request: web.Request) -> web.Response:
    """Validate destination/uniqueness and compute verified answers + missing prompts for the live tab."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    raw_url = str((body or {}).get("url") or "").strip()
    provider = _detect_provider(raw_url)
    if not provider:
        return web.json_response({"error": "Unsupported or non-ATS employer URL."}, status=400)
    clean_url = reviewed.application_url(provider, raw_url) or raw_url
    raw_fields = (body or {}).get("fields")
    if not isinstance(raw_fields, list) or not raw_fields:
        return web.json_response({"error": "No inspectable form fields were supplied."}, status=400)

    with get_db_connection() as db:
        resume = _active_resume(db, uid)
        if not resume:
            return web.json_response({"error": "Upload an active resume before filling applications."}, status=400)
        profile = get_candidate_profile(uid) or {}
        facts = get_profile_facts(uid)
        prefs_row = db.execute("SELECT screening_answers FROM job_preferences WHERE user_id=?", (uid,)).fetchone()
        pref_answers = json.loads(prefs_row[0] or "{}") if prefs_row else {}
        memory_rows = questions._memory_map(db, uid)
        conf = dispatch.policy(db, uid)
        used, confirmed = dispatch.totals(db, uid, conf)
        job = _resolve_job_for_url(db, uid, clean_url, provider, (body or {}).get("job_key"))
        if dispatch.identity(job["apply_url"]) != dispatch.identity(clean_url):
            return web.json_response({"error": "The selected job and tab differ."}, status=409)
        if job.get("application_status") != "FORM_VERIFIED" or job.get("eligibility") != "eligible":
            return web.json_response({"error": "An eligible verified match is required."}, status=409)
        if str(job.get("job_status") or "OPEN").upper() != "OPEN":
            return web.json_response({"error": "Vacancy is closed or expired."}, status=409)
        job.update(
            version=resume["version_number"],
            version_name=resume["file_name"],
            file_path=resume["file_path"],
            file_hash=resume["file_hash"],
            object_key=resume.get("object_key") or "",
            full_name=profile.get("full_name") or "",
            email=profile.get("email") or "",
            phone=profile.get("phone") or "",
            linkedin_url=profile.get("linkedin_url") or "",
            github_url=profile.get("github_url") or "",
            portfolio_url=profile.get("portfolio_url") or "",
            screening_answers=json.dumps(pref_answers),
        )
        try:
            ADAPTERS[provider].validate({**job, "apply_url": clean_url})
            dispatch.check_unique(db, uid, job["job_key"], job)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)

    fields = []
    candidate = contact(job)
    for idx, rf in enumerate(raw_fields):
        kind = str(rf.get("type") or "text")
        label = ADAPTERS[provider].normalize(str(rf.get("label") or ""))
        name = str(rf.get("name") or "")
        rf_id = str(rf.get("id") or "")
        options = [str(o) for o in (rf.get("options") or [])]
        val = ""
        if kind == "combobox" and (rf_id == "candidate-location" or re.fullmatch(r"Location \(City\)\s*\*?", label, re.IGNORECASE)):
            kind = "city"
        if kind == "omit-file" or (
            kind == "file"
            and not rf.get("required")
            and (
                re.fullmatch(r"cover letter[ :]*", label, re.IGNORECASE)
                or "cover_letter" in name.lower()
                or "cover_letter" in rf_id.lower()
            )
        ):
            kind = "omit-file"
        elif kind == "file" and (
            re.fullmatch(r"(?:upload (?:your )?)?(?:resume|résumé|cv|resume/cv)[ *:]*", label, re.IGNORECASE)
            or "resume" in name.lower()
            or "resume" in rf_id.lower()
            or name.lower() == "application_form[application][cv]"
        ):
            val = resume["file_name"]
        elif kind == "city":
            val = str(pref_answers.get("current_city") or profile.get("location") or "")
        elif kind in ("text", "tel", "email", "url", "textarea", "number", "date", "select-one"):
            val = verified_contact_answer(label, candidate, field_type=kind)
        fields.append(
            {
                "index": idx,
                "name": name,
                "id": str(rf.get("id") or ""),
                "label": label,
                "type": kind,
                "required": bool(rf.get("required")),
                "options": options,
                "value": val,
                "constraints": rf.get("constraints"),
            }
        )

    pair = phone_pair(fields, candidate.get("phone"))
    if pair:
        i, option, number = pair
        fields[i]["value"] = option
        fields[i + 1]["value"] = number

    def answer_scope(user_id, field, location, company, country):
        return questions.scope(user_id, field, location, company, country) or dispatch.digest(
            [user_id, job["job_key"], questions.clean(field["label"]), field["type"],
             field.get("constraints"), sorted(questions.clean(o) for o in field.get("options", []))]
        )

    resolved = resolve_form_fields(
        fields,
        uid=uid,
        profile=profile,
        facts=facts,
        memory_rows=memory_rows,
        preferences_answers=pref_answers,
        scope_fn=answer_scope,
        suggest_fn=reviewed.suggest_screening_answers,
        location=job.get("location") or "",
        company=job.get("company") or "",
        country=job.get("country") or "",
        allow_groq=False,
    )
    answers = [str(f.get("value") or "") for f in fields]
    pass_a = pass_a_expected_values(job, fields, answers, authorized=True)
    missing = [
        {
            "index": f["index"],
            "name": f["name"],
            "label": f["label"],
            "type": f["type"],
            "options": f.get("options") or [],
            "scope": f.get("scope") or answer_scope(uid, f, job.get("location"), job.get("company"), job.get("country")),
            "suggested_answer": f.get("suggested_answer") or f.get("value") or "",
            "reason": f.get("resolution_reason") or "Required employer field needs candidate answer.",
        }
        for f in fields
        if f.get("required") and not str(f.get("value") or "").strip()
    ]
    attempt = uuid.uuid4().hex
    now = int(time.time())
    snapshot = {
        "job_id": job["job_id"],
        "ats_job_id": job.get("ats_job_id") or "",
        "title": job["title"],
        "company": job["company"],
        "location": job["location"],
        "score": float(job.get("score") or 0.0),
        "version": resume["version_number"],
        "file_hash": resume["file_hash"],
        "apply_url": clean_url,
        "provider": provider,
        "generation": job["generation"],
        "submission_mode": "assisted",
        "expires": now + _TOKEN_TTL_SECONDS,
        "pass_a_passed": bool(pass_a.passed),
    }
    with get_db_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        acquire_user_tx_lock(db, uid)
        conf_now = dispatch.policy(db, uid)
        pending = dispatch.pending_assisted(db, uid, excluding=job["job_key"])
        used_now, verified_now = dispatch.totals(db, uid, conf_now)
        if conf_now["paused"]:
            return web.json_response({"error": "Application engine is paused."}, status=409)
        if used_now + pending >= conf_now["cap"] or verified_now + pending >= conf_now["goal"]:
            return web.json_response({"error": "Daily application limit reached or cap is 0."}, status=409)
        locked = db.execute(
            "SELECT state, sent_at FROM application_queue WHERE user_id=? AND job_key=?",
            (uid, job["job_key"]),
        ).fetchone()
        if locked and (locked["sent_at"] is not None or locked["state"] in (
            "uncertain", "submitted", "rejected", "sending", "filling", "waiting_email", "waiting_email_code",
        )):
            return web.json_response({"error": "An existing application requires reconciliation."}, status=409)
        existing_sent = db.execute(
            "SELECT confirmed_at, sent_at FROM dispatch_attempts WHERE user_id=? AND job_key=?",
            (uid, job["job_key"]),
        ).fetchone()
        if existing_sent and (existing_sent["confirmed_at"] or existing_sent["sent_at"]):
            return web.json_response({"error": "Duplicate job or unresolved application alias."}, status=409)
        db.execute(
            """INSERT INTO dispatch_attempts(attempt, user_id, job_key, snapshot, sent_at, confirmed_at, proof_hash)
               VALUES(?,?,?,?,0,NULL,NULL)
               ON CONFLICT(user_id, job_key) DO UPDATE SET
                 attempt=CASE WHEN dispatch_attempts.confirmed_at IS NULL THEN excluded.attempt ELSE dispatch_attempts.attempt END,
                 snapshot=CASE WHEN dispatch_attempts.confirmed_at IS NULL THEN excluded.snapshot ELSE dispatch_attempts.snapshot END""",
            (attempt, uid, job["job_key"], json.dumps(snapshot)),
        )
        db.commit()

    attempt_token = _sign_attempt(
        {
            "uid": uid,
            "attempt": attempt,
            "job_key": job["job_key"],
            "job_id": job["job_id"],
            "provider": provider,
            "title": job["title"],
            "company": job["company"],
            "location": job["location"],
            "apply_url": clean_url,
            "file_hash": resume["file_hash"],
            "version": resume["version_number"],
            "generation": job["generation"],
            "score": float(job.get("score") or 0.0),
            "exp": now + _TOKEN_TTL_SECONDS,
        }
    )
    return web.json_response(
        {
            "attempt_token": attempt_token,
            "job_key": job["job_key"],
            "provider": provider,
            "title": job["title"],
            "company": job["company"],
            "location": job["location"],
            "expected_url": clean_url,
            "resume": {
                "filename": resume["file_name"],
                "sha256": resume["file_hash"],
                "version": resume["version_number"],
                "endpoint": "/api/v1/extension/resume",
            },
            "fields": fields,
            "missing_fields": missing,
            "all_resolved": not missing,
            "pass_a": {"passed": pass_a.passed, "errors": pass_a.errors},
            "limits": {"cap": conf["cap"], "goal": conf["goal"], "used": used, "confirmed": confirmed, "mode": conf.get("application_mode", "manual")},
        }
    )


async def extension_resume_handler(request: web.Request) -> web.Response:
    """Serve the authenticated candidate's verified active resume bytes for DataTransfer attachment."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    with get_db_connection() as db:
        resume = _active_resume(db, uid)
    if not resume:
        return web.json_response({"error": "No active resume found."}, status=404)
    try:
        with materialize_object(
            local_path=resume["file_path"],
            object_key=resume.get("object_key") or "",
            expected_sha256=resume["file_hash"],
        ) as path:
            data = path.read_bytes()
    except (FileNotFoundError, ValueError, OSError):
        return web.json_response({"error": "Active resume file is missing or corrupted."}, status=404)
    mime = mimetypes.guess_type(resume["file_name"])[0] or "application/pdf"
    return web.Response(
        body=data,
        content_type=mime,
        headers={
            "X-Resume-Filename": resume["file_name"],
            "X-Resume-Sha256": resume["file_hash"],
            "Access-Control-Expose-Headers": "X-Resume-Filename, X-Resume-Sha256",
        },
    )


async def extension_answer_handler(request: web.Request) -> web.Response:
    """Save an answer entered in the Chrome extension popup to AutoBot memory."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    label = str((body or {}).get("label") or "").strip()
    kind = str((body or {}).get("type") or "text").strip()
    options = [str(o) for o in ((body or {}).get("options") or [])]
    value = str((body or {}).get("value") or "").strip()
    choice = str((body or {}).get("choice") or "remember_auto").strip()
    if not label or not value:
        return web.json_response({"error": "Question label and answer value are required."}, status=400)
    if choice not in ("remember_auto", "ask_every_time", "once"):
        return web.json_response({"error": "Unsupported reuse choice."}, status=400)

    scope = (
        str((body or {}).get("scope") or "").strip()
        or questions.scope(uid, {"label": label, "type": kind, "options": options}, "", "", "")
        or dispatch.digest([uid, questions.clean(label), kind, sorted(questions.clean(o) for o in options)])
    )
    with get_db_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if choice in ("remember_auto", "ask_every_time"):
            questions.save_answer(
                db,
                uid,
                scope,
                {"label": label, "type": kind, "options": options, "intent": screening_key(label) or ""},
                value,
                reuse_mode=choice,
            )
            key = screening_key(label)
            if choice == "remember_auto" and key:
                prefs_row = db.execute("SELECT screening_answers FROM job_preferences WHERE user_id=?", (uid,)).fetchone()
                saved = json.loads(prefs_row[0] or "{}") if prefs_row else {}
                saved[key] = value
                db.execute(
                    "UPDATE job_preferences SET screening_answers=? WHERE user_id=?",
                    (json.dumps(saved), uid),
                )
        db.commit()
    return web.json_response({"saved": True, "scope": scope, "choice": choice})


async def extension_sync_handler(request: web.Request) -> web.Response:
    """Idempotently record the outcome of a Browser-Assisted application."""
    uid = get_current_user_id(request)
    if not uid:
        return web.json_response({"error": "Authentication required."}, status=401)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    try:
        claims = _verify_attempt((body or {}).get("attempt_token", ""), uid)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=401)

    outcome = str((body or {}).get("outcome") or "").strip().lower()
    receipt = str((body or {}).get("receipt") or "").strip()
    detail = str((body or {}).get("detail") or "").strip()[:500]
    current_url = str((body or {}).get("current_url") or claims["apply_url"]).strip()
    destination_verified = bool((body or {}).get("destination_verified"))
    validation_passed = bool((body or {}).get("validation_passed"))
    provider = claims["provider"]

    if outcome == "confirmed":
        if not destination_verified or not validation_passed:
            return web.json_response(
                {"error": "Destination and populated-field verification must pass before recording a confirmation."},
                status=400,
            )
        lines = [line.strip() for line in receipt.splitlines() if line.strip()]
        adapter = ADAPTERS[provider]
        parsed_receipt = any(adapter.parse_receipt(line) for line in lines)
        generic_phrase = any(
            re.search(
                r"(?:thank you for applying|application (?:has been )?(?:received|submitted)|application submitted)",
                line,
                re.IGNORECASE,
            )
            for line in lines
        )
        cur_parts = urlsplit(current_url)
        exp_parts = urlsplit(claims["apply_url"])
        if not receipt or (not parsed_receipt and not generic_phrase):
            return web.json_response(
                {"error": "Missing verified employer confirmation receipt text."},
                status=400,
            )
        if cur_parts.scheme != "https" or cur_parts.netloc.lower() != exp_parts.netloc.lower():
            return web.json_response({"error": "Confirmation origin mismatch."}, status=400)
        path = exp_parts.path.rstrip("/")
        root = re.sub(r"/(?:apply|application|applications/new)$", "", path)
        current_path = cur_parts.path.rstrip("/")
        parent, _, suffix = current_path.rpartition("/")
        path_confirmed = parent in (path, root) and suffix.lower() in {
            "thanks", "thank-you", "confirmation", "success", "submitted",
        }
        if not path_confirmed:
            return web.json_response(
                {"error": "Confirmation URL must identify the prepared job."},
                status=400,
            )

    now = int(time.time())
    job_key = claims["job_key"]
    attempt = claims["attempt"]
    with get_db_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        acquire_user_tx_lock(db, uid)
        existing = db.execute(
            "SELECT attempt, snapshot, confirmed_at FROM dispatch_attempts WHERE attempt=? AND user_id=? AND job_key=?",
            (attempt, uid, job_key),
        ).fetchone()
        if not existing:
            return web.json_response(
                {"error": "Unknown or superseded application attempt. Re-inspect the form first."},
                status=409,
            )
        if existing["confirmed_at"]:
            return web.json_response({"synced": True, "duplicate_ignored": True, "state": "confirmed"})

        if outcome == "confirmed":
            if not json.loads(existing["snapshot"]).get("pass_a_passed"):
                return web.json_response({"error": "Prepared answers did not pass validation."}, status=409)
            cur_resume = _active_resume(db, uid)
            if not cur_resume or cur_resume["file_hash"] != claims["file_hash"] or cur_resume["version_number"] != claims["version"]:
                return web.json_response(
                    {"error": "Active resume changed after inspection. Re-inspect the form before confirming."},
                    status=409,
                )
            conf_now = dispatch.policy(db, uid)
            # Resolving an uncertain attempt consumes the slot it already occupies.
            start, end = dispatch.window(conf_now["zone"])
            counted = db.execute(
                """SELECT 1 FROM application_queue WHERE user_id=? AND job_key=? AND state='uncertain'
                   AND coalesce(sent_at,updated)>=? AND coalesce(sent_at,updated)<?""",
                (uid, job_key, start, end),
            ).fetchone()
            used_now, verified_now = dispatch.totals(db, uid, conf_now)
            if conf_now["paused"] or used_now - bool(counted) >= conf_now["cap"] or verified_now >= conf_now["goal"]:
                return web.json_response(
                    {"error": "Daily application limit reached or engine paused."},
                    status=409,
                )
            job = _resolve_job_for_url(db, uid, claims["apply_url"], provider, job_key)
            existing_app = db.execute(
                "SELECT id FROM applications WHERE user_id=? AND job_id=? AND status='submitted'",
                (uid, job_key),
            ).fetchone()
            if existing_app:
                return web.json_response({"synced": True, "duplicate_ignored": True, "state": "confirmed"})
            approval = uuid.uuid4().hex
            evidence_level = "provider_receipt_and_url" if (parsed_receipt and path_confirmed) else (
                "provider_receipt" if parsed_receipt else "client_dom_and_confirmation_url"
            )
            snapshot = {
                "job_id": claims["job_id"],
                "title": claims["title"],
                "company": claims["company"],
                "location": claims["location"],
                "score": claims["score"],
                "version": claims["version"],
                "file_hash": claims["file_hash"],
                "apply_url": claims["apply_url"],
                "approval": approval,
                "submission_mode": "assisted",
                "evidence_level": evidence_level,
                "confirmation_url": current_url,
            }
            try:
                dispatch.check_unique(db, uid, job_key, job)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=409)
            for alias in dispatch.job_keys(db, job):
                db.execute(
                    "INSERT OR IGNORE INTO dispatch_keys(user_id, identity, attempt) VALUES(?,?,?)",
                    (uid, alias, attempt),
                )
            db.execute(
                """INSERT INTO dispatch_attempts(attempt, user_id, job_key, snapshot, sent_at, confirmed_at, proof_hash)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(user_id, job_key) DO UPDATE SET
                     attempt=excluded.attempt, snapshot=excluded.snapshot,
                     sent_at=excluded.sent_at, confirmed_at=excluded.confirmed_at, proof_hash=excluded.proof_hash""",
                (attempt, uid, job_key, json.dumps(snapshot), now, now, dispatch.digest(receipt)),
            )
            db.execute(
                """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, detail, answers,
                   form, receipt, updated, lease, attempt, provider, approval, expires, sent_at, reason)
                   VALUES(?,?,?,?,?,'submitted',?,'{}','{}',?, ?, '', ?, ?, ?, ?, ?, 'confirmed')
                   ON CONFLICT(user_id, job_key) DO UPDATE SET
                     state='submitted', detail=excluded.detail, receipt=excluded.receipt,
                     attempt=excluded.attempt, approval=excluded.approval, version=excluded.version,
                     generation=excluded.generation, provider=excluded.provider, target=excluded.target,
                     expires=excluded.expires, lease='',
                     sent_at=coalesce(application_queue.sent_at, excluded.sent_at),
                     reason='confirmed', updated=excluded.updated""",
                (
                    uid,
                    job_key,
                    claims["generation"],
                    claims["version"],
                    claims["apply_url"],
                    "Browser-assisted submission confirmed.",
                    receipt,
                    now,
                    attempt,
                    provider,
                    approval,
                    now + 3600,
                    now,
                ),
            )
            db.execute(
                """INSERT INTO applications(user_id, job_id, job_title, company, location, apply_type,
                   match_score, status, url, applied_at, proof_screenshot, notes)
                   VALUES(?,?,?,?,?,'assisted',?,'submitted',?,datetime(?,'unixepoch'),'',?)
                   ON CONFLICT(user_id, job_id) DO UPDATE SET
                     apply_type='assisted', status='submitted', url=excluded.url,
                     applied_at=excluded.applied_at, notes=excluded.notes""",
                (
                    uid,
                    job_key,
                    claims["title"],
                    claims["company"],
                    claims["location"],
                    float(claims["score"]) / 100.0,
                    claims["apply_url"],
                    now,
                    receipt,
                ),
            )
            dispatch.event(
                db,
                {"id": 0, "user_id": uid, "job_key": job_key, "attempt": attempt, "provider": provider},
                "submitted",
                "Browser-assisted submission confirmed.",
                code="confirmed",
            )
            return web.json_response({
                "synced": True,
                "state": "confirmed",
                "apply_type": "assisted",
                "evidence_level": evidence_level,
            })

        state_map = {
            "uncertain": ("uncertain", "uncertain"),
            "verification_required": ("manual", "captcha"),
            "employer_blocked": ("manual", "employer_blocked"),
            "unsupported_form": ("manual", "unsupported_form"),
            "validation_error": ("manual", "validation_error"),
            "missing_answer": ("review", "missing_answer"),
        }
        previous = db.execute(
            "SELECT state FROM application_queue WHERE user_id=? AND job_key=?",
            (uid, job_key),
        ).fetchone()
        if previous and previous["state"] == "uncertain":
            return web.json_response({"synced": True, "state": "uncertain", "reason": "uncertain"})
        q_state, q_reason = state_map.get(outcome, ("manual", "policy_restriction"))
        db.execute(
            """INSERT INTO application_queue(user_id, job_key, generation, version, target, state, detail, answers,
               updated, lease, attempt, provider, reason)
               VALUES(?,?,?,?,?,?,?,'{}',?,'',?,?,?)
               ON CONFLICT(user_id, job_key) DO UPDATE SET
                 state=CASE WHEN application_queue.state='submitted' THEN 'submitted' ELSE excluded.state END,
                 detail=CASE WHEN application_queue.state='submitted' THEN application_queue.detail ELSE excluded.detail END,
                 reason=CASE WHEN application_queue.state='submitted' THEN application_queue.reason ELSE excluded.reason END,
                 updated=excluded.updated""",
            (
                uid,
                job_key,
                claims["generation"],
                claims["version"],
                claims["apply_url"],
                q_state,
                detail or f"Browser-assisted status: {outcome}",
                now,
                attempt,
                provider,
                q_reason,
            ),
        )
        return web.json_response({"synced": True, "state": q_state, "reason": q_reason})


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/v1/extension/session", extension_session_handler)
    app.router.add_get("/api/v1/extension/jobs", extension_jobs_handler)
    app.router.add_post("/api/v1/extension/prepare", extension_prepare_handler)
    app.router.add_get("/api/v1/extension/resume", extension_resume_handler)
    app.router.add_post("/api/v1/extension/answer", extension_answer_handler)
    app.router.add_post("/api/v1/extension/sync", extension_sync_handler)
