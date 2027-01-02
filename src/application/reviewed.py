"""Opt-in queue for candidate-reviewed applications. Never retry an uncertain send."""

import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from src.application import capacity, dispatch, questions
from src.application.preflight import preflight
from src.application.providers import ADAPTERS
from src.application.screening import QUESTIONS, screening_key, valid_city
from src.storage.db import get_db_connection

BATCH_SIZE = 25
DAILY_GOAL = 150

# Only public, provider-owned job routes. A gh_jid on a custom site is not
# evidence that the site is the job's application endpoint.
ROUTES = {
    "greenhouse": (
        r"(?:boards|job-boards(?:\.(?:eu|anz))?)\.greenhouse\.io",
        r"/[\w-]+/jobs/([0-9]+)",
    ),
    "lever": (r"jobs(?:\.eu)?\.lever\.co", r"/[\w-]+/[\da-fA-F-]{32,36}(?:/apply)?"),
    "ashby": (r"jobs\.ashbyhq\.com", r"/[\w-]+/[\da-fA-F-]{32,36}(?:/application)?"),
    "smartrecruiters": (r"jobs\.smartrecruiters\.com", r"/[\w-]+/\d+[\w-]*"),
    "personio": (r"[a-z0-9-]+\.jobs\.personio\.(?:de|com)", r"/job/\d+"),
    "workable": (r"apply\.workable\.com", r"/[\w-]+/j/[a-fA-F0-9]{8,16}/apply"),
    "teamtailor": (r"[a-z0-9-]+\.teamtailor\.com", r"/jobs/\d+[\w-]*"),
    "breezy": (r"[a-z0-9-]+\.breezy\.hr", r"/p/[a-f0-9]{12}-[\w-]+"),
    "bamboohr": (r"[a-z0-9-]+\.bamboohr\.com", r"/careers/\d+"),
    "jazzhr": (r"[a-z0-9-]+\.applytojob\.com", r"/apply/[a-zA-Z0-9]+/[\w-]+"),
    "recruitee": (r"[a-z0-9-]+\.recruitee\.com", r"/o/[\w-]+/c/new"),
    "pinpoint": (
        r"[a-z0-9-]+\.pinpointhq\.com",
        r"(?:/[a-z]{2})?/postings/[\da-fA-F-]{8,64}(?:/applications(?:/new)?)?",
    ),
    "workday": (r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com", r"/[\w/-]+"),
}


def application_url(provider, url):
    if (
        provider not in ROUTES
        or not isinstance(url, str)
        or len(url) > 2048
        or re.search(r"[\s\x00-\x1f#]", url)
    ):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    host, path = ROUTES[provider]
    match = re.fullmatch(path + r"/?", u.path, re.ASCII)
    if u.scheme != "https" or not re.fullmatch(host, u.netloc) or not match:
        return None
    if "?" in url and not (
        provider == "greenhouse" and u.query == "gh_jid=" + match[1]
    ):
        return None
    if provider == "greenhouse":
        # The legacy board redirects to the modern hosted board. Never
        # follow a server-provided redirect to an arbitrary employer site.
        domain = (
            "job-boards.greenhouse.io"
            if u.netloc == "boards.greenhouse.io"
            else u.netloc
        )
        return f"https://{domain}{u.path.rstrip('/')}"
    return url


def catalog_target(provider, url, tenant, job_id, board_url):
    """Resolve a catalog record without ever navigating to a custom domain."""
    direct = application_url(provider, url)
    if direct or provider != "greenhouse" or not isinstance(url, str):
        return direct
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", tenant or "")
        or not re.fullmatch(r"[0-9]{1,20}", job_id or "")
        or not board_url
        or len(url) > 2048
        or re.search(r"[\s\x00-\x1f#\\]", url)
    ):
        return None
    try:
        source = urlsplit(url)
    except ValueError:
        return None
    if (
        source.scheme != "https"
        or not re.fullmatch(r"[a-zA-Z0-9.-]+", source.netloc)
        or "greenhouse.io" in source.netloc.lower()
        or source.query != "gh_jid=" + job_id
    ):
        return None
    # This board came from an active, verified provider/tenant/company join.
    hosted = application_url(provider, board_url.rstrip("/") + "/jobs/" + job_id)
    if not hosted or urlsplit(hosted).path != f"/{tenant}/jobs/{job_id}":
        return None
    return (
        f"https://{urlsplit(hosted).netloc}/embed/job_app?for={tenant}&token={job_id}"
    )


BOARD_JOIN = """
    LEFT JOIN ats_boards b ON b.id=c.board_id AND b.provider=c.ats_provider
        AND b.tenant_key=c.ats_tenant AND b.company_id=c.company_id
        AND b.status='active' AND b.last_verified_at != ''
"""


def supported_target(provider, url):
    return application_url(provider, url) is not None


def proof_dir(uid):
    return Path(os.getenv("AUTOBOT_DATA_DIR", "data")) / "users" / str(uid) / "proofs"


