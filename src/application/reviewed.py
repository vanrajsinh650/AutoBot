"""Opt-in queue for candidate-reviewed applications. Never retry an uncertain send."""

import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from src.storage.db import get_db_connection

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
    return (
        os.getenv("AUTOBOT_REVIEWED_APPLY") == "1"
        and os.getenv("AUTOBOT_STRICT_AUTH") == "1"
    )


def target(conn, uid, key):
    from src.utils.config import get_config

    row = conn.execute(
        """
        SELECT c.title, coalesce(co.canonical_name,c.ats_tenant) company,c.location,c.apply_url,
               c.ats_provider,c.ats_tenant,c.ats_job_id,b.board_url,m.generation,m.score,r.version,v.file_hash,v.file_path,v.version_name,
               p.full_name,p.email,p.phone,p.linkedin_url,p.github_url,p.portfolio_url
        FROM job_matches m JOIN search_runs r ON r.user_id=m.user_id AND r.generation=m.generation
        JOIN canonical_jobs c ON c.job_id=substr(m.job_key,3) AND m.revision=c.updated_at
        """
        + BOARD_JOIN
        + """
        LEFT JOIN companies co ON co.id=c.company_id
        JOIN resume_versions v ON v.id=r.version AND v.user_id=r.user_id AND v.is_active=1
        JOIN candidate_profiles p ON p.user_id=m.user_id
        LEFT JOIN job_preferences pref ON pref.user_id=m.user_id
        WHERE m.user_id=? AND m.job_key=? AND m.job_key LIKE 'c:%' AND c.job_status='OPEN'
          AND c.application_status='FORM_VERIFIED' AND m.eligibility!='ineligible'
          AND m.score>=coalesce(pref.min_fit_threshold,?)
          AND NOT EXISTS (SELECT 1 FROM applications a WHERE a.user_id=m.user_id
            AND (a.job_id=m.job_key OR a.url=c.apply_url OR a.job_id=c.job_id
                 OR a.job_id=(SELECT stable_id FROM jobs WHERE id=c.legacy_job_id))
            AND a.status IN ('applied','submitted','interview','offer','rejected','applying'))
    """,
        (uid, key, round(get_config().apply.min_match_score * 100, 6)),
    ).fetchone()
    destination = row and catalog_target(
        row["ats_provider"],
        row["apply_url"],
        row["ats_tenant"],
        row["ats_job_id"],
        row["board_url"],
    )
    if not destination:
        raise ValueError(
            "This form is unavailable, already applied to, or outside your saved cutoff."
        )
    job = dict(row)
    job["apply_url"] = destination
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
    job = target(conn, task["user_id"], task["job_key"])
    if (job["version"], job["generation"], job["apply_url"]) != (
        task["version"],
        task["generation"],
        task["target"],
    ):
        raise ValueError(
            "Resume, preferences, or destination changed. Start a fresh review."
        )
    return job


def queue_action(uid, body):
    action = body.get("action")
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 10:
        raise ValueError("Select between one and ten jobs.")
    previews = []
    seen = set()
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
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
            validate_current(conn, old)
            fields = json.loads(old["form"])["fields"]
            answers = item.get("answers")
            if not isinstance(answers, list) or len(answers) != len(fields):
                raise ValueError("Check every field.")
            for field, value in zip(fields, answers):
                if (
                    not isinstance(value, str)
                    or len(value) > 4000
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
            conn.execute(
                "UPDATE application_queue SET state='approved',answers=?,updated=unixepoch() WHERE id=?",
                (json.dumps(answers), old["id"]),
            )

    return previews


def list_tasks(uid):
    with get_db_connection() as conn:
        rows = conn.execute(
            """SELECT q.job_key AS key,q.target,q.state,q.detail,q.before_png,q.after_png,
            q.receipt,q.updated,q.form,c.title,coalesce(co.canonical_name,c.ats_tenant) AS company
            FROM application_queue q LEFT JOIN canonical_jobs c ON c.job_id=substr(q.job_key,3)
            LEFT JOIN companies co ON co.id=c.company_id WHERE q.user_id=?
            ORDER BY q.state IN ('waiting_email','waiting_email_code') DESC,q.state='review' DESC,q.updated DESC,q.id DESC LIMIT 100""",
            (uid,),
        )
        return [
            {
                **dict(r),
                "form": json.loads(r["form"]) if r["state"] == "review" else None,
            }
            for r in rows
        ]


def claim():
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""UPDATE application_queue SET state=CASE state WHEN 'waiting_email_code' THEN 'uncertain' WHEN 'waiting_email' THEN 'uncertain' WHEN 'sending' THEN 'uncertain' ELSE 'manual' END,
            detail='Worker interrupted. Check the employer portal before taking further action.'
            WHERE state IN ('inspecting','filling','sending','waiting_email','waiting_email_code') AND updated < unixepoch()-600""")
        return conn.execute("""UPDATE application_queue SET state=CASE state WHEN 'queued' THEN 'inspecting' ELSE 'filling' END,
            updated=unixepoch() WHERE id=(SELECT id FROM application_queue WHERE state IN ('queued','approved')
            ORDER BY updated,id LIMIT 1) RETURNING *""").fetchone()


def change(task, state, detail="", **values):
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if state in ("sending", "review", "approved"):
            validate_current(conn, task)
        assignments = "".join(f",{name}=?" for name in values)
        if not conn.execute(
            f"""UPDATE application_queue SET state=?,detail=?,updated=unixepoch(){assignments}
                WHERE id=? AND user_id=? AND state=? AND generation=?""",
            (
                state,
                detail,
                *values.values(),
                task["id"],
                task["user_id"],
                task["state"],
                task["generation"],
            ),
        ).rowcount:
            raise ValueError("Application no longer active.")
        if state == "submitted":
            job = validate_current(conn, task)
            conn.execute(
                """INSERT INTO applications(user_id,job_id,job_title,company,location,apply_type,
                match_score,status,url,applied_at,proof_screenshot,notes)
                VALUES(?,?,?,?,?,'reviewed',?,'submitted',?,datetime('now'),?,?)
                ON CONFLICT(user_id,job_id) DO UPDATE SET status='submitted',url=excluded.url,
                applied_at=excluded.applied_at,proof_screenshot=excluded.proof_screenshot,notes=excluded.notes""",
                (
                    task["user_id"],
                    task["job_key"],
                    job["title"],
                    job["company"],
                    job["location"],
                    job["score"] / 100,
                    task["target"],
                    values["after_png"],
                    values["receipt"],
                ),
            )
    task["state"] = state
