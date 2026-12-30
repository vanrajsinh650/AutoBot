"""Application packs, portals, proofs, learned Q&A, tracker, reviewed queue, and privacy routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
from typing import Any

from aiohttp import ClientError, web
from playwright.async_api import Error as BrowserError

from src.api.shared import (
    execution_manager,
    get_current_user_id,
    sanitize_redirect_url,
)
from src.application.preparation import ApplicationPreparationService
from src.application.workflows import (
    AntiBotChallengeDetected,
    ExternalATSWorkflowManager,
    HumanApprovalRequiredError,
    LinkedInPolicyViolationError,
)
from src.discovery.models import NormalizedJob, SourceType
from src.storage.db import (
    delete_all_portal_jobs,
    delete_learned_qa_rule,
    delete_portal_jobs,
    get_apply_portals,
    get_db_connection,
    get_job_preferences,
    get_learned_qa_rules,
    get_pending_form_questions,
    init_db,
    resolve_pending_form_question,
    save_learned_qa_rule,
    save_scraped_job,
    update_application_status,
)
from src.utils.logger import logger
from src.utils.security import delete_user_account_and_data


async def get_jobs(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    status_filter = request.query.get("status", "").strip().lower()
    search_query = request.query.get("q", "").strip().lower()
    limit = int(request.query.get("limit", "50"))
    offset = int(request.query.get("offset", "0"))

    init_db()
    with get_db_connection() as conn:
        query = """
            SELECT
                a.*,
                COALESCE(a.job_title, j.title) as job_title,
                COALESCE(j.title, a.job_title) as title,
                COALESCE(a.company, j.company) as company,
                COALESCE(a.location, j.location) as location,
                COALESCE(j.description, '') as description
            FROM applications a
            LEFT JOIN jobs j ON (a.job_id = j.stable_id OR a.job_id = CAST(j.id AS TEXT))
            WHERE a.user_id = ? AND (j.owner_user_id IS NULL OR j.owner_user_id = a.user_id)
        """
        params: list[Any] = [user_id]
        if status_filter:
            query += " AND a.status = ?"
            params.append(status_filter)
        if search_query:
            query += " AND (LOWER(COALESCE(a.job_title, j.title)) LIKE ? OR LOWER(COALESCE(a.company, j.company)) LIKE ?)"
            params.extend([f"%{search_query}%", f"%{search_query}%"])
        query += " ORDER BY a.id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = conn.execute(query, params).fetchall()

        count_query = "SELECT COUNT(*) FROM applications WHERE user_id = ?"
        count_params: list[Any] = [user_id]
        if status_filter:
            count_query += " AND status = ?"
            count_params.append(status_filter)
        if search_query:
            count_query += " AND (LOWER(job_title) LIKE ? OR LOWER(company) LIKE ?)"
            count_params.extend([f"%{search_query}%", f"%{search_query}%"])
        total = conn.execute(count_query, count_params).fetchone()[0]

        jobs = []
        for row in rows:
            r_dict = dict(row)
            jid = str(r_dict.get("job_id") or "")
            m_jid = re.fullmatch(r"(?:linkedin[:_])?(\d{6,15})", jid, re.IGNORECASE)
            r_dict["linkedin_url"] = f"https://www.linkedin.com/jobs/view/{m_jid.group(1)}/" if m_jid else ""
            jobs.append(r_dict)
        return web.json_response({"total": total, "jobs": jobs})


async def get_apply_portals_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    category_param = request.query.get("category", "").strip().lower()
    platform_param = request.query.get("platform", "").strip()
    search_query = request.query.get("q", "").strip()
    try:
        limit = min(200, max(1, int(request.query.get("limit", "50")) or 50))
        offset = max(0, int(request.query.get("offset","0")))
    except ValueError:
        return web.json_response({"error":"Invalid page."}, status=400)

    cat_filter = None
    plat_filter = None
    if category_param and category_param != "all":
        cat_filter = category_param
    elif platform_param.lower() in ("linkedin", "external"):
        cat_filter = platform_param.lower()
    if platform_param and platform_param.lower() not in ("all", "linkedin", "external"):
        plat_filter = platform_param

    cutoff = get_job_preferences(user_id)["min_fit_threshold"] / 100
    raw = request.query.get("min_score") or cutoff
    try:
        min_match_score = 0.0 if str(raw).lower()=="all" else float(raw)
        if not 0 <= min_match_score <= 1:
            raise ValueError
    except ValueError:
        return web.json_response({"error":"Fit must be between 0 and 1."},status=400)

    data = await asyncio.to_thread(
        get_apply_portals,
        user_id=user_id,
        platform_category=cat_filter,
        platform_name=plat_filter,
        search_query=search_query if search_query else None,
        min_match_score=min_match_score,
        limit=limit,
        offset=offset,
    )
    from src.application.reviewed import BATCH_SIZE
    from src.application.reviewed import enabled as reviewed_apply_enabled

    data.setdefault("limit", limit)
    data.setdefault("has_more", offset + len(data["jobs"]) < data.get("filtered_total", 0))
    data["configured_threshold"] = cutoff
    data["reviewed_apply"] = reviewed_apply_enabled()
    data["batch_size"] = BATCH_SIZE
    return web.json_response(data)


async def delete_portals_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    if os.getenv("AUTOBOT_STRICT_AUTH") != "0" or user_id != 1:
        return web.json_response({"error": "Shared job records cannot be deleted here."},status=403)
    try:
        data: dict[str, Any] = {}
        if request.can_read_body:
            try:
                data = await request.json()
            except (ValueError, TypeError):
                data = {}
        is_delete_all = bool(data.get("all") or request.query.get("all") == "true")
        job_ids = list(data.get("job_ids") or [])
        single_id = data.get("job_id") or request.query.get("job_id")
        if single_id and single_id not in job_ids:
            job_ids.append(single_id)

        if is_delete_all:
            deleted = delete_all_portal_jobs(
                user_id=user_id,
                category=data.get("category") or request.query.get("category"),
                platform=data.get("platform") or request.query.get("platform"),
            )
            return web.json_response({
                "success": True,
                "deleted_count": deleted,
                "message": f"Successfully deleted all {deleted} job opportunities.",
            })
        if not job_ids:
            return web.json_response({"error": "No job_ids or 'all' flag provided for deletion."}, status=400)
        deleted = delete_portal_jobs(job_ids=job_ids, user_id=user_id)
        return web.json_response({"success": True, "deleted_count": deleted, "message": f"Successfully deleted {deleted} job(s)."})
    except Exception as exc:
        from src.storage.pg_compat import is_integrity_error, is_transient_db_error
        if is_integrity_error(exc) or is_transient_db_error(exc):
            logger.exception("Could not delete portal jobs")
            return web.json_response({"error": "Could not delete portal jobs."}, status=500)
        raise


async def apply_portals_bot_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        data = await request.json()
    except (ValueError, TypeError):
        data = {}
    job_ids = data.get("job_ids", [])
    if not job_ids and data.get("job_id") is not None:
        job_ids = [data.get("job_id")]
    if not job_ids:
        return web.json_response({"error": "No jobs selected for application."}, status=400)
    if execution_manager.is_running:
        return web.json_response({"error": "An agent task is already running. Please wait or stop it first."}, status=409)

    dry_run = bool(data.get("dry_run", False))
    bg = data.get("background")
    if bg is None:
        bg = data.get("headless")
    headless = bool(False if bg is None else bg)
    execution_manager.user_id = user_id

    async def _execute_apply():
        execution_manager.is_running = True
        execution_manager.current_node = "apply"
        execution_manager.broadcast("status", {"state": "running", "node": "apply", "user_id": user_id})
        try:
            from src.browser.portal_applicator import apply_to_portals

            def cb(lvl: str, msg: str, meta: dict[str, Any]):
                execution_manager.broadcast("log", {"level": lvl, "message": msg, "user_id": user_id})
                if meta and "status" in meta:
                    execution_manager.broadcast("portal_update", {
                        "job_id": meta.get("job_id"), "stable_id": meta.get("stable_id"),
                        "status": meta.get("status"), "title": meta.get("title"),
                        "company": meta.get("company"), "user_id": user_id,
                    })

            await apply_to_portals(job_ids=job_ids, user_id=user_id, dry_run=dry_run, headless=headless, progress_callback=cb)
        except (OSError, RuntimeError, ValueError, BrowserError, ClientError) as e:
            logger.exception("Portal task failed")
            execution_manager.broadcast("log", {"level": "error", "message": f"Portal apply run failed: {e}", "user_id": user_id})
        finally:
            execution_manager.is_running = False
            execution_manager.current_node = "idle"
            execution_manager.broadcast("status", {"state": "idle", "node": "idle", "user_id": user_id})

    execution_manager.active_task = asyncio.create_task(_execute_apply())
    return web.json_response({"success": True, "message": f"Application bot started for {len(job_ids)} job(s).", "job_ids": job_ids, "count": len(job_ids), "dry_run": dry_run, "headless": headless})


async def apply_direct_link_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        data = await request.json()
    except (ValueError, TypeError):
        data = {}
    target_url = (data.get("url") or "").strip()
    if target_url and not target_url.startswith(("http://", "https://")) and "." in target_url and not target_url.startswith("/"):
        target_url = "https://" + target_url
    if not target_url or not target_url.startswith(("http://", "https://")):
        return web.json_response({"error": "Please provide a valid job URL starting with http:// or https://"}, status=400)
    if execution_manager.is_running:
        return web.json_response({"error": "An agent task is already running. Please wait or stop it first."}, status=409)

    dry_run = bool(data.get("dry_run", False))
    bg = data.get("background")
    if bg is None:
        bg = data.get("headless")
    headless = bool(False if bg is None else bg)

    from src.browser.linkedin_apply_extractor import decode_linkedin_apply_url
    final_url = decode_linkedin_apply_url(target_url) if any(li in target_url.lower() for li in ("linkedin.com", "lnkd.in")) else target_url
    final_url = final_url or target_url
    fingerprint = hashlib.sha256(f"{final_url}:{time.time()}".encode()).hexdigest()[:10]
    stable_id = f"direct_{fingerprint}"
    save_scraped_job(
        job_id=stable_id, title="Engineering Role", company="Company", location="Remote / Verified",
        description=f"Direct application URL: {final_url}", apply_url=final_url,
        is_easy_apply="linkedin.com" in final_url.lower(), source_name="Direct ATS",
        match_score=0.95, status="discovered", user_id=user_id,
    )
    return web.json_response({"success": True, "job_id": stable_id, "url": final_url, "dry_run": dry_run, "headless": headless})


async def get_proof_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    filename = request.match_info.get("filename", "")
    if not re.match(r"^[a-zA-Z0-9_\-\.]+\.png$", filename) or ".." in filename:
        return web.json_response({"error": "Invalid proof filename"}, status=400)
    from src.application.reviewed import proof_dir
    from src.browser.proof_audit import PROOF_DIR
    from src.storage.object_store import get_object_store

    with get_db_connection() as conn:
        private = conn.execute("SELECT 1 FROM application_queue WHERE user_id=? AND ? IN (before_png,after_png)",
                               (user_id,filename)).fetchone()
        legacy = conn.execute("SELECT 1 FROM applications WHERE user_id=? AND proof_screenshot IN (?,?)",
                              (user_id,filename,"logs/proofs/"+filename)).fetchone()
    if not (private or legacy):
        return web.json_response({"error": "Proof screenshot not found"}, status=404)
    proof_file = (proof_dir(user_id) if private else PROOF_DIR) / filename
    if not proof_file.is_symlink() and proof_file.is_file():
        return web.FileResponse(proof_file, headers={"Cache-Control": "private, no-store"})
    if private:
        raw = get_object_store().get_bytes(f"proofs/{user_id}/{filename}")
        if raw is not None:
            return web.Response(body=raw, content_type="image/png", headers={"Cache-Control": "private, no-store"})
    return web.json_response({"error": "Proof screenshot not found"}, status=404)


async def prepare_application_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        stable_id = data.get("stable_id")

        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE stable_id = ? "
                "AND (owner_user_id IS NULL OR owner_user_id = ?) AND status != 'private_unassigned'",
                (stable_id, user_id),
            ).fetchone()
            if not row:
                return web.json_response({"error": "Job not found"}, status=404)
            job = NormalizedJob(
                stable_id=row["stable_id"], source_name=row["source_name"], source_type=SourceType.MANUAL,
                title=row["title"], company=row["company"], description=row["description"],
                employment_type=row["employment_type"], location=row["location"], country=row["country"],
                is_remote=bool(row["is_remote"]), salary_info=row["salary_info"],
                publication_date=row["publication_date"], application_url=row["application_url"],
            )

        pack = await asyncio.to_thread(ApplicationPreparationService().prepare_application_pack, user_id=user_id, job=job)
        if isinstance(pack, dict) and "id" in pack and "pack_id" not in pack:
            pack["pack_id"] = pack["id"]
        return web.json_response(pack)
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def approve_application_pack_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        pack_id = int(data.get("pack_id", 0))
        approved = data.get("approved")
        if type(approved) is not bool:
            return web.json_response({"error": "Send an explicit approval or revocation."}, status=400)

        cover = data.get("cover_letter")
        if cover is not None and not isinstance(cover, str):
            return web.json_response({"error": "Cover letter must be text."}, status=400)
        ok = ApplicationPreparationService().set_user_approval(
            user_id=user_id, pack_id=pack_id, approved=approved, cover_letter=cover
        )
        if not ok:
            with get_db_connection() as conn:
                pack_exists = conn.execute("SELECT user_id FROM application_packs WHERE id = ?", (pack_id,)).fetchone()
            if pack_exists and pack_exists["user_id"] != user_id:
                return web.json_response({"error": "Forbidden: Application pack belongs to another candidate."}, status=403)
            return web.json_response({"error": "Pack not found"}, status=404)
        return web.json_response({"success": True, "user_approved": approved})
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)


async def submit_external_application_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        pack_id = int(data.get("pack_id", 0))
        dry_run = bool(data.get("dry_run", True))

        with get_db_connection() as conn:
            pack_row = conn.execute("SELECT * FROM application_packs WHERE id = ? AND user_id = ?", (pack_id, user_id)).fetchone()
            if not pack_row:
                return web.json_response({"error": "Application pack not found or unauthorized"}, status=404)
            job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (pack_row["job_id"],)).fetchone()
            if not job_row:
                return web.json_response({"error": "Job associated with pack not found"}, status=404)

            pack_dict = dict(pack_row)
            pack_dict["user_approved"] = bool(pack_dict["user_approved"])
            job = NormalizedJob(
                stable_id=job_row["stable_id"], source_name=job_row["source_name"], source_type=SourceType.MANUAL,
                title=job_row["title"], company=job_row["company"], description=job_row["description"],
                application_url=job_row["application_url"],
            )

        result = ExternalATSWorkflowManager().execute_assisted_application(
            user_id=user_id, job=job, pack=pack_dict, dry_run=dry_run,
        )
        return web.json_response(result)
    except (HumanApprovalRequiredError, LinkedInPolicyViolationError, AntiBotChallengeDetected, PermissionError) as pe:
        return web.json_response({"error": str(pe)}, status=403)
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def get_tracker_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    init_db()
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT e.id, e.job_id, e.event_type, e.status, e.user_confirmed, e.created_at,
                   j.title, j.company, j.location, j.application_url, j.stable_id
            FROM application_events e
            JOIN jobs j ON e.job_id = j.id AND (j.owner_user_id IS NULL OR j.owner_user_id = e.user_id)
            WHERE e.user_id = ?
            ORDER BY e.id DESC
            """,
            (user_id,),
        ).fetchall()
    return web.json_response({"events": [dict(r) for r in rows]})


