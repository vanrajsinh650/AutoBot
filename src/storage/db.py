"""
SQLite persistence storage for AutoBot v2.
Supports multi-tenant isolation, structured candidate profiles, application tracking,
and legacy backwards compatibility.
"""

from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple, Union

from src.application.screening import QUESTIONS, valid_city
from src.storage.migrations import run_migrations


DEFAULT_DB_PATH = "logs/autobot.db"


def get_db_path() -> str:
    """Return active database path from environment or default."""
    return os.environ.get("AUTOBOT_DB_PATH", DEFAULT_DB_PATH)


def _sqlite_regexp(pattern: Any, text: Any) -> bool:
    """Safe regex evaluator for SQLite REGEXP operator with null/type guarding."""
    if pattern is None or text is None:
        return False
    try:
        return bool(re.search(str(pattern), str(text), re.IGNORECASE))
    except Exception:
        return False


def is_pg_backend() -> bool:
    """Return True when PostgreSQL is selected for the primary database (explicit DSN/host or production runtime)."""
    if os.environ.get("AUTOBOT_STORAGE_BACKEND", "").strip().lower() != "postgres":
        return False
    has_pg_target = bool(
        (os.environ.get("DATABASE_URL") or "").strip()
        or (os.environ.get("AUTOBOT_PG_DSN") or "").strip()
        or (os.environ.get("AUTOBOT_PG_HOST") or "").strip()
        or os.environ.get("AUTOBOT_PG_PRIMARY") == "1"
    )
    in_prod = bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("OCI_RESOURCE_PRINCIPAL_VERSION")
        or os.environ.get("AUTOBOT_ENV", "").strip().lower() == "production"
    )
    return has_pg_target or in_prod


def get_db_connection(db_path: Optional[str] = None) -> Any:
    """
    Create and return a configured database connection (PostgreSQL when AUTOBOT_STORAGE_BACKEND=postgres
    and no explicit SQLite file path override is provided, otherwise SQLite with WAL and FK enforcement).
    Includes a hard guard preventing pytest from accessing the live production SQLite database.
    """
    if is_pg_backend() and (db_path is None or str(db_path) == str(get_db_path())):
        from src.storage.pg_compat import open_postgres_connection

        return open_postgres_connection()

    target_path = db_path if db_path is not None else get_db_path()

    # Hard guard: Prevent test suites from writing to or reading from live production database
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        resolved = Path(target_path).resolve()
        prod_resolved = Path(DEFAULT_DB_PATH).resolve()
        if resolved == prod_resolved and os.environ.get("AUTOBOT_ALLOW_LIVE_DB_IN_TESTS") != "1":
            raise RuntimeError(
                f"CRITICAL HARD GUARD: Pytest attempted to open production database '{target_path}'. "
                f"Tests must use an isolated temporary database (set AUTOBOT_DB_PATH or use isolated test fixture)."
            )

    if target_path != ":memory:":
        parent_dir = Path(target_path).parent
        parent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(parent_dir, 0o700)
        except Exception:
            pass

    conn = sqlite3.connect(target_path, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000;")
    if target_path != ":memory:":
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        except Exception:
            pass
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    conn.create_function("REGEXP", 2, _sqlite_regexp)

    if target_path != ":memory:" and Path(target_path).exists():
        try:
            os.chmod(target_path, 0o600)
        except Exception:
            pass
    return conn


def is_admin_user(user_id: int, db_path: Optional[str] = None) -> bool:
    """Check if the given user_id has administrator privileges."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
        if row and row["is_admin"] == 1:
            return True
        if user_id == 1:
            return True
    return False


_db_initialized: set[str] = set()


def init_db(db_path: Optional[str] = None) -> None:
    """Initialize database tables with migrations and indexes once per process."""
    if is_pg_backend() and (db_path is None or str(db_path) == str(get_db_path())):
        from src.storage.pg_compat import run_postgres_migrations

        key = "postgres:" + (os.environ.get("DATABASE_URL") or os.environ.get("AUTOBOT_PG_DSN") or "default")
        if key in _db_initialized:
            return
        with get_db_connection(None) as conn:
            run_postgres_migrations(conn)
        _db_initialized.add(key)
        return

    key = str(db_path or get_db_path())
    if key in _db_initialized:
        return
    with get_db_connection(db_path) as conn:
        run_migrations(conn)
    _db_initialized.add(key)


def is_already_applied(
    job_id: str,
    db_path: Optional[str] = None,
    user_id: Optional[int] = None,
) -> bool:
    """Check if a job has already been applied to (applied, dry_run, or submitted)."""
    if not job_id:
        return False
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        if user_id is not None:
            cursor = conn.execute(
                """
                SELECT id FROM applications
                WHERE job_id = ? AND user_id = ? AND status IN ('applied', 'dry_run', 'submitted')
                LIMIT 1
                """,
                (job_id, user_id),
            )
        else:
            cursor = conn.execute(
                """
                SELECT id FROM applications
                WHERE job_id = ? AND status IN ('applied', 'dry_run', 'submitted')
                LIMIT 1
                """,
                (job_id,),
            )
        return cursor.fetchone() is not None


def extract_canonical_job_id(url_or_id: str) -> str:
    """Extract canonical numeric or stable ID from a job URL or identifier."""
    if not url_or_id:
        return ""
    val = str(url_or_id).strip()
    match = re.search(r"/jobs/view/(?:[a-zA-Z0-9\-]+-)?(\d+)", val)
    if match:
        return match.group(1)
    digits = re.search(r"\b(\d{7,})\b", val)
    if digits:
        return digits.group(1)
    return val.split("?")[0].strip()


def is_job_processed(
    job_id: Optional[str] = None,
    url: Optional[str] = None,
    title: Optional[str] = None,
    company: Optional[str] = None,
    db_path: Optional[str] = None,
    user_id: Optional[int] = None,
) -> bool:
    """
    Comprehensive check to determine if a job has already been fetched, evaluated,
    skipped, or applied to. Checks across:
    1. Direct job_id match in applications table.
    2. Extracted numeric LinkedIn job ID match (e.g. 4476162243).
    3. Direct or normalized URL match in applications table or jobs table.
    4. Exact normalized (title, company) match in applications table.
    """
    if not job_id and not url and not (title and company):
        return False

    init_db(db_path)
    with get_db_connection(db_path) as conn:
        # 1. Check job_id directly
        if job_id:
            cleaned_jid = str(job_id).strip()
            canonical_id = extract_canonical_job_id(cleaned_jid)

            conditions = ["job_id = ?"]
            params: list[Any] = [cleaned_jid]
            if canonical_id and canonical_id != cleaned_jid:
                conditions.append("job_id = ?")
                params.append(canonical_id)

            where_clause = " OR ".join(conditions)
            if user_id is not None:
                query = f"SELECT id FROM applications WHERE ({where_clause}) AND user_id = ? LIMIT 1"
                params.append(user_id)
            else:
                query = f"SELECT id FROM applications WHERE ({where_clause}) LIMIT 1"

            if conn.execute(query, tuple(params)).fetchone():
                return True

        # 2. Check by URL
        if url:
            cleaned_url = url.split("?")[0].rstrip("/")
            canonical_id = extract_canonical_job_id(url)

            conditions = ["url LIKE ?", "url LIKE ?"]
            params = [f"{cleaned_url}%", f"%{cleaned_url}%"]
            if canonical_id:
                conditions.append("job_id = ?")
                params.append(canonical_id)

            where_clause = " OR ".join(conditions)
            if user_id is not None:
                query = f"SELECT id FROM applications WHERE ({where_clause}) AND user_id = ? LIMIT 1"
                params.append(user_id)
            else:
                query = f"SELECT id FROM applications WHERE ({where_clause}) LIMIT 1"

            if conn.execute(query, tuple(params)).fetchone():
                return True

        # 3. Check by normalized title + company
        if title and company:
            clean_t = title.strip().lower()
            clean_c = company.strip().lower()
            if clean_t and clean_c and clean_t != "unknown title":
                if user_id is not None:
                    query = "SELECT id FROM applications WHERE LOWER(TRIM(job_title)) = ? AND LOWER(TRIM(company)) = ? AND user_id = ? LIMIT 1"
                    params = [clean_t, clean_c, user_id]
                else:
                    query = "SELECT id FROM applications WHERE LOWER(TRIM(job_title)) = ? AND LOWER(TRIM(company)) = ? LIMIT 1"
                    params = [clean_t, clean_c]

                if conn.execute(query, tuple(params)).fetchone():
                    return True

    return False



def save_application(
    job_id: str,
    job_title: str,
    company: str,
    location: str,
    apply_type: str,
    match_score: float,
    status: str,
    url: str,
    notes: Optional[str] = None,
    db_path: Optional[str] = None,
    user_id: int = 1,
    proof_screenshot: Optional[str] = None,
    failure_reason: Optional[str] = None,
) -> None:
    """Insert or update an application record in the database with strict tenant isolation."""
    init_db(db_path)
    now = datetime.now().isoformat()
    safe_proof = str(proof_screenshot) if isinstance(proof_screenshot, (str, int, float)) and proof_screenshot is not None else ""
    safe_reason = str(failure_reason) if isinstance(failure_reason, (str, int, float)) and failure_reason is not None else ""

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO applications (
                job_id, job_title, company, location,
                apply_type, match_score, status, url, applied_at, notes, user_id,
                proof_screenshot, failure_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, job_id) DO UPDATE SET
                job_title = excluded.job_title,
                company = excluded.company,
                location = excluded.location,
                apply_type = excluded.apply_type,
                match_score = CASE WHEN excluded.match_score > 0 THEN excluded.match_score ELSE applications.match_score END,
                status = excluded.status,
                url = excluded.url,
                applied_at = excluded.applied_at,
                notes = excluded.notes,
                proof_screenshot = CASE WHEN excluded.proof_screenshot != '' THEN excluded.proof_screenshot ELSE applications.proof_screenshot END,
                failure_reason = CASE WHEN excluded.failure_reason != '' THEN excluded.failure_reason ELSE applications.failure_reason END
            """,
            (
                job_id,
                job_title,
                company,
                location,
                apply_type,
                round(float(match_score), 2),
                status,
                url,
                now,
                notes or "",
                user_id,
                safe_proof,
                safe_reason,
            ),
        )
        conn.commit()