def enabled():
    if os.getenv("AUTOBOT_REVIEWED_APPLY") != "1":
        return False
    if os.getenv("AUTOBOT_STRICT_AUTH") == "1":
        return True
    from src.web.server import _is_production_runtime
    return (
        os.getenv("AUTOBOT_STRICT_AUTH") == "0"
        and os.getenv("AUTOBOT_LOCAL_REVIEWED") == "1"
        and not _is_production_runtime()
    )


class JobValidationError(ValueError):
    """Typed revalidation failure distinguishing closed, changed URL/identity, eligibility, or missing rows."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def target(conn, uid, key, *, expected_target=None):
    from src.utils.config import get_config

    min_score = round(get_config().apply.min_match_score * 100, 6)
    row = conn.execute(
        """
        SELECT c.job_id,c.company_id,c.requisition_id,c.job_status,c.expires_at,c.posted_at,c.updated_at,
               c.publication_precision,c.application_status,m.revision AS match_revision,
               m.eligibility,pref.screening_answers,pref.min_fit_threshold,c.title,
               coalesce(co.canonical_name,c.ats_tenant) company,c.location,c.country,c.apply_url,
               c.ats_provider,c.ats_tenant,c.ats_job_id,b.board_url,m.generation,m.score,r.version,v.file_hash,v.file_path,v.object_key,v.version_name,
               p.full_name,p.email,p.phone,p.linkedin_url,p.github_url,p.portfolio_url
        FROM job_matches m JOIN search_runs r ON r.user_id=m.user_id AND r.generation=m.generation
        JOIN canonical_jobs c ON c.job_id=substr(m.job_key,3)
        """
        + BOARD_JOIN
        + """
        LEFT JOIN companies co ON co.id=c.company_id
        JOIN resume_versions v ON v.id=r.version AND v.user_id=r.user_id AND v.is_active=1
        JOIN users u ON u.id=m.user_id AND u.is_active=1
        JOIN candidate_profiles p ON p.user_id=m.user_id
        LEFT JOIN job_preferences pref ON pref.user_id=m.user_id
        WHERE m.user_id=? AND m.job_key=? AND m.job_key LIKE 'c:%'
    """,
        (uid, key),
    ).fetchone()
    if not row:
        raise JobValidationError("missing_record", "This form is unavailable, already applied to, or outside your saved cutoff.")

    if row["job_status"] != "OPEN":
        raise JobValidationError("closed_vacancy", "This vacancy is closed.")
    if row["expires_at"]:
        expired = conn.execute("SELECT julianday(?) <= julianday('now')", (row["expires_at"],)).fetchone()[0]
        if expired:
            raise JobValidationError("closed_vacancy", "This vacancy has expired.")
    if row["posted_at"]:
        future = conn.execute("SELECT julianday(?) > julianday('now')", (row["posted_at"],)).fetchone()[0]
        if future:
            raise JobValidationError("closed_vacancy", "This vacancy timestamp is invalid.")

    window_check = conn.execute(
        """SELECT 1 FROM dispatch_policy dp WHERE dp.user_id=? AND dp.window_hours IS NOT NULL
           AND (coalesce(?,'')!='instant' OR julianday(?) IS NULL OR julianday(?)<julianday('now')-dp.window_hours/24.0)""",
        (uid, row["publication_precision"], row["posted_at"], row["posted_at"]),
    ).fetchone()
    if window_check:
        raise JobValidationError("ineligible", "This vacancy is outside your configured freshness window.")

    cutoff = row["min_fit_threshold"] if row["min_fit_threshold"] is not None else min_score
    if row["eligibility"] == "ineligible" or row["score"] < cutoff:
        raise JobValidationError("ineligible", "This role is ineligible or below your saved fit cutoff.")
    if row["application_status"] != "FORM_VERIFIED":
        raise JobValidationError("unverified_form", "The employer application form is not verified.")

    already_applied = conn.execute(
        """SELECT 1 FROM applications a WHERE a.user_id=?
           AND (a.job_id=? OR a.url=? OR a.job_id=?
                OR a.job_id=(SELECT stable_id FROM jobs WHERE id=(SELECT legacy_job_id FROM canonical_jobs WHERE job_id=?)))
           AND a.status IN ('applied','submitted','interview','offer','rejected','applying')""",
        (uid, key, row["apply_url"], row["job_id"], row["job_id"]),
    ).fetchone()
    if already_applied:
        raise JobValidationError("duplicate", "You already have an active or submitted application for this role.")

    destination = catalog_target(
        row["ats_provider"],
        row["apply_url"],
        row["ats_tenant"],
        row["ats_job_id"],
        row["board_url"],
    )
    if not destination:
        raise JobValidationError("unverified_form", "This form destination could not be verified.")
    if expected_target and destination != expected_target:
        raise JobValidationError("changed_url", "The employer application URL changed. Re-inspect before applying.")

    job = dict(row)
    job["apply_url"] = destination
    try:
        ADAPTERS[job["ats_provider"]].validate(job)
    except ValueError as exc:
        raise JobValidationError("changed_identity", str(exc)) from exc
    dispatch.check_unique(conn, uid, key, job)
    return job


def auto_preview(job, key):
    """Bind a one-batch permission to a specific role and candidate revision."""
    details = {
        name: job[name]
        for name in (
            "title",
            "company",
            "apply_url",
            "version_name",
            "full_name",
            "email",
            "phone",
            "linkedin_url",
            "github_url",
            "portfolio_url",
        )
    }
    snapshot = [key, job["version"], job["generation"], job["file_hash"], details]
    return {
        "key": key,
        **details,
        "revision": hashlib.sha256(json.dumps(snapshot).encode()).hexdigest(),
    }


def validate_current(conn, task):
    try:
        job = target(conn, task["user_id"], task["job_key"], expected_target=task["target"])
    except JobValidationError as exc:
        if exc.code in ("closed_vacancy", "ineligible", "missing_record") and task["state"] in (
            "queued", "review", "approved", "inspecting", "filling"
        ) and not task["sent_at"]:
            conn.execute(
                "update application_queue set state='cancelled',reason=?,detail=?,approval='',signature='',lease='',updated=unixepoch() where id=? and user_id=?",
                (exc.code, str(exc), task["id"], task["user_id"]),
            )
            dispatch.event(conn, task, "cancelled", str(exc), code=exc.code)
        raise
    if (job["version"], job["generation"], job["apply_url"]) != (
        task["version"],
        task["generation"],
        task["target"],
    ):
        raise JobValidationError(
            "changed_profile",
            "Resume, preferences, or destination changed. Start a fresh review.",
        )
    return job


def queue_action(uid, body, *, claim_inspection=False):
    action = body.get("action")
    if claim_inspection and (action != "inspect" or len(body.get("items", [])) != 1):
        raise ValueError("Choose one inspection.")
    if action in ("reuse", "forget"):
        with get_db_connection() as db:
            db.execute("begin immediate")
            questions.reuse(db, uid, body, suggest_screening_answers)
        return []
    if action == "delete_proof":
        with get_db_connection() as db:
            db.execute("begin immediate")
            row = db.execute(
                "select * from application_queue where user_id=? and job_key=? and state in ('submitted','manual','uncertain','rejected')",
                (uid, body.get("key")),
            ).fetchone()
            if not row:
                raise ValueError("Proof not found.")
            for name in (row["before_png"], row["after_png"]):
                if name and re.fullmatch("[a-f0-9]{32}[.]png", name):
                    (proof_dir(uid) / name).unlink(missing_ok=True)
                    try:
                        from src.storage.object_store import get_object_store

                        get_object_store().delete(f"proofs/{uid}/{name}")
                    except Exception:
                        pass
            db.execute(
                "update application_queue set before_png='',after_png='' where id=?",
                (row["id"],),
            )
            db.execute(
                "update applications set proof_screenshot='' where user_id=? and job_id=?",
                (uid, row["job_key"]),
            )
        return []
    if action in ("pause", "resume"):
        with get_db_connection() as db:
            db.execute(
                "insert into dispatch_policy(user_id,paused) values(?,?) on conflict(user_id) do update set paused=excluded.paused",
                (uid, int(action == "pause")),
            )
        return []
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= BATCH_SIZE:
        raise ValueError(f"Select between one and {BATCH_SIZE} jobs.")
    previews = []
    seen = set()
    remember = {}
    private = {}
    approvals = []
    with get_db_connection() as conn:
        if claim_inspection:
            conn.execute("PRAGMA busy_timeout=120000")
        conn.execute("BEGIN" if action == "preview" else "BEGIN IMMEDIATE")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                raise TypeError("Invalid selection.")
            key = item["key"]
            if key in seen:
                raise ValueError("Choose each job only once.")
            seen.add(key)
            old = conn.execute(
                "SELECT * FROM application_queue WHERE user_id=? AND job_key=?",
                (uid, key),
            ).fetchone()
            if (
                action == "revoke"
                and old
                and old["state"]
                in ("approved", "filling", "sending", "queued", "review", "inspecting")
                and old["sent_at"] is None
            ):
                conn.execute(
                    "update application_queue set state='manual',detail='Approval revoked.',reason='revoked',approval='',lease='',updated=unixepoch() where id=?",
                    (old["id"],),
                )
                dispatch.event(conn, old, "manual", "Approval revoked")
                continue
            if (
                action == "cancel"
                and old
                and old["state"] in ("queued", "review", "approved", "manual")
            ):
                conn.execute("DELETE FROM application_queue WHERE id=?", (old["id"],))
                continue
            if action in ("preview", "automatic", "inspect") and (
                not old or old["state"] == "manual"
            ):
                job = target(conn, uid, key)
                consent = {}
                if action == "preview":
                    previews.append(auto_preview(job, key))
                    continue
                if action == "automatic":
                    revision = auto_preview(job, key)["revision"]
                    if (
                        item.get("confirmed") is not True
                        or item.get("revision") != revision
                    ):
                        raise ValueError(
                            "The role or profile changed. Confirm the current details first."
                        )
                    consent = {"automatic": revision}
                conn.execute(
                    """INSERT INTO application_queue(user_id,job_key,generation,version,target,
                    state,answers,updated) VALUES(?,?,?,?,?,'queued',?,unixepoch())
                    ON CONFLICT(user_id,job_key) DO UPDATE SET state='queued',detail='',form='',answers=excluded.answers,
                    inspection_ms=NULL,attempt_ms=NULL,before_png='',after_png='',
                    generation=excluded.generation,version=excluded.version,target=excluded.target,updated=unixepoch()""",
                    (
                        uid,
                        key,
                        job["generation"],
                        job["version"],
                        job["apply_url"],
                        json.dumps(consent),
                    ),
                )
                row = conn.execute(
                    """update application_queue set attempt=?,lease='',provider=?,approval='',signature='',reason='',review_ms=null,review_at=null,checked_eligibility=0
                    where user_id=? and job_key=? returning *""",
                    (uuid.uuid4().hex, job["ats_provider"], uid, key),
                ).fetchone()
                dispatch.event(conn, row, "queued")
                if claim_inspection:
                    if dispatch.policy(conn, uid)["paused"]:
                        raise ValueError("Queue paused.")
                    task = _claim_row(conn, row, "inspector")
                    if not task:
                        raise ValueError("Provider busy or cooling down.")
                    return task
                continue
            if (
                action != "approve"
                or not old
                or old["state"] != "review"
                or item.get("confirmed") is not True
                or item.get("review") != json.loads(old["form"])["review"]
            ):
                raise ValueError(
                    "Review each form again. A selection is stale or already queued."
                )
            job = validate_current(conn, old)
            if job["eligibility"] != "eligible" and item.get("eligibility") is not True:
                raise ValueError("Confirm eligibility for this role before approving.")
            fields = json.loads(old["form"])["fields"]
            if (
                fields
                and fields[0].get("extended_notice")
                and item.get("read_notice") is not True
            ):
                raise ValueError(
                    "Review the full employer disclosure before approving."
                )
            answers = item.get("answers")
            if not isinstance(answers, list) or len(answers) != len(fields):
                raise ValueError("Check every field.")
            for field, value in zip(fields, answers):
                if (
                    not isinstance(value, str)
                    or len(value) > 4000
                    or (field["type"] == "city" and value and not valid_city(value))
                    or (field["required"] and not value.strip())
                    or (
                        field["type"] == "checkbox"
                        and field["required"]
                        and value != "Yes"
                    )
                    or (field["options"] and value and value not in field["options"])
                    or (
                        field["type"] in ("file", "omit-file")
                        and value != field["value"]
                    )
                ):
                    raise ValueError(
                        "Missing or invalid answer. Review the form again."
                    )
            preflight(job, fields, answers)
            if fields and fields[0].get("extended_notice"):
                old = dict(old)
                old["form"] = json.dumps(
                    {**json.loads(old["form"]), "read_notice": True}
                )
                conn.execute(
                    "update application_queue set form=? where id=? and user_id=?",
                    (old["form"], old["id"], uid),
                )
            selections = item.get("save_answers", [])
            if not isinstance(selections, list) or len(selections) > len(fields):
                raise ValueError("Check the selected private answers.")
            for index in selections:
                if type(index) is not int or not 0 <= index < len(fields):
                    raise ValueError("Invalid private question index.")
                field = fields[index]
                scope = questions.scope(
                    uid, field, job["location"], job["company"], job["country"]
                )
                value = answers[index]
                if scope in private and private[scope] != value:
                    raise ValueError("Conflicting answers to a saved question.")
                questions.save_answer(conn, uid, scope, field, value)
                private[scope] = value
            approvals.append((old, json.dumps(answers)))
            indices = item.get("remember", [])
            if not isinstance(indices, list) or len(indices) > len(fields):
                raise ValueError("Invalid selection of saved answers.")
            for index in indices:
                if type(index) is not int or not 0 <= index < len(fields):
                    raise ValueError("Invalid question index.")
                field = fields[index]
                template = screening_key(field["label"], job["location"])
                choice = answers[index].strip().title()
                if (
                    template not in QUESTIONS
                    or field["type"] not in {"radio", "combobox", "select-one"}
                    or choice not in {"Yes", "No"}
                ):
                    raise ValueError(
                        "Only recognized Yes or No questions can be saved here."
                    )
                if template in remember and remember[template] != choice:
                    raise ValueError("Conflicting answers for the same saved question.")
                remember[template] = choice
            conn.execute(
                "UPDATE application_queue SET state='approved',reason='approved',answers=?,updated=unixepoch() WHERE id=?",
                (json.dumps(answers), old["id"]),
            )
        if remember:
            pref_row = conn.execute(
                "SELECT screening_answers FROM job_preferences WHERE user_id=?",
                (uid,),
            ).fetchone()
            if not pref_row:
                raise ValueError(
                    "Save your profile preferences before remembering answers."
                )
            try:
                existing_answers = json.loads(pref_row["screening_answers"] or "{}")
            except (ValueError, TypeError):
                existing_answers = {}
            if not isinstance(existing_answers, dict):
                existing_answers = {}
            existing_answers.update(remember)
            conn.execute(
                "UPDATE job_preferences SET screening_answers=?, updated_at=datetime('now') WHERE user_id=?",
                (json.dumps(existing_answers), uid),
            )

        for old, answers in approvals:
            job = validate_current(conn, old)
            dispatch.approve(conn, old, job, old["form"], answers)
            conn.execute(
                "update application_queue set checked_eligibility=1,review_ms=1000*(unixepoch()-review_at) where id=?",
                (old["id"],),
            )
            dispatch.event(conn, old, "approved")
    return previews


def suggest_screening_answers(fields, answers, location=""):
    """Suggest private answers for recognized questions during review only."""
    for field in fields:
        if field.get("type") == "city":
            field["value"] = answers.get("current_city", "")
            continue
        key = screening_key(field["label"], location)
        if key in QUESTIONS:
            if field.get("type") not in {"radio", "select-one", "combobox", "text"}:
                continue
            field["screening_prompt"] = QUESTIONS[key]
        value = answers.get(key) if key else None
        if not value or field.get("value"):
            continue
        options = field.get("options") or []
        if options:
            matches = [
                option for option in options if option.casefold() == value.casefold()
            ]
            if key in ("current_salary", "expected_salary") and not matches:
                amount = re.fullmatch(
                    r"([0-9]+(?:[.][0-9]+)?) LPA", value, re.IGNORECASE
                )
                if amount:
                    salary = float(amount[1])
                    for option in options:
                        low = re.fullmatch(
                            r"Less than ([0-9]+) LPA", option, re.IGNORECASE
                        )
                        band = re.fullmatch(
                            r"([0-9]+) *[-–] *([0-9]+) LPA", option, re.IGNORECASE
                        )
                        if (low and salary < int(low[1])) or (
                            band and int(band[1]) <= salary < int(band[2])
                        ):
                            matches.append(option)
            if len(matches) == 1:
                field["value"] = matches[0]
        elif field.get("type") == "text":
            field["value"] = value


def set_application_mode(
    uid: int,
    *,
    mode: str | None = None,
    daily_limit: int | None = None,
    scope: dict | None = None,
    authorize: bool = False,
    revoke: bool = False,
    onboarding_completed: bool | None = None,
):
    """Persist application mode (automatic|manual), daily cap, and scope authorization."""
    if mode is not None and mode not in ("automatic", "manual"):
        raise ValueError("Application mode must be 'automatic' or 'manual'.")
    if daily_limit is not None and not 0 <= int(daily_limit) <= 150:
        raise ValueError("Daily limit must be between 0 and 150.")
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conf = dispatch.policy(conn, uid)
        new_mode = mode or conf.get("application_mode") or "manual"
        new_cap = int(daily_limit) if daily_limit is not None else conf.get("cap", 0)
        new_goal = max(new_cap, conf.get("goal", 150)) if new_cap else conf.get("goal", 150)
        new_scope = json.dumps(scope, sort_keys=True) if scope is not None else (conf.get("auto_scope") or "{}")
        auth_at = conf.get("authorized_at")
        scope_rev = conf.get("scope_revision") or ""
        if revoke or (mode == "manual"):
            auth_at = None
            scope_rev = ""
            # Revoke un-transmitted automatic approvals immediately
            conn.execute(
                """UPDATE application_queue SET state='review',approval='',signature='',lease='',
                   reason='revoked',detail='Automatic authorization revoked. Review manually.',updated=unixepoch()
                   WHERE user_id=? AND state IN ('approved','filling') AND sent_at IS NULL
                   AND json_extract(form,'$.automatic') IS NOT NULL""",
                (uid,),
            )
        elif authorize and new_mode == "automatic":
            auth_at = int(time.time())
            scope_rev = dispatch.digest([uid, new_mode, new_cap, new_scope, auth_at])
        onboard = int(onboarding_completed) if onboarding_completed is not None else int(conf.get("onboarding_completed") or 0)
        conn.execute(
            """INSERT INTO dispatch_policy(user_id,goal,cap,application_mode,auto_scope,authorized_at,scope_revision,onboarding_completed)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                   goal=excluded.goal,
                   cap=excluded.cap,
                   application_mode=excluded.application_mode,
                   auto_scope=excluded.auto_scope,
                   authorized_at=excluded.authorized_at,
                   scope_revision=excluded.scope_revision,
                   onboarding_completed=excluded.onboarding_completed""",
            (uid, new_goal, new_cap, new_mode, new_scope, auth_at, scope_rev, onboard),
        )
        return dispatch.policy(conn, uid)


def auto_enqueue_eligible(uid: int, max_batch: int = BATCH_SIZE) -> list[str]:
    """Queue eligible fresh FORM_VERIFIED roles when Automatic mode is authorized and active."""
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conf = dispatch.policy(conn, uid)
        if conf.get("application_mode") != "automatic" or conf.get("paused") or not conf.get("authorized_at"):
            return []
        used, confirmed = dispatch.totals(conn, uid, conf)
        headroom = min(max_batch, max(0, conf.get("cap", 0) - used), max(0, conf.get("goal", 150) - confirmed))
        if headroom <= 0:
            return []
        from src.utils.config import get_config

        rows = conn.execute(
            """
            SELECT m.job_key
            FROM job_matches m
            JOIN search_runs r ON r.user_id=m.user_id AND r.generation=m.generation
            JOIN canonical_jobs c ON c.job_id=substr(m.job_key,3) AND m.revision=c.updated_at
            LEFT JOIN job_preferences pref ON pref.user_id=m.user_id
            WHERE m.user_id=? AND m.job_key LIKE 'c:%'
              AND c.job_status='OPEN' AND c.application_status='FORM_VERIFIED'
              AND c.ats_provider IN ('greenhouse','lever','ashby','smartrecruiters','personio','pinpoint')
              AND (coalesce(c.expires_at,'')='' OR julianday(c.expires_at)>julianday('now'))
              AND (coalesce(c.posted_at,'')='' OR julianday(c.posted_at)<=julianday('now'))
              AND m.eligibility='eligible'
              AND m.score>=coalesce(pref.min_fit_threshold,?)
              AND NOT EXISTS (SELECT 1 FROM application_queue q WHERE q.user_id=m.user_id AND q.job_key=m.job_key)
              AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.user_id=m.user_id AND a.job_id=m.job_key)
            ORDER BY
              CASE WHEN coalesce(c.publication_precision,'')='instant' AND coalesce(c.posted_at,'')!='' THEN
                CASE
                  WHEN julianday(c.posted_at)>=julianday('now')-1.0/24.0 THEN 0
                  WHEN julianday(c.posted_at)>=julianday('now')-6.0/24.0 THEN 1
                  WHEN julianday(c.posted_at)>=julianday('now')-1.0 THEN 2
                  WHEN julianday(c.posted_at)>=julianday('now')-3.0 THEN 3
                  WHEN julianday(c.posted_at)>=julianday('now')-7.0 THEN 4
                  ELSE 5
                END
              ELSE 6 END ASC,
              m.score DESC, c.job_id ASC
            LIMIT ?
            """,
            (uid, round(get_config().apply.min_match_score * 100, 6), headroom * 10),
        ).fetchall()
        queued_keys: list[str] = []
        for r in rows:
            if len(queued_keys) >= headroom:
                break
            key = r["job_key"]
            try:
                job = target(conn, uid, key)
            except ValueError:
                continue
            ok_scope, _ = dispatch.scope_matches(conf, job)
            if not ok_scope:
                continue
            consent = {"automatic": conf.get("scope_revision") or auto_preview(job, key)["revision"]}
            attempt = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO application_queue(user_id,job_key,generation,version,target,
                   state,answers,provider,attempt,updated) VALUES(?,?,?,?,?,'queued',?,?,?,unixepoch())""",
                (uid, key, job["generation"], job["version"], job["apply_url"], json.dumps(consent), job["ats_provider"], attempt),
            )
            queued_row = conn.execute(
                "SELECT * FROM application_queue WHERE user_id=? AND job_key=?", (uid, key)
            ).fetchone()
            dispatch.event(conn, queued_row, "queued")
            queued_keys.append(key)
        return queued_keys