async def update_application_status_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        data = await request.json()
        job_id = str(data.get("job_id") or data.get("stable_id") or "").strip()
        new_status = str(data.get("status") or "").strip().lower()
        notes = str(data.get("notes") or "").strip()
        valid_statuses = {
            "discovered", "evaluated", "prepared", "submitted",
            "interview", "offer", "rejected", "applied", "dry_run", "skipped", "failed",
        }
        if new_status not in valid_statuses:
            return web.json_response({"error": f"Invalid status '{new_status}'. Allowed: {sorted(valid_statuses)}"}, status=400)
        if not job_id:
            return web.json_response({"error": "job_id or stable_id is required."}, status=400)
        ok = update_application_status(user_id=user_id, job_id_or_stable_id=job_id, new_status=new_status, notes=notes)
        if not ok:
            return web.json_response({"error": "Application or job record not found."}, status=404)
        return web.json_response({"success": True, "job_id": job_id, "status": new_status, "message": f"Application status successfully transitioned to '{new_status}'."})
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def download_application_pack_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request)
        pack_id = int(request.match_info.get("pack_id") or request.query.get("pack_id") or 0)
        init_db()
        with get_db_connection() as conn:
            row = conn.execute("SELECT * FROM application_packs WHERE id = ? AND user_id = ?", (pack_id, user_id)).fetchone()
            if not row:
                pack_exists = conn.execute("SELECT user_id FROM application_packs WHERE id = ?", (pack_id,)).fetchone()
                if pack_exists and pack_exists["user_id"] != user_id:
                    return web.json_response({"error": "Forbidden: Application pack belongs to another candidate."}, status=403)
                return web.json_response({"error": "Application pack not found"}, status=404)
            d = dict(row)
            job_row = conn.execute("SELECT * FROM jobs WHERE id = ?", (d["job_id"],)).fetchone()
            company = job_row["company"] if job_row else "Job"
            title = job_row["title"] if job_row else "Role"

        q_drafts = []
        raw_q = []
        try:
            raw_q = json.loads(d.get("question_drafts", "[]"))
            for q in raw_q:
                q_drafts.append(f"Q: {q.get('question')}\nA: {q.get('draft_answer')}\n")
        except (ValueError, TypeError, AttributeError):
            q_drafts = [str(d.get("question_drafts", ""))]

        if request.query.get("format") == "json" or "application/json" in request.headers.get("Accept", ""):
            payload = {
                "id": pack_id, "role": title, "company": company, "created_at": d.get("created_at", ""),
                "tailored_resume_summary": d.get("tailored_resume_summary", ""), "cover_letter": d.get("cover_letter", ""),
                "question_drafts": raw_q, "job_match_explanation": d.get("job_match_explanation", ""),
            }
            return web.json_response(payload, headers={"Content-Disposition": f'attachment; filename="autobot_{company}_{pack_id}.json"'})

        text_content = (
            f"=== AUTOBOT APPLICATION PACK ===\nRole: {title}\nCompany: {company}\nDate Prepared: {d.get('created_at', '')}\n\n"
            f"--- 1. TAILORED RESUME SUMMARY ---\n{d.get('tailored_resume_summary', '')}\n\n"
            f"--- 2. COVER LETTER ---\n{d.get('cover_letter', '')}\n\n"
            f"--- 3. SCREENING QUESTION DRAFTS ---\n{''.join(q_drafts)}\n"
            f"--- 4. JOB MATCH EXPLANATION ---\n{d.get('job_match_explanation', '')}\n"
        )
        return web.Response(text=text_content, content_type="text/plain", headers={"Content-Disposition": f'attachment; filename="autobot_{company}_{pack_id}.txt"'})
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def delete_account_handler(request: web.Request) -> web.Response:
    try:
        user_id = get_current_user_id(request, allow_fallback=False)
        if not user_id:
            return web.json_response({"error": "Authentication required to delete account."}, status=401)
        if user_id == 1:
            return web.json_response({"error": "Legacy system account cannot be erased."}, status=403)
        if delete_user_account_and_data(user_id=user_id):
            return web.json_response({"success": True, "message": "All personal data erased permanently."})
        return web.json_response({"error": "Failed to delete account"}, status=500)
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid request data."}, status=400)