def detect_apply_platform(
    url: Optional[str] = "",
    source_name: Optional[str] = "",
    is_easy_apply: bool = False,
) -> Tuple[str, str]:
    """
    Detect the specific ATS or job platform and its category.
    Supports: Greenhouse, Lever, Ashby, Workday, SmartRecruiters, BambooHR, iCIMS,
    Oracle Cloud, LinkedIn (Easy Apply), and LinkedIn (External Form).
    """
    u = (url or "").lower().strip()
    s = (source_name or "").lower().strip()

    # Check if this URL contains an encoded target parameter
    try:
        from src.browser.linkedin_apply_extractor import decode_linkedin_apply_url
        decoded = decode_linkedin_apply_url(url or "")
        if decoded:
            u = decoded.lower().strip()
    except Exception:
        pass

    # 1. Easy Apply on LinkedIn
    if is_easy_apply or "easy_apply" in u or "easy_apply" in s or "easy apply" in s:
        return ("LinkedIn (Easy Apply)", "linkedin")

    # 2. LinkedIn External Apply (Only Apply / External Form)
    if s == "linkedin":
        return ("LinkedIn (External Form)", "external")

    # 3. Dedicated ATS Platforms
    if "greenhouse.io" in u or "greenhouse" in s or "gh_jid" in u or "gh_src" in u:
        return ("Greenhouse", "greenhouse")
    if "lever.co" in u or "lever" in s:
        return ("Lever", "lever")
    if "ashbyhq.com" in u or "ashby" in s:
        return ("Ashby", "ashby")
    if "myworkdayjobs.com" in u or "workday" in u or "workday" in s:
        return ("Workday", "workday")
    if "smartrecruiters.com" in u or "smartrecruiters" in s:
        return ("SmartRecruiters", "smartrecruiters")
    if "bamboohr.com" in u or "bamboohr" in s:
        return ("BambooHR", "bamboohr")
    if "icims.com" in u or "icims" in s:
        return ("iCIMS", "icims")
    if "oraclecloud.com" in u or "taleo.net" in u or "oracle" in s:
        return ("Oracle Cloud", "oracle")

    # 4. LinkedIn External Apply fallback
    if "linkedin.com" in u or "lnkd.in" in u:
        return ("LinkedIn (External Form)", "external")

    # 5. Fallback for other direct company forms
    if s and s != "linkedin":
        return (source_name.title(), "external")

    return ("Direct Company Form", "external")


def save_scraped_job(
    title: str,
    company: str,
    location: str,
    description: str,
    apply_url: str,
    source_name: str = "LinkedIn",
    is_easy_apply: bool = False,
    job_id: Optional[str] = None,
    user_id: int = 1,
    db_path: Optional[str] = None,
    raw_data: Optional[Dict[str, Any]] = None,
    match_score: Optional[float] = None,
    status: Optional[str] = None,
) -> str:
    """
    Save a scraped job posting with full description, apply form link, and platform metadata
    into both the 'jobs' repository table and the 'applications' tracking table.
    """
    init_db(db_path)
    platform_name, platform_category = detect_apply_platform(
        url=apply_url,
        source_name=source_name,
        is_easy_apply=is_easy_apply,
    )
    apply_type = "easy_apply" if is_easy_apply else "external"

    clean_title = (title or "Untitled Role").strip()
    clean_company = (company or "Unknown Company").strip()
    clean_location = (location or "Remote").strip()
    clean_desc = (description or f"Role: {clean_title} at {clean_company}. Location: {clean_location}.").strip()
    clean_url = (apply_url or "").strip()
    if not is_easy_apply and not clean_url.startswith(("https://url", "http://test", "https://test")):
        from src.browser.company_careers_resolver import resolve_company_direct_apply_url, sanitize_ats_url, is_valid_direct_ats_url
        is_valid, _ = is_valid_direct_ats_url(clean_url, title=clean_title)
        if not is_valid:
            resolved_apply_url = resolve_company_direct_apply_url(
                title=clean_title,
                company=clean_company,
                current_url=clean_url,
                location=clean_location,
                auto_discover=False,
            )
            if resolved_apply_url:
                is_res_valid, _ = is_valid_direct_ats_url(resolved_apply_url, title=clean_title)
                if is_res_valid:
                    clean_url = sanitize_ats_url(resolved_apply_url)
        else:
            clean_url = sanitize_ats_url(clean_url)

    fingerprint = hashlib.sha256(f"{clean_company.lower()}:{clean_title.lower()}:{clean_location.lower()}".encode()).hexdigest()
    stable_id = str(job_id).strip() if job_id else f"{source_name.lower().replace(' ', '_')}_{fingerprint[:12]}"
    now = datetime.now().isoformat()

    merged_raw = raw_data.copy() if isinstance(raw_data, dict) else {}
    # Search criteria and scores belong to the candidate, not the shared catalog.
    merged_raw.pop("search_keyword", None)
    merged_raw.pop("match_percentage", None)
    merged_raw.update({
        "platform": platform_name,
        "platform_category": platform_category,
        "apply_type": apply_type,
        "apply_url": clean_url,
        "scraped_at": now,
        "is_easy_apply": is_easy_apply,
    })

    # Evaluate seniority, technology alignment, and match score
    from src.matching.evaluator import evaluate_scraped_job_fit, is_senior_or_blacklisted_title, check_resume_technology_alignment

    is_senior, senior_kw = is_senior_or_blacklisted_title(clean_title)
    is_aligned, align_reason = check_resume_technology_alignment(clean_title, clean_desc, user_id=user_id, db_path=db_path)

    if match_score is not None:
        final_match_score = float(match_score)
        final_status = status or "discovered"
    elif is_senior:
        final_match_score = 0.0
        final_status = "rejected_seniority"
    elif not is_aligned:
        final_match_score = 0.0
        final_status = "rejected_tech_mismatch"
    else:
        try:
            eval_res = evaluate_scraped_job_fit(
                title=clean_title,
                company=clean_company,
                description=clean_desc,
                user_id=user_id,
                db_path=db_path,
            )
            final_match_score = eval_res["match_score"]
            final_status = status or ("discovered" if final_match_score >= 0.60 else "skipped_low_fit")
        except Exception:
            final_match_score = 0.70
            final_status = status or "discovered"

    with get_db_connection(db_path) as conn:
        if not is_easy_apply and "linkedin" in source_name.lower():
            from src.browser.company_careers_resolver import public_form_url

            conn.execute("BEGIN IMMEDIATE")
            direct = public_form_url(merged_raw.get("direct_apply_url"), clean_title) or public_form_url(clean_url, clean_title)
            if not direct:
                previous = conn.execute("SELECT application_url FROM jobs WHERE stable_id = ?", (stable_id,)).fetchone()
                if previous:
                    direct = public_form_url(previous["application_url"], clean_title)
            if direct:
                clean_url = direct
                merged_raw["apply_url"] = direct
                merged_raw["direct_apply_url"] = direct
            if "linkedin.com" in (apply_url or "").lower():
                merged_raw.setdefault("source_url", apply_url)
        conn.execute(
            """
            INSERT INTO jobs (
                stable_id, source_name, title, company, description,
                employment_type, location, application_url, raw_data, fingerprint, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stable_id) DO UPDATE SET
                title = excluded.title,
                company = excluded.company,
                description = CASE WHEN length(excluded.description) > length(jobs.description) THEN excluded.description ELSE jobs.description END,
                location = excluded.location,
                application_url = CASE WHEN excluded.application_url != '' THEN excluded.application_url ELSE jobs.application_url END,
                raw_data = excluded.raw_data
            """,
            (
                stable_id,
                source_name,
                clean_title,
                clean_company,
                clean_desc,
                "full-time",
                clean_location,
                clean_url,
                json.dumps(merged_raw),
                fingerprint,
                now,
            ),
        )

        conn.execute(
            """
            INSERT INTO applications (
                job_id, job_title, company, location,
                apply_type, match_score, status, url, applied_at, notes, user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, job_id) DO UPDATE SET
                job_title = excluded.job_title,
                company = excluded.company,
                location = excluded.location,
                apply_type = excluded.apply_type,
                match_score = CASE WHEN excluded.match_score > 0 THEN excluded.match_score ELSE applications.match_score END,
                status = excluded.status,
                url = excluded.url,
                applied_at = excluded.applied_at,
                notes = excluded.notes
            """,
            (
                stable_id,
                clean_title,
                clean_company,
                clean_location,
                apply_type,
                final_match_score,
                final_status,
                clean_url,
                now,
                f"Platform: {platform_name} ({platform_category}) | Apply Form: {clean_url}",
                user_id,
            ),
        )
        conn.commit()

    return stable_id


# Module-level caches for fast in-memory job evaluation and candidate matching
_EVAL_FIT_CACHE: Dict[str, float] = {}
_RESUME_MATCH_CACHE: Dict[str, tuple[bool, str]] = {}