def replenish_all_automatic(max_per_user: int = BATCH_SIZE) -> dict[int, list[str]]:
    """Continuously enqueue fresh eligible vacancies for every authorized Automatic user."""
    with get_db_connection() as conn:
        user_rows = conn.execute(
            "SELECT user_id FROM dispatch_policy WHERE application_mode='automatic' AND paused=0 AND authorized_at IS NOT NULL"
        ).fetchall()
    results: dict[int, list[str]] = {}
    for row in user_rows:
        uid = int(row["user_id"])
        try:
            queued = auto_enqueue_eligible(uid, max_batch=max_per_user)
            if queued:
                results[uid] = queued
        except Exception:  # noqa: BLE001 - isolate one candidate from others
            continue
    return results


def queue_snapshot(uid, cursor=None):
    """Count all tasks for this user, independent of the recent-history window."""
    from src.storage.db import init_db

    init_db()
    with get_db_connection() as conn:
        conn.execute("BEGIN")
        conf = dispatch.policy(conn, uid)
        used, confirmed = dispatch.totals(conn, uid, conf)
        stats = conn.execute(
            """SELECT
                count(*) FILTER (WHERE state IN ('queued','approved','filling','inspecting',
                    'sending','waiting_email','waiting_email_code')) AS pending,
                count(*) FILTER (WHERE state='review') AS review,
                count(*) FILTER (WHERE state='uncertain') AS uncertain
               FROM application_queue WHERE user_id=?""",
            (uid,),
        ).fetchone()
        boundary = (
            tuple(map(int, cursor.split(".")))
            if cursor and "." in cursor
            else (4, 0, 0)
        )
        rows = conn.execute(
            """SELECT * FROM (
            SELECT CASE WHEN q.state IN ('waiting_email','waiting_email_code') THEN 3
              WHEN q.state='review' THEN 2
              WHEN q.state IN ('queued','approved','inspecting','filling','sending') THEN 1 ELSE 0 END AS priority,
              q.id,q.job_key AS key,q.target,c.location,q.state,q.reason,q.detail,q.before_png,q.after_png,
            q.sent_at,q.review_ms,d.confirmed_at,m.eligibility,
            q.receipt,q.updated,q.inspection_ms,q.attempt_ms,CASE WHEN q.state='review' THEN q.form END AS form,
            c.title,coalesce(co.canonical_name,c.ats_tenant) AS company
            FROM application_queue q LEFT JOIN canonical_jobs c ON c.job_id=substr(q.job_key,3)
            LEFT JOIN companies co ON co.id=c.company_id
            LEFT JOIN dispatch_attempts d on d.attempt=q.attempt and d.user_id=q.user_id
            LEFT JOIN job_matches m on m.job_key=q.job_key and m.user_id=q.user_id
            WHERE q.user_id=?) WHERE (priority,updated,id)<(?,?,?)
            ORDER BY priority DESC,updated DESC,id DESC LIMIT 101""",
            (uid, *boundary),
        )
        tasks = [
            {**dict(r), "form": json.loads(r["form"]) if r["form"] else None}
            for r in rows
        ]
        next_cursor = (
            ".".join(str(tasks[99][k]) for k in ("priority", "updated", "id"))
            if len(tasks) > 100
            else None
        )
        tasks = tasks[:100]
        prefs = conn.execute(
            "SELECT screening_answers FROM job_preferences WHERE user_id=?", (uid,)
        ).fetchone()
        answers = json.loads(prefs[0] or "{}") if prefs else {}
        forms, groups = questions.reviews(conn, uid, answers, suggest_screening_answers)
        saved_answers = questions.list_saved_answers(conn, uid)
        attention_items = [g for g in groups if g["count"] > 0 and (not g["value"] or g.get("reuse_mode") == "ask_every_time")]
        from src.application.states import canonical_state
        for task in tasks:
            if task["form"]:
                task["form"] = forms[task["id"]]
                task["form"]["can_remember"] = bool(prefs)
            task["canonical_state"] = canonical_state(task)
        return {
            "groups": groups,
            "attention_items": attention_items,
            "saved_answers": saved_answers,
            "report": capacity.report(conn, uid, conf, used, confirmed, groups, forms),
            "tasks": tasks,
            "cursor": next_cursor,
            "limits": {**conf, "used": used, "enabled": dispatch.transport_enabled()},
            "progress": {**dict(stats), "verified": confirmed, "goal": conf["goal"]},
        }