async def get_audit_logs_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    init_db()
    with get_db_connection() as conn:
        rows = conn.execute("SELECT * FROM audit_logs WHERE user_id = ? ORDER BY id DESC LIMIT 100", (user_id,)).fetchall()
    return web.json_response({"audit_logs": [dict(r) for r in rows]})


async def _public_job_form(request):
    from src.browser.company_careers_resolver import (
        known_linkedin_form,
        public_form_url,
    )
    from src.browser.freehire_ats_resolver import resolve_freehire_ats_url

    identifier = request.match_info.get("id") or request.query.get("job_id")
    user_id = get_current_user_id(request)
    init_db()
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT j.*, a.url AS tracked_url, a.apply_type AS tracked_type
              FROM jobs j LEFT JOIN applications a ON a.job_id = j.stable_id AND a.user_id = ?
             WHERE (j.owner_user_id IS NULL OR j.owner_user_id = ?) AND j.status != 'private_unassigned'
               AND (j.stable_id = ? OR CAST(j.id AS TEXT) = ?)
             ORDER BY (j.stable_id = ?) DESC LIMIT 1
            """,
            (user_id, user_id, identifier, identifier, identifier),
        ).fetchone()
    if not row:
        return None, "Job not found."
    try:
        raw = json.loads(row["raw_data"] or "{}")
    except (ValueError, TypeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    if (
        raw.get("is_easy_apply") is True
        or raw.get("apply_type") in ("easy_apply", "Easy Apply")
        or row["tracked_type"] == "easy_apply"
        or "easy apply" in str(row["source_name"] or "").lower()
    ):
        return None, "This posting uses LinkedIn Easy Apply."
    for candidate in (raw.get("direct_apply_url"), row["application_url"], row["tracked_url"], raw.get("apply_url")):
        direct = public_form_url(candidate, row["title"])
        if direct:
            return direct, None

    direct = known_linkedin_form(raw.get("source_url") or row["application_url"], row["title"])
    if not direct:
        try:
            board = await asyncio.wait_for(asyncio.to_thread(resolve_freehire_ats_url, row["company"], row["title"], row["location"]), 12)
        except TimeoutError:
            return None, "The public job board lookup timed out."
        direct = public_form_url(board, row["title"])
    if not direct:
        return None, "No public employer application link was found for this posting."
    with get_db_connection() as conn:
        changed = conn.execute(
            "UPDATE jobs SET application_url = ? WHERE id = ? AND application_url IS ?",
            (direct, row["id"], row["application_url"]),
        )
        if changed.rowcount:
            conn.execute("UPDATE applications SET url = ? WHERE job_id = ? AND user_id = ?", (direct, row["stable_id"], user_id))
    return direct, None


async def open_job_form_handler(request: web.Request) -> web.Response:
    direct, reason = await _public_job_form(request)
    safe_location = sanitize_redirect_url(direct) if direct else ""
    if safe_location:
        raise web.HTTPFound(location=safe_location)
    msg = reason or "No safe application link was found for this posting."
    if "text/html" in (request.headers.get("Accept") or "").lower():
        import html as _html
        body = (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Application link unavailable — AutoBot</title>"
            "<style>body{font-family:system-ui,-apple-system,sans-serif;background:#f6f9f4;color:#142c23;"
            "margin:0;min-height:100vh;display:grid;place-items:center;padding:24px}"
            ".card{max-width:480px;background:#fff;border:1px solid #d0d9cf;border-radius:16px;"
            "padding:24px 28px;box-shadow:0 8px 25px rgba(20,62,43,.08)}"
            "h1{font-size:18px;margin:0 0 8px}p{margin:0 0 18px;color:#526259;line-height:1.5;font-size:14px}"
            "a{display:inline-block;padding:9px 16px;border-radius:20px;background:#00673f;color:#fff;"
            "text-decoration:none;font-size:13px;font-weight:600}</style></head>"
            "<body><div class='card'><h1>Application link unavailable</h1>"
            f"<p>{_html.escape(msg)}</p>"
            "<a href='/'>Return to AutoBot dashboard</a></div></body></html>"
        )
        return web.Response(text=body, content_type="text/html", status=404)
    return web.Response(text=msg, status=404)


async def resolve_apply_url_handler(request: web.Request) -> web.Response:
    direct, reason = await _public_job_form(request)
    return web.json_response(
        {"success": bool(direct), "resolved": bool(direct), "is_external": bool(direct), "apply_url": direct, "reason": reason},
        status=404 if reason == "Job not found." else 200,
    )


async def get_learned_qa_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    rules = get_learned_qa_rules(user_id=user_id, active_only=True)
    pending = get_pending_form_questions(user_id=user_id, status="pending")
    return web.json_response({"rules": rules, "pending_questions": pending})


async def save_learned_qa_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    try:
        data = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    question = str(data.get("question") or data.get("question_pattern") or "").strip()
    answer = str(data.get("answer") or data.get("user_answer") or "").strip()
    if not question or not answer:
        return web.json_response({"error": "Both 'question' and 'answer' are required."}, status=400)
    options = data.get("options") if isinstance(data.get("options"), list) else []
    job_id = str(data.get("job_id") or "").strip()

    rule = save_learned_qa_rule(
        user_id=user_id, question_pattern=question, user_answer=answer,
        field_type=str(data.get("field_type") or "text").strip(), options=options,
        instruction_note=str(data.get("instruction_note") or "").strip(),
        source_job_id=job_id, source_company=str(data.get("company") or "").strip(),
    )
    resolved_count = resolve_pending_form_question(
        user_id=user_id, question_text=question, resolved_answer=answer, job_id=job_id if job_id else None,
    )
    return web.json_response({"success": True, "rule": rule, "resolved_count": resolved_count})


async def delete_learned_qa_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    rule_id_raw = request.match_info.get("id") or ""
    if not rule_id_raw.isdigit():
        return web.json_response({"error": "Invalid rule ID"}, status=400)
    if not delete_learned_qa_rule(rule_id=int(rule_id_raw), user_id=user_id):
        return web.json_response({"error": "Rule not found"}, status=404)
    return web.json_response({"success": True})


async def get_portal_pending_questions_handler(request: web.Request) -> web.Response:
    user_id = get_current_user_id(request)
    if not user_id:
        return web.json_response({"error": "Authentication required"}, status=401)
    job_id = request.match_info.get("id") or ""
    return web.json_response({"job_id": job_id, "questions": get_pending_form_questions(user_id=user_id, job_id=job_id, status="pending")})


async def reviewed_applications(request: web.Request) -> web.Response:
    from src.application.reviewed import enabled, queue_action, queue_snapshot
    if not enabled():
        return web.json_response({"error": "Reviewed submission is disabled."}, status=409)
    uid = get_current_user_id(request, allow_fallback=False)
    if not uid:
        return web.json_response({"error": "Please sign in."}, status=401)
    if os.getenv("AUTOBOT_STRICT_AUTH") != "0" and not (
        request.headers.get("Authorization", "").startswith("Bearer ") or request.cookies.get("auth_token")
    ):
        return web.json_response({"error": "Please sign in."}, status=401)
    if request.method=="GET" and request.query.get("supply")=="1":
        from src.application.capacity import supply
        return web.json_response(await asyncio.to_thread(supply, uid),headers={"Cache-Control":"private, no-store"})
    cursor = request.query.get("cursor", "0")
    if not re.fullmatch(r"0|[0-3]\.[0-9]{1,12}\.[0-9]{1,18}", cursor):
        return web.json_response({"error":"Invalid cursor."}, status=400)
    if request.method == "POST":
        if request.content_type != "application/json":
            return web.json_response({"error": "Expected a JSON review."}, status=415)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise TypeError("Invalid application request.")
            previews = await asyncio.to_thread(queue_action, uid, body)
            if body.get("action") == "preview":
                return web.json_response({"previews":previews})
        except Exception as exc:
            from src.storage.pg_compat import is_integrity_error
            if is_integrity_error(exc):
                return web.json_response({"error": "This application is already in your queue."}, status=409)
            if isinstance(exc, (ValueError, TypeError)):
                return web.json_response({"error": str(exc)}, status=400)
            raise
    from src.application.email_code import challenge

    snapshot = await asyncio.to_thread(queue_snapshot, uid, cursor)
    for task in snapshot["tasks"]:
        if task["state"] == "waiting_email_code":
            task["challenge"] = challenge(uid, task["key"])
    return web.json_response(snapshot)


async def submit_email_code(request: web.Request) -> web.Response:
    from src.application.email_code import accept_code
    from src.application.reviewed import enabled

    if not enabled():
        return web.json_response({"error": "Reviewed submission is disabled."}, status=409)
    uid = get_current_user_id(request, allow_fallback=False)
    if not uid or request.query or (
        os.getenv("AUTOBOT_STRICT_AUTH") != "0"
        and not (request.headers.get("Authorization", "").startswith("Bearer ") or request.cookies.get("auth_token"))
    ):
        return web.json_response({"error": "Please sign in."}, status=401)
    if request.content_type != "application/json":
        return web.json_response({"error": "Expected JSON."}, status=415)
    if not request.content_length or request.content_length > 1024:
        return web.json_response({"error": "Invalid request size."}, status=413)
    try:
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"key", "challenge", "code"}:
            raise ValueError
        accepted = accept_code(uid, body["key"], body["challenge"], body["code"])
    except (ValueError, TypeError):
        return web.json_response({"error": "Enter an eight-character application code."}, status=400)
    if not accepted:
        return web.json_response({"error": "This verification request is no longer active."}, status=409)
    return web.json_response({"accepted": True}, status=202)


async def application_mode_handler(request: web.Request) -> web.Response:
    from src.application import dispatch
    from src.application.reviewed import auto_enqueue_eligible, enabled, set_application_mode

    uid = get_current_user_id(request)
    if request.method == "GET":
        with get_db_connection() as conn:
            return web.json_response({**dispatch.policy(conn, uid), "reviewed_apply": enabled()})
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    try:
        policy = set_application_mode(
            uid,
            mode=body.get("mode"),
            daily_limit=body.get("daily_limit"),
            scope=body.get("scope") if isinstance(body.get("scope"), dict) else None,
            authorize=bool(body.get("authorize")),
            revoke=bool(body.get("revoke")),
        )
        queued = []
        if body.get("enqueue") and policy.get("application_mode") == "automatic" and policy.get("authorized_at"):
            queued = auto_enqueue_eligible(uid)
        return web.json_response({"success": True, "policy": policy, "auto_queued": queued})
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def attention_answer_handler(request: web.Request) -> web.Response:
    from src.application.reviewed import queue_action, queue_snapshot

    uid = get_current_user_id(request)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "Invalid JSON body."}, status=400)
    try:
        action = body.get("action") or "reuse"
        queue_action(uid, {**body, "action": action})
        return web.json_response(queue_snapshot(uid))
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def saved_answers_handler(request: web.Request) -> web.Response:
    from src.application import questions

    uid = get_current_user_id(request)
    scope_key = request.match_info.get("scope", "").strip()
    if request.method == "GET":
        with get_db_connection() as conn:
            return web.json_response({"saved_answers": questions.list_saved_answers(conn, uid)})
    if not scope_key:
        return web.json_response({"error": "Missing answer scope."}, status=400)
    try:
        if request.method == "DELETE":
            with get_db_connection() as conn:
                conn.execute("begin immediate")
                invalidated = questions.delete_saved_answer(conn, uid, scope_key)
                conn.commit()
            return web.json_response({"success": True, "invalidated_approvals": invalidated})
        body = await request.json()
        with get_db_connection() as conn:
            conn.execute("begin immediate")
            invalidated = questions.update_saved_answer(
                conn,
                uid,
                scope_key,
                str(body.get("value") or ""),
                str(body.get("reuse_mode") or "remember_auto"),
            )
            conn.commit()
        return web.json_response({"success": True, "invalidated_approvals": invalidated})
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)


def register_routes(app: web.Application) -> None:
    app.router.add_post("/api/v1/applications/email-code", submit_email_code)
    app.router.add_get("/api/v1/applications/reviewed", reviewed_applications)
    app.router.add_post("/api/v1/applications/reviewed", reviewed_applications)
    app.router.add_get("/api/v1/applications/mode", application_mode_handler)
    app.router.add_post("/api/v1/applications/mode", application_mode_handler)
    app.router.add_post("/api/v1/applications/attention", attention_answer_handler)
    app.router.add_get("/api/v1/applications/saved-answers", saved_answers_handler)
    app.router.add_put("/api/v1/applications/saved-answers/{scope}", saved_answers_handler)
    app.router.add_delete("/api/v1/applications/saved-answers/{scope}", saved_answers_handler)
    app.router.add_get("/api/v1/applications/jobs", get_jobs)
    app.router.add_get("/api/v1/applications/portals", get_apply_portals_handler)
    app.router.add_post("/api/v1/applications/portals/delete", delete_portals_handler)
    app.router.add_get("/api/v1/applications/proofs/{filename}", get_proof_handler)
    app.router.add_get("/api/v1/applications/learned-qa", get_learned_qa_handler)
    app.router.add_post("/api/v1/applications/learned-qa", save_learned_qa_handler)
    app.router.add_delete("/api/v1/applications/learned-qa/{id}", delete_learned_qa_handler)
    app.router.add_post("/api/v1/applications/prepare", prepare_application_handler)
    app.router.add_post("/api/v1/applications/approve", approve_application_pack_handler)
    app.router.add_get("/api/v1/applications/download/{pack_id}", download_application_pack_handler)
    app.router.add_get("/api/v1/applications/tracker", get_tracker_handler)
    app.router.add_post("/api/v1/applications/tracker/status", update_application_status_handler)

    # Legacy endpoints preserved
    app.router.add_get("/api/jobs", get_jobs)
    app.router.add_get("/api/jobs/{id}/open-form", open_job_form_handler)
    app.router.add_get("/api/jobs/{id}/resolve-apply-url", resolve_apply_url_handler)
    app.router.add_post("/api/jobs/{id}/resolve-apply-url", resolve_apply_url_handler)
    app.router.add_get("/api/apply-portals", get_apply_portals_handler)
    app.router.add_post("/api/apply-portals/delete", delete_portals_handler)
    app.router.add_delete("/api/apply-portals/delete", delete_portals_handler)
    app.router.add_get("/api/proofs/{filename}", get_proof_handler)
    app.router.add_get("/api/learned-qa", get_learned_qa_handler)
    app.router.add_post("/api/learned-qa", save_learned_qa_handler)
    app.router.add_delete("/api/learned-qa/{id}", delete_learned_qa_handler)
    app.router.add_get("/api/portals/{id}/pending-questions", get_portal_pending_questions_handler)
    app.router.add_post("/api/application/prepare", prepare_application_handler)
    app.router.add_post("/api/application/approve", approve_application_pack_handler)
    app.router.add_get("/api/application/download/{pack_id}", download_application_pack_handler)
    app.router.add_get("/api/tracker/events", get_tracker_handler)
    app.router.add_post("/api/tracker/status", update_application_status_handler)
    app.router.add_get("/api/privacy/audit-logs", get_audit_logs_handler)
    app.router.add_post("/api/privacy/delete-account", delete_account_handler)
    app.router.add_get("/api/applications/reviewed", reviewed_applications)
    app.router.add_post("/api/applications/reviewed", reviewed_applications)
    app.router.add_get("/api/applications/mode", application_mode_handler)
    app.router.add_post("/api/applications/mode", application_mode_handler)
    app.router.add_post("/api/applications/attention", attention_answer_handler)
    app.router.add_get("/api/applications/saved-answers", saved_answers_handler)
    app.router.add_put("/api/applications/saved-answers/{scope}", saved_answers_handler)
    app.router.add_delete("/api/applications/saved-answers/{scope}", saved_answers_handler)