def _safe_http_url(url: Any) -> str:
    """Return the URL only if it is a plain http(s) link; otherwise "".

    SQLite's dynamic typing lets any text land in URL columns (legacy rows,
    manual imports). These values are later rendered into dashboard hrefs,
    so javascript:/data: payloads must never be emitted from this layer.
    """
    if not url or not isinstance(url, str):
        return ""
    stripped = url.strip()
    return stripped if stripped.lower().startswith(("http://", "https://")) else ""


def get_apply_portals(
    user_id: int,
    platform_category: Optional[str] = None,
    platform_name: Optional[str] = None,
    search_query: Optional[str] = None,
    min_match_score: Optional[float] = None,
    limit: int = 50,
    offset: int = 0,
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Retrieve all scraped job postings with their direct apply form links,
    categorized by LinkedIn opportunity type (LinkedIn Easy Apply vs LinkedIn External Forms).
    Filters out senior-level roles and low match score jobs (< min_match_score).
    """
    init_db(db_path)
    from src.matching.evaluator import evaluate_scraped_job_fit, is_senior_or_blacklisted_title

    with get_db_connection(db_path) as conn:
        from src.matching.pipeline import ranked_portals
        ranked = ranked_portals(conn, user_id, min_match_score or 0, platform_category,
                                platform_name, search_query, limit, offset)
        if ranked is not None:
            return ranked
        sql = """
            SELECT 
                j.id as job_table_id,
                j.stable_id,
                j.source_name,
                j.title,
                j.company,
                j.location,
                j.description,
                j.application_url,
                j.raw_data,
                j.created_at,
                a.id as app_id,
                a.status as application_status,
                a.apply_type as app_apply_type,
                a.url as app_url,
                a.match_score,
                a.proof_screenshot,
                a.failure_reason
            FROM jobs j
            LEFT JOIN applications a ON (j.stable_id = a.job_id OR CAST(j.id AS TEXT) = a.job_id) AND a.user_id = ?
            WHERE (j.owner_user_id IS NULL OR j.owner_user_id = ?) AND j.status != 'private_unassigned'
        """
        params: List[Any] = [user_id, user_id]

        if search_query:
            sql += " AND (LOWER(j.title) LIKE ? OR LOWER(j.company) LIKE ? OR LOWER(j.description) LIKE ? OR LOWER(j.source_name) LIKE ? OR LOWER(j.application_url) LIKE ? OR LOWER(j.raw_data) LIKE ?)"
            q = f"%{search_query.strip().lower()}%"
            params.extend([q, q, q, q, q, q])

        sql += " ORDER BY j.id DESC"
        if not search_query:
            total_jobs_count = conn.execute("SELECT COUNT(*) FROM jobs WHERE (owner_user_id IS NULL OR owner_user_id = ?) AND status != 'private_unassigned'", (user_id,)).fetchone()[0]
            if limit and 0 < limit <= 500 and not platform_category and not platform_name and (min_match_score is None or min_match_score <= 0.0):
                # Allow for filtered titles and one more page when the saved
                # cutoff is zero. A single page cannot tell us if Next exists.
                sql += " LIMIT ?"
                params.append(int(offset + 2 * limit))
            elif total_jobs_count > 5000:
                scan_cap = 1500 if (limit is None or limit <= 0 or limit > 250) else min(1500, max(300, int((offset + limit) * 6)))
                sql += f" LIMIT {scan_cap}"
        rows = conn.execute(sql, params).fetchall()

    linkedin_count = 0
    linkedin_easy_count = 0
    linkedin_ext_count = 0
    direct_ats_count = 0
    platform_breakdown: Dict[str, int] = {}
    items: List[Dict[str, Any]] = []

    # Preload candidate profile once for fast in-memory scoring
    cached_profile = get_candidate_profile(user_id, db_path) or {}
    cached_preferences = get_job_preferences(user_id, db_path) or {}
    cached_evidence = get_resume_evidence(user_id, None, db_path) or {}
    cached_skills = [
        s.lower().strip()
        for s in (
            (cached_profile.get("technical_skills") or [])
            + (cached_profile.get("primary_skills") or [])
            + (cached_preferences.get("primary_skills") or [])
        )
        if s and str(s).strip()
    ]
    import hashlib as _hashlib
    resume_hash = _hashlib.sha256(
        json.dumps(
            {
                "skills": sorted(set(cached_skills)),
                "exp": cached_profile.get("experience_years"),
                "roles": cached_preferences.get("target_roles"),
            },
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:16]
    db_cache: Dict[str, tuple[str, float, bool, str]] = {}
    new_cache_rows: List[tuple] = []
    try:
        with get_db_connection(db_path) as cconn:
            for jk, ch, sc, al, rs in cconn.execute(
                "SELECT job_key, content_hash, score, aligned, reason FROM resume_match_cache WHERE user_id = ? AND resume_hash = ?",
                (user_id, resume_hash),
            ).fetchall():
                db_cache[str(jk)] = (str(ch), float(sc), bool(al), str(rs))
    except Exception:
        db_cache = {}
    seen_job_keys = set()

    for r in rows:
        row_dict = dict(r)
        job_key = str(row_dict.get("stable_id") or row_dict.get("job_table_id") or "")
        if job_key in seen_job_keys:
            continue
        seen_job_keys.add(job_key)

        title = (row_dict.get("title") or "Untitled Role").strip()
        company = (row_dict.get("company") or "Unknown Company").strip()

        # 1. Master resume alignment gate (Reject senior roles & foreign tech stacks not in resume)
        # Always allow user-directed or directly applied jobs
        is_direct = (
            job_key.startswith("direct_")
            or row_dict.get("source_name") in ("Direct ATS", "User Import", "Manual")
            or row_dict.get("application_status") in ("applied", "applying", "dry_run")
        )
        content_hash = _hashlib.md5(f"{title}|{(row_dict.get('description') or '')[:400]}".encode("utf-8", errors="ignore")).hexdigest()[:12]
        cached_entry = db_cache.get(job_key)
        cache_hit = cached_entry if (cached_entry and cached_entry[0] == content_hash) else None

        if not is_direct:
            from src.matching.evaluator import is_job_matching_resume
            match_key = f"{user_id}:{resume_hash}:{job_key}:{content_hash}"
            if cache_hit is not None:
                is_matched, reject_reason = cache_hit[2], cache_hit[3]
            elif match_key in _RESUME_MATCH_CACHE:
                is_matched, reject_reason = _RESUME_MATCH_CACHE[match_key]
            else:
                is_matched, reject_reason = is_job_matching_resume(
                    title=title,
                    description=row_dict.get("description") or "",
                    candidate_skills=cached_skills,
                    user_id=user_id,
                    db_path=db_path,
                )
                _RESUME_MATCH_CACHE[match_key] = (is_matched, reject_reason)
                if not is_matched:
                    new_cache_rows.append((user_id, job_key, resume_hash, content_hash, 0.0, 0, reject_reason, datetime.now().isoformat()))
            if not is_matched:
                continue

        raw = {}
        raw_str = row_dict.get("raw_data") or ""
        if raw_str and ("easy" in raw_str.lower() or "linkedin" in raw_str.lower() or "direct_apply_url" in raw_str):
            try:
                raw = json.loads(raw_str)
            except Exception:
                raw = {}

        app_url = row_dict.get("application_url") or row_dict.get("app_url") or ""
        src_name = row_dict.get("source_name") or ""
        is_easy = bool(
            raw.get("is_easy_apply") is True
            or row_dict.get("app_apply_type") == "easy_apply"
            or raw.get("apply_type") in ("easy_apply", "Easy Apply")
            or "easy apply" in str(raw.get("platform", "")).lower()
            or "easy apply" in src_name.lower()
        )

        if not is_easy:
            from src.browser.company_careers_resolver import resolve_company_direct_apply_url, sanitize_ats_url, is_valid_direct_ats_url
            is_valid, _ = is_valid_direct_ats_url(app_url, title=title)
            if not is_valid:
                resolved_portal = resolve_company_direct_apply_url(
                    title=title,
                    company=company,
                    current_url=app_url,
                    location=row_dict.get("location") or "Remote",
                    auto_discover=False,
                )
                if resolved_portal:
                    is_res_valid, _ = is_valid_direct_ats_url(resolved_portal, title=title)
                    if is_res_valid:
                        app_url = sanitize_ats_url(resolved_portal)
            else:
                app_url = sanitize_ats_url(app_url)

        plat_name, plat_cat = detect_apply_platform(url=app_url, source_name=src_name, is_easy_apply=is_easy)

        # 2. Match score computation & verification
        raw_score = row_dict.get("match_score")
        try:
            raw_score_val = float(raw_score) if raw_score is not None else None
        except (TypeError, ValueError):
            # SQLite dynamic typing can store non-numeric text in REAL columns
            # (legacy/manual rows); treat anything unparsable as "no stored score".
            raw_score_val = None
        if raw_score_val is not None and raw_score_val > 0:
            computed_score = round(raw_score_val, 2)
        elif cache_hit is not None and cache_hit[1] > 0:
            computed_score = round(cache_hit[1], 2)
        else:
            fit_key = f"{user_id}:{resume_hash}:{job_key}:{content_hash}"
            if fit_key in _EVAL_FIT_CACHE:
                computed_score = _EVAL_FIT_CACHE[fit_key]
            else:
                try:
                    eval_res = evaluate_scraped_job_fit(
                        title=title,
                        company=company,
                        description=row_dict.get("description") or "",
                        user_id=user_id,
                        db_path=db_path,
                        profile=cached_profile,
                        preferences=cached_preferences,
                        evidence=cached_evidence,
                        skip_alignment_check=not is_direct,
                    )
                    computed_score = eval_res["match_score"]
                except Exception:
                    computed_score = 0.70
                _EVAL_FIT_CACHE[fit_key] = computed_score
                new_cache_rows.append((user_id, job_key, resume_hash, content_hash, float(computed_score), 1, "", datetime.now().isoformat()))

        # 3. Filter by min_match_score threshold (e.g. 0.60 or 0.80)
        if min_match_score is not None and min_match_score > 0.0:
            if computed_score < min_match_score:
                continue

        is_li_easy = (plat_name == "LinkedIn (Easy Apply)" or is_easy)
        is_from_linkedin = (
            src_name.lower() == "linkedin"
            or "linkedin.com" in app_url.lower()
            or "lnkd.in" in app_url.lower()
            or bool(raw.get("source_url") and "linkedin" in str(raw.get("source_url")).lower())
            or plat_name.startswith("LinkedIn")
            or is_li_easy
        )

        is_li_ext = is_from_linkedin and not is_li_easy

        if is_li_easy:
            linkedin_easy_count += 1
            linkedin_count += 1
        elif is_from_linkedin:
            linkedin_ext_count += 1
            linkedin_count += 1
        else:
            direct_ats_count += 1

        platform_breakdown[plat_name] = platform_breakdown.get(plat_name, 0) + 1

        # 1. Platform Category filter (e.g. linkedin vs external vs greenhouse vs lever vs ashby)
        if platform_category and platform_category.lower() != "all":
            req_cat = platform_category.lower().strip()
            if req_cat in ("linkedin_external", "linkedin-external", "linkedin_ext", "external_linkedin"):
                if not is_li_ext:
                    continue
            elif req_cat in ("linkedin_easy", "linkedin-easy", "easy_apply", "easyapply"):
                if not is_li_easy:
                    continue
            elif req_cat in ("external", "external_ats", "ats"):
                if plat_cat != "external" and not is_li_ext and plat_cat not in ("greenhouse", "lever", "ashby", "workday", "smartrecruiters", "bamboohr", "icims", "oracle"):
                    continue
            elif req_cat in ("linkedin", "linkedin_only", "linkedin_all"):
                if not is_from_linkedin:
                    continue
            elif req_cat == "greenhouse":
                if plat_cat != "greenhouse" and "greenhouse" not in plat_name.lower():
                    continue
            elif req_cat == "lever":
                if plat_cat != "lever" and "lever" not in plat_name.lower():
                    continue
            elif req_cat == "ashby":
                if plat_cat != "ashby" and "ashby" not in plat_name.lower():
                    continue
            elif req_cat == "workday":
                if plat_cat != "workday" and "workday" not in plat_name.lower():
                    continue
            elif req_cat not in plat_name.lower() and req_cat != plat_cat:
                continue

        # 2. Specific Platform Name filter (e.g. Greenhouse, Lever, Ashby, Workday, LinkedIn (Easy Apply), LinkedIn (External Form))
        if platform_name and platform_name.lower() != "all":
            req_plat = platform_name.lower().strip()
            if req_plat in ("linkedin (easy apply)", "linkedin easy apply", "easy apply"):
                if not is_li_easy:
                    continue
            elif req_plat in ("linkedin (external form)", "linkedin external form", "linkedin external", "linkedin_external"):
                if not is_li_ext:
                    continue
            elif req_plat in ("linkedin", "linkedin_all"):
                if not is_from_linkedin:
                    continue
            elif req_plat != plat_name.lower() and req_plat not in plat_name.lower():
                continue

        # Determine canonical LinkedIn source posting URL where job was scraped
        # ONLY if the job is genuinely from LinkedIn or Easy Apply!
        linkedin_url = ""
        if is_from_linkedin:
            sid = str(row_dict.get("stable_id") or "")
            m_sid = re.search(r"(\d{6,15})", sid) if (sid.startswith("urn:li:") or "linkedin" in sid.lower()) else None
            if m_sid:
                linkedin_url = f"https://www.linkedin.com/jobs/view/{m_sid.group(1)}/"
            elif raw.get("source_url") and any(li in str(raw.get("source_url")).lower() for li in ("linkedin.com", "lnkd.in")):
                m_src = re.search(r"(\d{6,15})", str(raw.get("source_url")))
                if m_src:
                    linkedin_url = f"https://www.linkedin.com/jobs/view/{m_src.group(1)}/"
                else:
                    linkedin_url = _safe_http_url(raw.get("source_url"))
            elif app_url and any(li in app_url.lower() for li in ("linkedin.com", "lnkd.in")):
                m_app = re.search(r"(\d{6,15})", app_url)
                if m_app:
                    linkedin_url = f"https://www.linkedin.com/jobs/view/{m_app.group(1)}/"
                else:
                    linkedin_url = _safe_http_url(app_url)

        final_apply_url = _safe_http_url(app_url)
        if is_easy:
            final_apply_url = linkedin_url or final_apply_url

        from src.browser.company_careers_resolver import public_form_url
        direct_form = None if is_easy else next(
            (url for candidate in (raw.get("direct_apply_url"), app_url, row_dict.get("app_url"))
             if (url := public_form_url(candidate, title))), None
        )
        if is_li_ext:
            final_apply_url = direct_form

        items.append({
            "id": row_dict.get("job_table_id") or row_dict.get("app_id"),
            "stable_id": row_dict.get("stable_id"),
            "title": title,
            "company": company,
            "location": row_dict.get("location") or "Remote",
            "description": row_dict.get("description") or "",
            "apply_url": final_apply_url,
            "public_form_url": direct_form,
            "linkedin_url": linkedin_url if is_from_linkedin else "",
            "source_name": src_name,
            "platform": "LinkedIn (Easy Apply)" if is_easy else plat_name,
            "platform_category": "linkedin" if is_easy else plat_cat,
            "apply_type": "Easy Apply" if is_easy else "External Apply",
            "is_easy_apply": is_easy,
            "match_score": computed_score,
            "status": row_dict.get("application_status") or "discovered",
            "proof_screenshot": row_dict.get("proof_screenshot") or "",
            "failure_reason": row_dict.get("failure_reason") or "",
            "created_at": row_dict.get("created_at") or "",
        })

    # Attach pending question counts for stopped/needs-input jobs
    pending_counts: Dict[str, int] = {}
    try:
        with get_db_connection(db_path) as pconn:
            prows = pconn.execute(
                "SELECT job_id, COUNT(*) as cnt FROM pending_form_questions WHERE user_id = ? AND status = 'pending' GROUP BY job_id",
                (user_id,),
            ).fetchall()
            for pr in prows:
                pending_counts[str(pr["job_id"])] = int(pr["cnt"])
    except Exception:
        pending_counts = {}

    for it in items:
        sid_key = str(it.get("stable_id") or "")
        jid_key = str(it.get("id") or "")
        it["pending_questions_count"] = pending_counts.get(sid_key, 0) or pending_counts.get(jid_key, 0)

    if new_cache_rows:
        try:
            with get_db_connection(db_path) as cconn:
                cconn.execute("PRAGMA busy_timeout = 50;")
                cconn.executemany(
                    "INSERT OR REPLACE INTO resume_match_cache (user_id, job_key, resume_hash, content_hash, score, aligned, reason, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    new_cache_rows[:10000],
                )
                cconn.commit()
        except Exception:
            pass

    grand_total = direct_ats_count + linkedin_easy_count + linkedin_ext_count
    paginated_items = items[offset:] if (limit is None or limit <= 0) else items[offset : offset + limit]

    return {
        "grand_total": grand_total,
        "direct_ats_count": direct_ats_count,
        "external_count": direct_ats_count,
        "linkedin_count": linkedin_easy_count + linkedin_ext_count,
        "linkedin_easy_count": linkedin_easy_count,
        "linkedin_external_count": linkedin_ext_count,
        "filtered_total": len(items),
        "total": grand_total if (not platform_category or platform_category == "all") and (not platform_name or platform_name == "all") and not search_query else len(items),
        "platforms": platform_breakdown,
        "jobs": paginated_items,
    }


def purge_blacklisted_senior_jobs(db_path: Optional[str] = None) -> int:
    """
    Purge or mark blacklisted senior job postings from previous un-filtered scrapes.
    Returns number of purged senior jobs.
    """
    init_db(db_path)
    from src.matching.evaluator import is_senior_or_blacklisted_title

    purged = 0
    with get_db_connection(db_path) as conn:
        rows = conn.execute("SELECT id, stable_id, title FROM jobs").fetchall()
        for r in rows:
            if is_senior_or_blacklisted_title(r["title"])[0]:
                conn.execute("DELETE FROM jobs WHERE id = ?", (r["id"],))
                conn.execute(
                    "UPDATE applications SET status = 'rejected_seniority', match_score = 0.0 WHERE job_id = ? OR job_id = ?",
                    (r["stable_id"], str(r["id"])),
                )
                purged += 1
        conn.commit()
    return purged


def delete_portal_jobs(
    job_ids: List[Union[int, str]],
    user_id: int = 1,
    db_path: Optional[str] = None,
) -> int:
    """
    Delete specific scraped jobs and their associated tracking applications.
    Supports individual job deletion or batch selection deletion.
    """
    if not job_ids:
        return 0
    init_db(db_path)
    deleted_count = 0
    with get_db_connection(db_path) as conn:
        for jid in job_ids:
            s_jid = str(jid).strip()
            if not s_jid:
                continue
            int_id = int(s_jid) if s_jid.isdigit() else -1

            # Fetch stable_id before deleting if int_id was passed
            stable_ids_to_clean = [s_jid]
            if int_id > 0:
                row = conn.execute("SELECT stable_id FROM jobs WHERE id = ?", (int_id,)).fetchone()
                if row and row["stable_id"]:
                    stable_ids_to_clean.append(str(row["stable_id"]))

            # Delete from jobs
            cur = conn.execute("DELETE FROM jobs WHERE id = ? OR stable_id = ?", (int_id, s_jid))
            if cur.rowcount > 0:
                deleted_count += cur.rowcount

            # Delete from applications
            for sid in stable_ids_to_clean:
                conn.execute(
                    "DELETE FROM applications WHERE (job_id = ? OR CAST(id AS TEXT) = ?) AND (user_id = ?)",
                    (sid, sid, user_id),
                )
                conn.execute("DELETE FROM match_evaluations WHERE job_id = ? AND user_id = ?", (sid, user_id))
                conn.execute("DELETE FROM application_packs WHERE job_id = ? AND user_id = ?", (sid, user_id))
        conn.commit()
    return deleted_count


def delete_all_portal_jobs(
    user_id: int = 1,
    category: Optional[str] = None,
    platform: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """
    Delete all scraped jobs (or filtered by category / platform).
    """
    init_db(db_path)
    # If filtered view is active, delete only the matching jobs
    if (category and category.lower() != "all") or (platform and platform.lower() != "all"):
        portals_data = get_apply_portals(
            user_id=user_id,
            platform_category=category,
            platform_name=platform,
            limit=10000,
            db_path=db_path,
        )
        matched_ids = [j["id"] for j in portals_data.get("jobs", []) if j.get("id")]
        return delete_portal_jobs(matched_ids, user_id=user_id, db_path=db_path)

    with get_db_connection(db_path) as conn:
        cur_jobs = conn.execute("DELETE FROM jobs")
        deleted_count = cur_jobs.rowcount
        conn.execute("DELETE FROM applications WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM match_evaluations WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM application_packs WHERE user_id = ?", (user_id,))
        conn.commit()
    return max(deleted_count, 0)


def update_application_status(
    user_id: int,
    job_id_or_stable_id: str,
    new_status: str,
    notes: str = "",
    db_path: Optional[str] = None,
) -> bool:
    """
    Update application lifecycle status (e.g. interview, offer, rejected) for a specific user.
    Records transition in application_events and audit logs.
    """
    init_db(db_path)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        # Check if record exists in applications table
        row = conn.execute(
            "SELECT id, job_id, job_title, company, notes FROM applications WHERE user_id = ? AND (job_id = ? OR id = ?)",
            (user_id, job_id_or_stable_id, int(job_id_or_stable_id) if job_id_or_stable_id.isdigit() else -1),
        ).fetchone()

        job_internal_id = 0
        if not row:
            # Check in jobs table
            job_row = conn.execute(
                "SELECT id, stable_id, title, company, location, application_url FROM jobs "
                "WHERE (owner_user_id IS NULL OR owner_user_id = ?) AND status != 'private_unassigned' AND (id = ? OR stable_id = ?)",
                (user_id, int(job_id_or_stable_id) if job_id_or_stable_id.isdigit() else -1, job_id_or_stable_id),
            ).fetchone()
            if not job_row:
                return False

            job_internal_id = job_row["id"]
            conn.execute(
                """
                INSERT INTO applications (
                    job_id, job_title, company, location, apply_type, match_score, status, url, applied_at, notes, user_id
                ) VALUES (?, ?, ?, ?, 'manual', 0.8, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, job_id) DO UPDATE SET status = excluded.status, notes = excluded.notes
                """,
                (
                    job_row["stable_id"],
                    job_row["title"],
                    job_row["company"],
                    job_row["location"] or "",
                    new_status,
                    job_row["application_url"] or "",
                    now,
                    notes,
                    user_id,
                ),
            )
        else:
            updated_notes = notes if notes else (row["notes"] or "")
            conn.execute(
                "UPDATE applications SET status = ?, notes = ? WHERE id = ? AND user_id = ?",
                (new_status, updated_notes, row["id"], user_id),
            )
            job_internal_row = conn.execute("SELECT id FROM jobs WHERE stable_id = ?", (row["job_id"],)).fetchone()
            if job_internal_row:
                job_internal_id = job_internal_row["id"]

        # Record event in application_events if job internal id exists
        if job_internal_id:
            conn.execute(
                """
                INSERT INTO application_events (
                    user_id, job_id, event_type, status, user_confirmed, proof_notes, created_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (user_id, job_internal_id, new_status, new_status, notes, now),
            )
        conn.commit()

    log_audit(
        user_id=user_id,
        action="APPLICATION_STATUS_UPDATED",
        resource_type="applications",
        resource_id=job_id_or_stable_id,
        details={"new_status": new_status, "notes": notes},
        db_path=db_path,
    )
    return True


def get_stats(
    db_path: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Dict[str, int]:
    """Retrieve aggregate counts by status across all sessions, optionally scoped by user."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        if user_id is not None:
            rows = conn.execute(
                """
                SELECT status, COUNT(*) as cnt
                FROM applications
                WHERE user_id = ?
                GROUP BY status
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute("""
                SELECT status, COUNT(*) as cnt
                FROM applications
                GROUP BY status
            """).fetchall()

    stats = {
        "applied": 0,
        "skipped": 0,
        "failed": 0,
        "dry_run": 0,
        "discovered": 0,
        "evaluated": 0,
        "prepared": 0,
        "submitted": 0,
        "interview": 0,
        "offer": 0,
        "rejected": 0,
        "skipped_low_fit": 0,
        "requires_manual": 0,
    }
    for row in rows:
        st = row["status"]
        stats[st] = row["cnt"]
        if st != "skipped" and (st.startswith("skipped") or st.startswith("rejected")):
            stats["skipped"] = stats.get("skipped", 0) + row["cnt"]
    return stats


def get_applications(user_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve all application records for a specific user."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            "SELECT * FROM applications WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        )
        return [dict(row) for row in cursor.fetchall()]


def start_session(db_path: Optional[str] = None) -> int:
    """Record the start of a new bot session, returning session_id."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO sessions (started_at) VALUES (?)",
            (datetime.now().isoformat(),),
        )
        conn.commit()
        return cursor.lastrowid


def end_session(
    session_id: int,
    applied: int,
    skipped: int,
    failed: int,
    db_path: Optional[str] = None,
) -> None:
    """Update a session with end timestamp and final metrics."""
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE sessions
            SET ended_at = ?, total_applied = ?, total_skipped = ?, total_failed = ?
            WHERE id = ?
            """,
            (
                datetime.now().isoformat(),
                applied,
                skipped,
                failed,
                session_id,
            ),
        )
        conn.commit()


# ── Multi-Tenant Candidate Profile Methods ────────────────────────────

def get_candidate_profile(user_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Get candidate profile for a user."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM candidate_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        for key in [
            "technical_skills", "primary_skills", "secondary_skills",
            "experience", "projects", "education", "certifications",
            "achievements", "contact_info", "spoken_languages"
        ]:
            if d.get(key) and isinstance(d[key], str):
                try:
                    d[key] = json.loads(d[key])
                except Exception:
                    pass
        return d


def get_profile_facts(user_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return structured provenance facts for the candidate."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT fact_key, category, value_json, source, resume_version,
                   supporting_text, verification_status, updated_at
            FROM profile_facts WHERE user_id = ? ORDER BY category, fact_key
            """,
            (user_id,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["value"] = json.loads(item.pop("value_json") or '""')
            except Exception:
                item["value"] = item.pop("value_json", "")
            out.append(item)
        return out


def sync_profile_facts(
    conn: sqlite3.Connection,
    user_id: int,
    resume_version: int,
    facts: List[Dict[str, Any]],
) -> List[str]:
    """Persist extracted facts with provenance and return changed fact keys."""
    now = datetime.now().isoformat()
    existing = {
        r["fact_key"]: dict(r)
        for r in conn.execute(
            "SELECT fact_key, value_json, verification_status FROM profile_facts WHERE user_id = ?",
            (user_id,),
        ).fetchall()
    }
    changed: List[str] = []
    for fact in facts:
        key = str(fact.get("fact_key") or "").strip()
        if not key:
            continue
        val_json = json.dumps(fact.get("value", ""), sort_keys=True)
        prev = existing.get(key)
        if prev and prev["value_json"] != val_json:
            changed.append(key)
        elif not prev:
            changed.append(key)
        conn.execute(
            """
            INSERT INTO profile_facts (
                user_id, fact_key, category, value_json, source, resume_version,
                supporting_text, verification_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, fact_key) DO UPDATE SET
                category = excluded.category,
                value_json = excluded.value_json,
                source = excluded.source,
                resume_version = excluded.resume_version,
                supporting_text = excluded.supporting_text,
                verification_status = excluded.verification_status,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                key,
                str(fact.get("category") or "general"),
                val_json,
                str(fact.get("source") or "resume_parser"),
                resume_version,
                str(fact.get("supporting_text") or "")[:400],
                str(fact.get("verification_status") or "extracted"),
                now,
            ),
        )
    return changed