def list_tasks(uid):
    return queue_snapshot(uid)["tasks"]


def claim(*, inspect_other_than=None, lane=None, pilot=None):
    if pilot is not None and lane != "sender":
        raise ValueError("Pilot scope requires the sender lane.")
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        stale_where = "state IN ('inspecting','filling','sending','waiting_email','waiting_email_code') AND updated < unixepoch()-600"
        stale_params: list = []
        if pilot:
            stale_where += " AND user_id=?"
            stale_params.append(pilot.uid)
        stale = conn.execute(
            f"""UPDATE application_queue SET state=CASE WHEN state IN ('sending','waiting_email','waiting_email_code') THEN 'uncertain' ELSE 'manual' END,
            lease='',reason='lease_expired',detail='Worker interrupted. Check the employer portal before taking further action.'
            WHERE {stale_where} returning *""",
            tuple(stale_params),
        ).fetchall()
        for row in stale:
            dispatch.event(conn, row, row["state"], row["detail"])
        if pilot is not None:
            pilot.audit(conn)
        clauses = ["q.state in ('queued','approved')", "coalesce(p.paused,0)=0"]
        if lane == "sender":
            clauses.append(
                """NOT EXISTS (
                    SELECT 1 FROM application_queue active_send
                    WHERE active_send.user_id=q.user_id
                      AND active_send.state IN ('filling','sending','waiting_email','waiting_email_code')
                )"""
            )
        params: list = []
        if pilot:
            clauses.append("q.user_id=?")
            params.append(pilot.uid)
        if inspect_other_than is not None:
            clauses.append("(q.state='queued' and instr(lower(q.target),?)!=1)")
            params.append(inspect_other_than)
        if lane is not None:
            clauses.append("q.state=?")
            params.append("approved" if lane == "sender" else "queued")
        where_sql = " AND ".join(clauses)
        # Fair round-robin across user_id so no single candidate starves other active users
        rows = conn.execute(
            f"""
            WITH ranked AS (
                SELECT q.*,
                       (
                           SELECT COUNT(*) FROM application_queue active
                           WHERE active.user_id=q.user_id
                             AND active.state!='queued'
                             AND active.updated>unixepoch()-3600
                       ) AS user_recent_claims,
                       ROW_NUMBER() OVER (
                           PARTITION BY q.user_id
                           ORDER BY (q.state='approved') DESC,
                                    CASE WHEN q.state='queued' THEN (
                                        SELECT COUNT(*) FROM application_queue sampled
                                        WHERE sampled.user_id=q.user_id AND sampled.provider=q.provider
                                          AND sampled.updated>unixepoch()-3600 AND sampled.state!='queued'
                                    ) ELSE 0 END ASC,
                                    q.updated ASC, q.id ASC
                       ) AS user_turn
                FROM application_queue q
                LEFT JOIN dispatch_policy p ON p.user_id=q.user_id
                WHERE {where_sql}
            )
            SELECT * FROM ranked
            ORDER BY (state='approved') DESC, user_recent_claims ASC, user_turn ASC, updated ASC, id ASC
            """,
            tuple(params),
        ).fetchall()
        for row in rows:
            if pilot is not None and not pilot.includes(row):
                continue
            if row["state"] == "approved":
                conf = dispatch.policy(conn, row["user_id"])
                used, confirmed = dispatch.totals(conn, row["user_id"], conf)
                if (
                    not dispatch.transport_enabled()
                    or used >= conf["cap"]
                    or confirmed >= conf["goal"]
                ):
                    continue
            task = _claim_row(conn, row, lane)
            if task:
                return task
        return None


def _claim_row(conn, row, lane):
    host = urlsplit(row["target"]).netloc.lower()
    if getattr(conn, "is_postgres", False):
        locked = conn.execute(
            "SELECT id FROM application_queue WHERE id=? AND state=? FOR UPDATE SKIP LOCKED",
            (row["id"], row["state"]),
        ).fetchone()
        if not locked:
            return None
        # Different queue rows may share a candidate or origin. Row locks alone
        # cannot serialize those checks before the new active state is visible.
        if lane and not conn.execute(
            "SELECT pg_try_advisory_xact_lock(1, hashtext(?))", (host,)
        ).fetchone()[0]:
            return None
        if lane == "sender" and not conn.execute(
            "SELECT pg_try_advisory_xact_lock(CAST(? AS bigint))", (row["user_id"],)
        ).fetchone()[0]:
            return None
    if conn.execute(
        "select 1 from origin_cooldown where origin=? and until_ts>unixepoch()",
        (host,),
    ).fetchone():
        return None
    if lane == "sender" and conn.execute(
        "select 1 from application_queue where user_id=? and state in ('filling','sending','waiting_email','waiting_email_code')",
        (row["user_id"],),
    ).fetchone():
        return None
    if lane:
        origin = "https://" + host + "/"
        if conn.execute(
            "select 1 from application_queue where state in ('inspecting','filling','sending') and instr(target,?)=1",
            (origin,),
        ).fetchone():
            return None
    task = conn.execute(
        """UPDATE application_queue SET state=case state when 'queued' then 'inspecting' else 'filling' end,
        lease=?,updated=unixepoch() WHERE id=? AND state=? returning *""",
        (uuid.uuid4().hex, row["id"], row["state"]),
    ).fetchone()
    if not task:
        return None
    dispatch.event(conn, task, task["state"])
    return task