def update_profile_fact(
    user_id: int,
    fact_key: str,
    value: Any,
    verification_status: str = "user_confirmed",
    db_path: Optional[str] = None,
) -> int:
    """Update a single fact (user correction) and invalidate affected pending approvals."""
    init_db(db_path)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO profile_facts (
                user_id, fact_key, category, value_json, source, resume_version,
                supporting_text, verification_status, updated_at
            ) VALUES (?, ?, 'personal', ?, 'user_correction', NULL, 'Edited by candidate', ?, ?)
            ON CONFLICT(user_id, fact_key) DO UPDATE SET
                value_json = excluded.value_json,
                source = 'user_correction',
                supporting_text = 'Edited by candidate',
                verification_status = excluded.verification_status,
                updated_at = excluded.updated_at
            """,
            (user_id, fact_key, json.dumps(value, sort_keys=True), verification_status, now),
        )
        invalidated = invalidate_pending_approvals(
            conn, user_id, reason="profile_fact_updated", detail="Profile fact updated. Review again."
        )
        conn.commit()
        return invalidated


def invalidate_pending_approvals(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    reason: str = "profile_changed",
    detail: str = "Resume or profile changed. Review again.",
) -> int:
    """Invalidate un-transmitted approvals when resume, profile, or answers change."""
    cur = conn.execute(
        """
        UPDATE application_queue
        SET state = 'review',
            approval = '',
            signature = '',
            lease = '',
            reason = ?,
            detail = ?,
            updated = unixepoch()
        WHERE user_id = ?
          AND state IN ('approved', 'filling')
          AND sent_at IS NULL
        """,
        (reason, detail, user_id),
    )
    return cur.rowcount


def save_candidate_profile(user_id: int, profile: Dict[str, Any], db_path: Optional[str] = None) -> None:
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        write_profile(conn, user_id, profile)


def write_profile(conn: sqlite3.Connection, user_id: int, profile: Dict[str, Any]) -> None:
    """Save or update candidate profile with strict tenant ownership."""
    now = datetime.now().isoformat()
    full_name = profile.get("full_name", "")
    parts = [p for p in str(full_name).split() if p]
    first_name = profile.get("first_name") or (parts[0] if parts else "")
    middle_name = profile.get("middle_name") or (" ".join(parts[1:-1]) if len(parts) > 2 else "")
    last_name = profile.get("last_name") or (parts[-1] if len(parts) >= 2 else "")
    conn.execute(
        """
        INSERT INTO candidate_profiles (
            user_id, full_name, first_name, middle_name, last_name,
            email, phone, country_calling_code, location, country,
            headline, summary, technical_skills, primary_skills, secondary_skills,
            experience, projects, education, certifications, achievements, contact_info,
            linkedin_url, portfolio_url, personal_website, github_url,
            explicit_years_experience, spoken_languages, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            full_name = excluded.full_name,
            first_name = excluded.first_name,
            middle_name = excluded.middle_name,
            last_name = excluded.last_name,
            email = excluded.email,
            phone = excluded.phone,
            country_calling_code = excluded.country_calling_code,
            location = excluded.location,
            country = excluded.country,
            headline = excluded.headline,
            summary = excluded.summary,
            technical_skills = excluded.technical_skills,
            primary_skills = excluded.primary_skills,
            secondary_skills = excluded.secondary_skills,
            experience = excluded.experience,
            projects = excluded.projects,
            education = excluded.education,
            certifications = excluded.certifications,
            achievements = excluded.achievements,
            contact_info = excluded.contact_info,
            linkedin_url = excluded.linkedin_url,
            portfolio_url = excluded.portfolio_url,
            personal_website = excluded.personal_website,
            github_url = excluded.github_url,
            explicit_years_experience = excluded.explicit_years_experience,
            spoken_languages = excluded.spoken_languages,
            updated_at = excluded.updated_at
        """,
        (
            user_id,
            full_name,
            first_name,
            middle_name,
            last_name,
            profile.get("email", ""),
            profile.get("phone", ""),
            profile.get("country_calling_code", ""),
            profile.get("location", ""),
            profile.get("country", ""),
            profile.get("headline", ""),
            profile.get("summary", ""),
            json.dumps(profile.get("technical_skills", [])),
            json.dumps(profile.get("primary_skills", [])),
            json.dumps(profile.get("secondary_skills", [])),
            json.dumps(profile.get("experience", [])),
            json.dumps(profile.get("projects", [])),
            json.dumps(profile.get("education", [])),
            json.dumps(profile.get("certifications", [])),
            json.dumps(profile.get("achievements", [])),
            json.dumps(profile.get("contact_info", {})),
            profile.get("linkedin_url", ""),
            profile.get("portfolio_url", ""),
            profile.get("personal_website", ""),
            profile.get("github_url", ""),
            str(profile.get("explicit_years_experience", "")),
            json.dumps(profile.get("spoken_languages", [])),
            now,
            now,
        ),
    )



# ── Job Preferences Methods ───────────────────────────────────────────

def get_job_preferences(user_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Retrieve job preferences for a user."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM job_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if not row:
            from src.utils.config import get_config
            return {
                "employment_types": ["full-time","internship"],
                "target_roles": ["Software Engineer"],
                "primary_skills": [],
                "secondary_skills": [],
                "experience_level": "mid-senior",
                "work_arrangement": "remote",
                "target_locations": [],
                "eligible_countries": ["India", "United States"],
                "min_salary": 0.0,
                "min_fit_threshold": round(get_config().apply.min_match_score * 100, 6),
            }
        d = dict(row)
        for key in [
            "employment_types", "target_roles", "primary_skills",
            "secondary_skills", "target_locations", "eligible_countries", "screening_answers"
        ]:
            if d.get(key) and isinstance(d[key], str):
                try:
                    d[key] = json.loads(d[key])
                except Exception:
                    pass
        return d


def save_job_preferences(user_id: int, prefs: Dict[str, Any], db_path: Optional[str] = None) -> None:
    """Save or update job preferences for a user."""
    answers = prefs.get("screening_answers", {})
    if not isinstance(answers, dict):
        raise TypeError("Screening answers must be an object.")
    allowed = ("expected_salary", "years_of_experience", "work_authorization", "sponsorship_required",
               "notice_period", "current_salary", "current_city", "availability", "willing_to_relocate", *QUESTIONS)
    city = answers.get("current_city", "")
    if city and not valid_city(city):
        raise ValueError("Use a city and country, with an optional state, separated by commas.")
    for key in QUESTIONS:
        if answers.get(key, "") not in ("", "Yes", "No"):
            raise ValueError("Choose Yes, No or Ask me.")
    if len(str(answers.get("current_salary", ""))) > 100:
        raise ValueError("Current salary is too long.")
    answers = {key: str(answers[key]).strip() for key in allowed if answers.get(key) is not None}
    init_db(db_path)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO job_preferences (
                user_id, employment_types, target_roles, primary_skills, secondary_skills,
                experience_level, work_arrangement, target_locations, eligible_countries,
                min_salary, min_fit_threshold, created_at, updated_at, screening_answers
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                employment_types = excluded.employment_types,
                target_roles = excluded.target_roles,
                primary_skills = excluded.primary_skills,
                secondary_skills = excluded.secondary_skills,
                experience_level = excluded.experience_level,
                work_arrangement = excluded.work_arrangement,
                target_locations = excluded.target_locations,
                eligible_countries = excluded.eligible_countries,
                min_salary = excluded.min_salary,
                min_fit_threshold = excluded.min_fit_threshold,
                screening_answers = COALESCE(excluded.screening_answers, job_preferences.screening_answers),
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                json.dumps(prefs.get("employment_types", ["full-time"])),
                json.dumps(prefs.get("target_roles", [])),
                json.dumps(prefs.get("primary_skills", [])),
                json.dumps(prefs.get("secondary_skills", [])),
                prefs.get("experience_level", "mid-senior"),
                prefs.get("work_arrangement", "remote"),
                json.dumps(prefs.get("target_locations", [])),
                json.dumps(prefs.get("eligible_countries", [])),
                float(prefs.get("min_salary", 0.0)),
                float(prefs.get("min_fit_threshold", 60.0)),
                now,
                now,
                json.dumps(answers) if "screening_answers" in prefs else None,
            ),
        )
        conn.commit()


# ── Resume Versions & Evidence ────────────────────────────────────────

def save_resume_version(
    user_id: int,
    version_name: str,
    file_path: str,
    file_hash: str,
    parsed_data: Dict[str, Any],
    db_path: Optional[str] = None,
) -> int:
    """Save a resume version with user isolation."""
    init_db(db_path)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO resume_versions (
                user_id, version_name, file_path, file_hash, parsed_data, is_active, created_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (user_id, version_name, file_path, file_hash, json.dumps(parsed_data), now),
        )
        conn.commit()
        return cur.lastrowid


def get_resume_versions(user_id: int, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """List resume versions for a specific tenant."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM resume_versions WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try:
                d["parsed_data"] = json.loads(d["parsed_data"])
            except Exception:
                pass
            result.append(d)
        return result


def save_resume_evidence(
    user_id: int,
    resume_version_id: int,
    section: str,
    content: str,
    metadata: Dict[str, Any],
    db_path: Optional[str] = None,
) -> int:
    """Store explicit resume evidence chunk tied to user and resume version."""
    init_db(db_path)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO resume_evidence (
                user_id, resume_version_id, section, content, metadata, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, resume_version_id, section, content, json.dumps(metadata), now),
        )
        conn.commit()
        return cur.lastrowid