def change(task, state, detail="", **values):
    if "_started" in task:
        duration = round((time.monotonic() - task["_started"]) * 1000)
        column = "inspection_ms" if task["state"] == "inspecting" else "attempt_ms"
        values[column] = duration
    with get_db_connection() as conn:
        # A large catalog sync may hold the writer lock. Preserve the result
        # already observed in the browser without repeating the operation.
        conn.execute("PRAGMA busy_timeout=120000")
        conn.execute("BEGIN IMMEDIATE")
        if state == "submitted":
            done = conn.execute(
                "select receipt from application_queue where user_id=? and attempt=? and state='submitted'",
                (task["user_id"], task["attempt"]),
            ).fetchone()
            if done and done[0] == values.get("receipt"):
                return
        if state == "manual" and task.get("sent_at"):
            state = "uncertain"
        if state in ("sending", "review", "approved"):
            job = validate_current(conn, task)
            if state == "review":
                values["review_at"] = int(time.time())
            if state == "approved":
                dispatch.approve(conn, task, job, values["form"], values["answers"])
            if state == "sending":
                dispatch.check_approval(task, job)
                approved = json.loads(task["form"])
                if "automatic" in approved:
                    conf = dispatch.policy(conn, task["user_id"])
                    per_job_rev = auto_preview(job, task["job_key"])["revision"]
                    global_ok = (
                        conf.get("application_mode") == "automatic"
                        and bool(conf.get("authorized_at"))
                        and approved["automatic"] == conf.get("scope_revision")
                    )
                    if approved["automatic"] != per_job_rev and not global_ok:
                        raise ValueError("Application details changed since authorization.")
        values["reason"] = dispatch.reason(state, detail)
        if state == "review":
            fields = json.loads(values["form"])["fields"]
            if any(
                f.get("required") and questions.ATTEST.search(f.get("label", ""))
                for f in fields
            ):
                values["reason"] = "consent_needed"
            elif job["eligibility"] != "eligible":
                values["reason"] = "eligibility_unknown"
            elif all(not f.get("required") or f.get("value") for f in fields):
                values["reason"] = "awaiting_approval"
        assignments = "".join(f",{name}=?" for name in values)
        if not conn.execute(
            f"""UPDATE application_queue SET state=?,detail=?,updated=unixepoch(){assignments}
                WHERE id=? AND user_id=? AND state=? AND generation=? AND lease=? AND attempt=?""",
            (
                state,
                detail,
                *values.values(),
                task["id"],
                task["user_id"],
                task["state"],
                task["generation"],
                task["lease"],
                task["attempt"],
            ),
        ).rowcount:
            raise ValueError("Application no longer active.")
        if state == "submitted":
            dispatch.confirm(conn, task, values["receipt"])
        dispatch.event(
            conn,
            task,
            state,
            detail,
            values.get("inspection_ms", values.get("attempt_ms")),
            code=values["reason"],
        )
    task["state"] = state