def get_resume_evidence(user_id: int, resume_version_id: Optional[int] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve verified resume evidence for a user."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        if resume_version_id is not None:
            rows = conn.execute(
                "SELECT * FROM resume_evidence WHERE user_id = ? AND resume_version_id = ?",
                (user_id, resume_version_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM resume_evidence WHERE user_id = ? AND resume_version_id IN (SELECT id FROM resume_versions WHERE is_active=1)",
                (user_id,),
            ).fetchall()
        res = []
        for r in rows:
            d = dict(r)
            try:
                d["metadata"] = json.loads(d["metadata"])
            except Exception:
                pass
            res.append(d)
        return res


# ── Audit Logging & Tamper-Evident Security ─────────────────────────

AUDIT_GENESIS_HASH = "GENESIS_0000000000000000000000000000000000000000000000000000000000000000"


def log_audit(
    user_id: Optional[int],
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    details: Any = None,
    ip_address: str = "",
    db_path: Optional[str] = None,
) -> str:
    """
    Record a cryptographically chained, tamper-evident security audit log event.
    Returns the SHA-256 entry hash.
    """
    init_db(db_path)
    now = datetime.now().isoformat()
    details_str = json.dumps(details, sort_keys=True) if isinstance(details, (dict, list)) else str(details or "")
    clean_res_id = str(resource_id or "")

    with get_db_connection(db_path) as conn:
        last_row = conn.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = last_row["entry_hash"] if last_row and last_row["entry_hash"] else AUDIT_GENESIS_HASH

        payload = f"{prev_hash}|{user_id}|{action}|{resource_type}|{clean_res_id}|{details_str}|{now}"
        entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

        conn.execute(
            """
            INSERT INTO audit_logs (
                user_id, action, resource_type, resource_id, details, ip_address, prev_hash, entry_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, action, resource_type, clean_res_id, details_str, ip_address, prev_hash, entry_hash, now),
        )
        conn.commit()
        return entry_hash


def verify_audit_log_tamper_evidence(db_path: Optional[str] = None) -> Tuple[bool, List[str]]:
    """
    Verify the cryptographic hash chain of the audit_logs table.
    Detects any unauthorized record modifications, deletions, or insertions.
    Returns (is_valid, list_of_violations).
    """
    init_db(db_path)
    violations: List[str] = []
    with get_db_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM audit_logs ORDER BY id ASC").fetchall()
        expected_prev = AUDIT_GENESIS_HASH
        for row in rows:
            entry_id = row["id"]
            row_prev = row["prev_hash"]
            row_hash = row["entry_hash"]

            # Backwards compatibility: skip unhashed legacy entries
            if not row_hash:
                continue

            if row_prev != expected_prev:
                violations.append(
                    f"Audit chain broken at Row {entry_id}: prev_hash mismatch. Expected '{expected_prev}', got '{row_prev}'"
                )

            # Recompute expected hash
            payload = f"{row_prev}|{row['user_id']}|{row['action']}|{row['resource_type']}|{row['resource_id'] or ''}|{row['details']}|{row['created_at']}"
            computed = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if computed != row_hash:
                violations.append(
                    f"Audit record altered at Row {entry_id}: entry_hash mismatch. Computed '{computed}', stored '{row_hash}'"
                )
            expected_prev = row_hash

    return len(violations) == 0, violations


def backup_database(
    db_path: Optional[str] = None,
    backup_dir: Optional[Union[str, Path]] = None,
) -> Path:
    """
    Perform an atomic online backup of the SQLite database using SQLite's backup API.
    Enforces strict private permissions (0700 dir, 0600 file).
    """
    source_path = Path(db_path or get_db_path()).resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source database '{source_path}' does not exist.")

    target_dir = Path(backup_dir or (source_path.parent / "backups")).resolve()
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except Exception:
        pass

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_file = target_dir / f"autobot_backup_{timestamp}.db"

    # Use SQLite online backup API
    with get_db_connection(str(source_path)) as src_conn:
        dest_conn = sqlite3.connect(str(backup_file))
        try:
            src_conn.backup(dest_conn)
        finally:
            dest_conn.close()

    try:
        os.chmod(backup_file, 0o600)
    except Exception:
        pass

    return backup_file


# ── Multi-Process Scheduler Leases ──────────────────────────────

def acquire_scheduler_lease(
    resource_key: str,
    owner_token: str,
    ttl_seconds: int = 60,
    metadata: Optional[str] = None,
    db_path: Optional[str] = None,
) -> bool:
    """
    Atomically acquire or reclaim an expired database-backed lease for multi-process worker coordination.
    Guarantees mutual exclusion across separate OS processes or containers.
    Returns True if lease acquired or refreshed; False if currently held by an active worker.
    """
    now = datetime.now()
    now_iso = now.isoformat()
    expires_at_iso = (now + timedelta(seconds=ttl_seconds)).isoformat()
    meta = metadata or ""

    with get_db_connection(db_path) as conn:
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        row = cursor.execute(
            "SELECT owner_token, expires_at FROM scheduler_leases WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()

        if not row:
            # No existing lease -> acquire
            cursor.execute(
                """
                INSERT INTO scheduler_leases (resource_key, owner_token, acquired_at, expires_at, last_heartbeat_at, metadata)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (resource_key, owner_token, now_iso, expires_at_iso, now_iso, meta),
            )
            conn.commit()
            return True

        existing_token = row[0]
        existing_expires = row[1]

        # If same owner -> renew/extend
        if existing_token == owner_token:
            cursor.execute(
                """
                UPDATE scheduler_leases
                SET expires_at = ?, last_heartbeat_at = ?, metadata = ?
                WHERE resource_key = ? AND owner_token = ?
                """,
                (expires_at_iso, now_iso, meta, resource_key, owner_token),
            )
            conn.commit()
            return True

        # If existing lease expired -> crash recovery takeover
        try:
            exp_dt = datetime.fromisoformat(existing_expires)
            if now >= exp_dt:
                cursor.execute(
                    """
                    UPDATE scheduler_leases
                    SET owner_token = ?, acquired_at = ?, expires_at = ?, last_heartbeat_at = ?, metadata = ?
                    WHERE resource_key = ?
                    """,
                    (owner_token, now_iso, expires_at_iso, now_iso, meta, resource_key),
                )
                conn.commit()
                return True
        except Exception:
            # Malformed timestamp -> reclaim
            cursor.execute(
                """
                UPDATE scheduler_leases
                SET owner_token = ?, acquired_at = ?, expires_at = ?, last_heartbeat_at = ?, metadata = ?
                WHERE resource_key = ?
                """,
                (owner_token, now_iso, expires_at_iso, now_iso, meta, resource_key),
            )
            conn.commit()
            return True

        # Active unexpired lease held by another worker
        conn.commit()
        return False


def renew_scheduler_lease(
    resource_key: str,
    owner_token: str,
    ttl_seconds: int = 60,
    db_path: Optional[str] = None,
) -> bool:
    """
    Extend an existing lease if still held by the calling owner_token.
    """
    now = datetime.now()
    now_iso = now.isoformat()
    expires_at_iso = (now + timedelta(seconds=ttl_seconds)).isoformat()
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE scheduler_leases
            SET expires_at = ?, last_heartbeat_at = ?
            WHERE resource_key = ? AND owner_token = ? AND expires_at > ?
            """,
            (expires_at_iso, now_iso, resource_key, owner_token, now_iso),
        )
        conn.commit()
        return cursor.rowcount > 0


def release_scheduler_lease(
    resource_key: str,
    owner_token: str,
    db_path: Optional[str] = None,
) -> bool:
    """
    Safely release a lease only if the owner_token matches the current lease holder.
    Prevents a slow/delayed worker from releasing a lease reclaimed by another worker.
    """
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM scheduler_leases WHERE resource_key = ? AND owner_token = ?",
            (resource_key, owner_token),
        )
        conn.commit()
        return cursor.rowcount > 0


def get_scheduler_lease(
    resource_key: str,
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Inspect active lease state for a specific resource key.
    """
    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT resource_key, owner_token, acquired_at, expires_at, last_heartbeat_at, metadata FROM scheduler_leases WHERE resource_key = ?",
            (resource_key,),
        ).fetchone()
        if not row:
            return None
        return {
            "resource_key": row[0],
            "owner_token": row[1],
            "acquired_at": row[2],
            "expires_at": row[3],
            "last_heartbeat_at": row[4],
            "metadata": row[5],
        }


class StaleWorkerLeaseError(RuntimeError):
    """
    Raised when a worker attempts to commit sync results or job mutations after
    losing ownership of its database lease (lease fencing protection).
    """
    pass


def validate_lease_fencing(
    conn: sqlite3.Connection,
    resource_key: str,
    owner_token: str,
) -> bool:
    """
    Validate that owner_token currently holds an unexpired lease for resource_key within an active SQLite transaction.
    Guarantees that stale, delayed, or paused workers cannot commit mutations after lease loss.
    """
    row = conn.execute(
        "SELECT owner_token, expires_at FROM scheduler_leases WHERE resource_key = ?",
        (resource_key,),
    ).fetchone()
    if not row:
        return False
    current_token, expires_at_str = row[0], row[1]
    if current_token != owner_token:
        return False
    try:
        if datetime.now() >= datetime.fromisoformat(expires_at_str):
            return False
    except Exception:
        return False
    return True


# ── Self-Learning Q&A Memory & Pending Form Questions ──────────────

_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "do", "does", "did", "have",
    "has", "you", "your", "please", "provide", "enter", "select", "specify",
    "what", "which", "in", "on", "at", "for", "of", "to", "with", "this", "that",
    "now", "or", "and", "be", "will", "would", "can", "could", "if",
}


def normalize_question_text(question: str) -> str:
    """Normalize form question text for reliable deduplication and lookup."""
    text = (question or "").lower().strip()
    text = re.sub(r"[*✱?!.:,;\"'()\[\]{}/\\]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _question_tokens(question: str) -> set[str]:
    norm = normalize_question_text(question)
    return {t for t in norm.split() if len(t) > 1 and t not in _STOP_WORDS}


def _match_answer_to_options(user_answer: str, options: Optional[List[str]]) -> str:
    """Match a learned user answer against a dropdown/radio's allowed options list."""
    if not options:
        return user_answer
    ans_clean = user_answer.strip()
    ans_low = ans_clean.lower()

    for opt in options:
        if opt.strip().lower() == ans_low:
            return opt
    for opt in options:
        opt_low = opt.strip().lower()
        if ans_low in opt_low or opt_low in ans_low:
            return opt
    if ans_low in ("yes", "true", "y", "agree", "confirm"):
        for opt in options:
            if opt.strip().lower().startswith("yes"):
                return opt
    if ans_low in ("no", "false", "n", "decline"):
        for opt in options:
            if opt.strip().lower().startswith("no"):
                return opt
    return ans_clean


def save_learned_qa_rule(
    user_id: int,
    question_pattern: str,
    user_answer: str,
    field_type: str = "text",
    options: Optional[List[str]] = None,
    instruction_note: str = "",
    source_job_id: str = "",
    source_company: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist a user-taught Q&A rule into SQLite self-learning memory."""
    init_db(db_path)
    norm_q = normalize_question_text(question_pattern)
    if not norm_q:
        raise ValueError("Question pattern cannot be empty.")
    ans = str(user_answer or "").strip()
    if not ans:
        raise ValueError("User answer cannot be empty.")

    now = datetime.now().isoformat()
    opts_json = json.dumps(options or [])

    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO learned_qa_rules (
                user_id, question_pattern, normalized_question, field_type, options_json,
                user_answer, instruction_note, source_job_id, source_company,
                hit_count, is_active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
            ON CONFLICT(user_id, normalized_question) DO UPDATE SET
                question_pattern = excluded.question_pattern,
                field_type = CASE WHEN excluded.field_type != '' THEN excluded.field_type ELSE learned_qa_rules.field_type END,
                options_json = CASE WHEN excluded.options_json != '[]' THEN excluded.options_json ELSE learned_qa_rules.options_json END,
                user_answer = excluded.user_answer,
                instruction_note = excluded.instruction_note,
                source_job_id = CASE WHEN excluded.source_job_id != '' THEN excluded.source_job_id ELSE learned_qa_rules.source_job_id END,
                source_company = CASE WHEN excluded.source_company != '' THEN excluded.source_company ELSE learned_qa_rules.source_company END,
                is_active = 1,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                question_pattern.strip(),
                norm_q,
                field_type or "text",
                opts_json,
                ans,
                instruction_note.strip(),
                str(source_job_id or ""),
                str(source_company or ""),
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM learned_qa_rules WHERE user_id = ? AND normalized_question = ?",
            (user_id, norm_q),
        ).fetchone()
        res = dict(row) if row else {}
        try:
            res["options"] = json.loads(res.get("options_json") or "[]")
        except Exception:
            res["options"] = []
        return res


def get_learned_qa_rules(
    user_id: int = 1,
    active_only: bool = True,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return all learned Q&A rules for a user ordered by most recently updated."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        sql = "SELECT * FROM learned_qa_rules WHERE user_id = ?"
        if active_only:
            sql += " AND is_active = 1"
        sql += " ORDER BY updated_at DESC, id DESC"
        rows = conn.execute(sql, (user_id,)).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["options"] = json.loads(d.get("options_json") or "[]")
            except Exception:
                d["options"] = []
            results.append(d)
        return results


def delete_learned_qa_rule(
    rule_id: int,
    user_id: int = 1,
    db_path: Optional[str] = None,
) -> bool:
    """Delete a user-taught Q&A rule by ID."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM learned_qa_rules WHERE id = ? AND user_id = ?",
            (int(rule_id), user_id),
        )
        conn.commit()
        return cur.rowcount > 0


def find_learned_qa_answer(
    user_id: int,
    question: str,
    options: Optional[List[str]] = None,
    field_type: str = "text",
    db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Search self-learned Q&A rules for an exact, substring, or high-similarity token match.
    Returns {rule_id, answer, question_pattern, instruction_note, match_type} or None.
    """
    norm_q = normalize_question_text(question)
    if not norm_q:
        return None

    rules = get_learned_qa_rules(user_id=user_id, active_only=True, db_path=db_path)
    if not rules:
        return None

    matched_rule: Optional[Dict[str, Any]] = None
    match_type = ""

    # 1. Exact normalized match
    for r in rules:
        if r.get("normalized_question") == norm_q:
            matched_rule = r
            match_type = "exact"
            break

    # 2. Substring / pattern containment match (only for meaningful patterns >= 8 chars)
    if not matched_rule:
        for r in rules:
            r_norm = r.get("normalized_question") or ""
            if len(r_norm) >= 8 and (r_norm in norm_q or norm_q in r_norm):
                matched_rule = r
                match_type = "substring"
                break

    # 3. Token Jaccard / containment match (>= 0.72 similarity on non-stop tokens)
    if not matched_rule:
        q_toks = _question_tokens(norm_q)
        best_score = 0.0
        if q_toks:
            for r in rules:
                r_toks = _question_tokens(r.get("normalized_question") or "")
                if not r_toks:
                    continue
                inter = len(q_toks & r_toks)
                union = len(q_toks | r_toks)
                jaccard = inter / union if union else 0.0
                cover = inter / min(len(q_toks), len(r_toks))
                score = max(jaccard, cover * 0.9 if len(r_toks) >= 2 and inter >= 2 else 0.0)
                if score >= 0.72 and score > best_score:
                    best_score = score
                    matched_rule = r
                    match_type = f"semantic:{round(score, 2)}"

    if not matched_rule:
        return None

    raw_ans = str(matched_rule.get("user_answer") or "").strip()
    resolved_ans = _match_answer_to_options(raw_ans, options)
    if options and resolved_ans not in options:
        # User rule answer didn't match any valid option on this portal; avoid forcing wrong option
        if not any(o.lower() == resolved_ans.lower() for o in options):
            return None

    try:
        with get_db_connection(db_path) as conn:
            conn.execute(
                "UPDATE learned_qa_rules SET hit_count = COALESCE(hit_count, 0) + 1 WHERE id = ?",
                (matched_rule["id"],),
            )
            conn.commit()
    except Exception:
        pass

    return {
        "rule_id": matched_rule["id"],
        "answer": resolved_ans,
        "question_pattern": matched_rule.get("question_pattern", ""),
        "instruction_note": matched_rule.get("instruction_note", ""),
        "match_type": match_type,
    }


def save_pending_form_question(
    user_id: int,
    job_id: str,
    question_text: str,
    field_type: str = "text",
    options: Optional[List[str]] = None,
    reason: str = "",
    proof_screenshot: str = "",
    job_title: str = "",
    company: str = "",
    db_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Record an unanswered form question that paused AutoBot so the user can teach it."""
    init_db(db_path)
    norm_q = normalize_question_text(question_text)
    if not norm_q:
        norm_q = "unknown_question"
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO pending_form_questions (
                user_id, job_id, job_title, company, question_text, normalized_question,
                field_type, options_json, reason, proof_screenshot, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(user_id, job_id, normalized_question) DO UPDATE SET
                question_text = excluded.question_text,
                field_type = excluded.field_type,
                options_json = excluded.options_json,
                reason = excluded.reason,
                proof_screenshot = CASE WHEN excluded.proof_screenshot != '' THEN excluded.proof_screenshot ELSE pending_form_questions.proof_screenshot END,
                status = 'pending',
                created_at = excluded.created_at
            """,
            (
                user_id,
                str(job_id),
                job_title or "",
                company or "",
                question_text.strip(),
                norm_q,
                field_type or "text",
                json.dumps(options or []),
                reason or "",
                proof_screenshot or "",
                now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM pending_form_questions WHERE user_id = ? AND job_id = ? AND normalized_question = ?",
            (user_id, str(job_id), norm_q),
        ).fetchone()
        d = dict(row) if row else {}
        try:
            d["options"] = json.loads(d.get("options_json") or "[]")
        except Exception:
            d["options"] = []
        return d


def get_pending_form_questions(
    user_id: int = 1,
    job_id: Optional[str] = None,
    status: Optional[str] = "pending",
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Fetch pending/all unanswered form questions for a user (optionally filtered by job_id)."""
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        sql = "SELECT * FROM pending_form_questions WHERE user_id = ?"
        params: List[Any] = [user_id]
        if job_id is not None and str(job_id).strip():
            sql += " AND job_id = ?"
            params.append(str(job_id).strip())
        if status and status != "all":
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id DESC"
        rows = conn.execute(sql, params).fetchall()
        results: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["options"] = json.loads(d.get("options_json") or "[]")
            except Exception:
                d["options"] = []
            results.append(d)
        return results


def resolve_pending_form_question(
    user_id: int,
    question_text: str,
    resolved_answer: str,
    job_id: Optional[str] = None,
    db_path: Optional[str] = None,
) -> int:
    """Mark matching pending question(s) resolved once the user teaches AutoBot."""
    init_db(db_path)
    norm_q = normalize_question_text(question_text)
    now = datetime.now().isoformat()
    with get_db_connection(db_path) as conn:
        sql = "UPDATE pending_form_questions SET status = 'resolved', resolved_answer = ?, resolved_at = ? WHERE user_id = ? AND normalized_question = ?"
        params: List[Any] = [resolved_answer.strip(), now, user_id, norm_q]
        if job_id:
            sql += " AND job_id = ?"
            params.append(str(job_id))
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount


# Backward-compatible alias
save_scraped_job_with_portal = save_scraped_job

