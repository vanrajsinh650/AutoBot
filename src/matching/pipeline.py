"""Durable resume-to-shortlist pipeline. No paid model or embedding calls."""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

from src.discovery.models import EmploymentType, NormalizedJob, SourceType
from src.discovery.registry import JobDiscoveryEngine
from src.ingestion.resume_parser import parse_resume
from src.ingestion.structured_resume import parse_structured_profile
from src.matching.eligibility import EligibilityEngine
from src.matching.evaluator import extract_requirements_heuristic
from src.matching.scorer import DeterministicFitScorer
from src.storage.db import (
    get_candidate_profile,
    get_db_connection,
    get_job_preferences,
    get_resume_evidence,
    init_db,
    invalidate_pending_approvals,
    sync_profile_facts,
    write_profile,
)
from src.utils.logger import logger


def enqueue(conn, uid, discover=False):
    """Replace the generation atomically. Old results stop being visible immediately."""
    conn.execute(
        """
        INSERT INTO search_runs(user_id,version,generation,state,discover,updated)
        SELECT user_id,id,?,'queued',?,unixepoch() FROM resume_versions
        WHERE user_id=? AND is_active=1 ORDER BY id DESC LIMIT 1
        ON CONFLICT(user_id) DO UPDATE SET version=excluded.version,
        generation=excluded.generation,state='queued',scored=0,warning='',
        discover=CASE WHEN search_runs.discover > excluded.discover THEN search_runs.discover ELSE excluded.discover END,updated=excluded.updated
    """,
        (uuid.uuid4().hex, int(discover), uid),
    )
    conn.execute(
        """UPDATE search_runs SET generation=?,state='queued',scored=0,updated=unixepoch()
                    WHERE user_id=? AND version IS NULL""",
        (uuid.uuid4().hex, uid),
    )


def enqueue_profile(conn, uid):
    """Index a profile-only search without granting access to submission."""
    conn.execute(
        """INSERT OR IGNORE INTO search_runs(user_id,generation,state,discover,updated)
                    VALUES(?,?,'queued',0,unixepoch())""",
        (uid, uuid.uuid4().hex),
    )


def refresh_matches(uid):
    with get_db_connection() as conn:
        conn.execute(
            """UPDATE search_runs SET state='queued' WHERE user_id=?
                        AND state IN ('ready','failed')""",
            (uid,),
        )


def store_resume(uid, path, filename, *, discover=True):
    try:
        chunks = parse_resume(path)
    except FileNotFoundError:
        raise
    except Exception as exc:
        raise ValueError(
            "Could not parse this document. Try a text-based PDF, DOCX or UTF-8 TXT."
        ) from exc
    if not chunks:
        raise ValueError("Empty resume")
    profile = parse_structured_profile(chunks)
    now = datetime.now().isoformat()
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    from src.storage.object_store import get_object_store

    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name).strip("._") or "resume.pdf"
    object_key = get_object_store().put_bytes(
        f"resumes/{uid}/{digest[:16]}_{safe_name}",
        raw_bytes,
        content_type="application/pdf" if safe_name.lower().endswith(".pdf") else "application/octet-stream",
    )
    init_db()
    with get_db_connection() as conn:
        conn.execute("UPDATE resume_versions SET is_active=0 WHERE user_id=?", (uid,))
        version = conn.execute(
            """
            INSERT INTO resume_versions(user_id,version_name,file_path,file_hash,parsed_data,created_at,object_key)
            VALUES(?,?,?,?,?,?,?)
        """,
            (uid, filename, str(path), digest, json.dumps(profile), now, object_key),
        ).lastrowid
        write_profile(conn, uid, profile)
        changed_facts = sync_profile_facts(conn, uid, version, profile.get("facts") or [])
        invalidated = 0
        if changed_facts:
            invalidated = invalidate_pending_approvals(
                conn, uid, reason="resume_updated", detail="New resume changed profile facts. Review again."
            )
        conn.executemany(
            """
            INSERT INTO resume_evidence(user_id,resume_version_id,section,content,metadata,created_at)
            VALUES(?,?,?,?,?,?)
        """,
            [
                (uid, version, c.section.value, c.content, json.dumps(c.metadata), now)
                for c in chunks
            ],
        )
        enqueue(conn, uid, discover)
    return {
        "version": version,
        "structured_data": profile,
        "changed_facts": changed_facts,
        "invalidated_approvals": invalidated,
        "chunks_count": len(chunks),
        "sections": sorted({c.section.value for c in chunks}),
    }


# Keyset paging keeps memory independent of the number of boards and vacancies.
SOURCES = (
    (
        "canonical_jobs",
        "c:",
        "job_id",
        "updated_at",
        "job_status='OPEN' AND application_status!='EXPIRED'",
        "ats_provider,workplace_type='remote' AS remote",
    ),
    (
        "jobs",
        "j:",
        "id",
        "coalesce(source_updated_at,'') || created_at",
        "status='active' AND NOT EXISTS(SELECT 1 FROM canonical_jobs WHERE legacy_job_id=b.id)",
        """CASE WHEN lower(source_name) LIKE '%linkedin%' OR application_url LIKE '%linkedin.com/%'
       THEN CASE WHEN raw_data LIKE '%"is_easy_apply": true%' OR lower(source_name) LIKE '%easy apply%'
                 THEN 'LinkedIn Easy Apply' ELSE 'LinkedIn external' END
       ELSE source_name END AS ats_provider,is_remote AS remote""",
    ),
)


def score_batch(run, source, cursor, context):
    table, prefix, key, revision, active, extra = source
    uid, gen = run["user_id"], run["generation"]
    scope = "AND (b.owner_user_id IS NULL OR b.owner_user_id = ?)" if table == "jobs" else ""
    params = (cursor, uid, uid, gen) if scope else (cursor, uid, gen)
    with get_db_connection() as conn:
        seq_col = (
            "b.seq_id"
            if getattr(conn, "is_postgres", False) and table == "canonical_jobs"
            else ("b.id" if getattr(conn, "is_postgres", False) else "b.rowid")
        )
        rows = conn.execute(
            f"""
            SELECT {seq_col} AS seq, '{prefix}'||{key} AS k,{revision} AS rev,title,description,
                location,country,employment_type,{extra}
            FROM {table} b WHERE {seq_col} < ? AND {active} {scope}
            AND NOT EXISTS (SELECT 1 FROM job_matches m WHERE m.user_id=? AND m.generation=?
                AND m.job_key='{prefix}'||b.{key} AND m.revision={revision})
            ORDER BY {seq_col} DESC LIMIT 600
        """,
            params,
        ).fetchall()
    if not rows:
        return None
    profile, prefs, evidence = context
    results = []
    for row in rows:
        kind = row["employment_type"] or "other"
        job = NormalizedJob(
            stable_id=row["k"],
            source_type=SourceType.MANUAL,
            source_name=row["ats_provider"],
            company="",
            title=row["title"],
            description=row["description"] or "",
            location=row["location"] or "",
            country=row["country"] or "",
            is_remote=bool(row["remote"]),
            employment_type=EmploymentType._value2member_map_.get(
                kind, EmploymentType.OTHER
            ),
        )
        eligibility, _, _ = EligibilityEngine.evaluate(job, prefs)
        reqs = extract_requirements_heuristic(job.description or job.title)
        score = DeterministicFitScorer.calculate_score(
            profile, prefs, job.title, reqs, evidence
        )
        results.append(
            (
                uid,
                row["k"],
                gen,
                row["rev"],
                score.overall_score,
                eligibility.value,
                row["ats_provider"],
            )
        )
    if not _save_scores(uid, gen, results):
        return None
    return rows[-1]["seq"]


def _save_scores(uid, gen, results):
    """Retry a rolled-back local write only. Never repeat discovery or dispatch."""
    from src.storage.pg_compat import is_transient_db_error

    for attempt in range(4):
        try:
            with get_db_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute(
                    """UPDATE search_runs SET scored=scored+?,updated=unixepoch()
                    WHERE user_id=? AND generation=? AND state='scoring'""",
                    (len(results), uid, gen),
                ).rowcount:
                    return False
                conn.executemany(
                    """INSERT INTO job_matches(user_id,job_key,generation,revision,score,eligibility,provider)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(user_id,job_key) DO UPDATE SET
                         generation=excluded.generation,
                         revision=excluded.revision,
                         score=excluded.score,
                         eligibility=excluded.eligibility,
                         provider=excluded.provider""",
                    results,
                )
            return True
        except Exception as exc:
            if attempt == 3 or not is_transient_db_error(exc):
                raise
            time.sleep(0.25 * 2**attempt)


def claim_search():
    with get_db_connection() as conn:
        return conn.execute("""
            UPDATE search_runs SET state='scoring',updated=unixepoch() WHERE user_id=(
              SELECT user_id FROM search_runs WHERE state='queued'
                OR (state='ready' AND updated < unixepoch()-900)
                OR (state!='ready' AND updated < unixepoch()-300)
              ORDER BY state!='queued',updated LIMIT 1)
            RETURNING *
        """).fetchone()


def transition(run, state, warning=""):
    with get_db_connection() as conn:
        return conn.execute(
            """UPDATE search_runs SET state=?,warning=?,updated=unixepoch(),
            discover=CASE WHEN ?='ready' THEN 0 ELSE discover END
            WHERE user_id=? AND generation=?""",
            (state, warning, state, run["user_id"], run["generation"]),
        ).rowcount


async def process_search(run):
    uid = run["user_id"]
    warning = ""
    if run["discover"]:
        try:
            engine = await asyncio.to_thread(JobDiscoveryEngine)
            await asyncio.wait_for(engine.discover_jobs(), timeout=90)
            if getattr(engine, "failed_sources", 0):
                warning = (
                    "Some boards could not refresh. Matches include saved listings."
                )
        except Exception:  # noqa: BLE001 - local matches survive provider outages
            warning = (
                "Refresh failed. Matching saved listings. Retry discovery to refresh."
            )
            logger.exception("Board refresh failed")
    if not await asyncio.to_thread(transition, run, "scoring", warning):
        return
    context = (
        await asyncio.to_thread(get_candidate_profile, uid) or {},
        await asyncio.to_thread(get_job_preferences, uid),
        await asyncio.to_thread(get_resume_evidence, uid, run["version"]),
    )
    for source in SOURCES:
        cursor = 2**63 - 1
        while cursor is not None:
            cursor = await asyncio.to_thread(score_batch, run, source, cursor, context)
    await asyncio.to_thread(transition, run, "ready", warning)


async def search_loop():
    while True:
        run = None
        try:
            run = await asyncio.to_thread(claim_search)
            if run:
                await process_search(run)
                continue
        except Exception:  # noqa: BLE001 - isolate failures between candidates
            logger.exception("Matching failed")
            if run:
                await asyncio.to_thread(
                    transition,
                    run,
                    "failed",
                    "Matching interrupted. Retrying automatically.",
                )
        await asyncio.sleep(2)


async def background_search(app):
    if os.getenv("AUTOBOT_FRONTEND_ONLY") == "1":
        yield
        return
    from src.discovery.sources.manifest import sync_manifest_to_db

    def setup():
        init_db()
        with get_db_connection() as conn:
            sync_manifest_to_db(conn)
            existing = conn.execute("""
                SELECT DISTINCT v.user_id FROM resume_versions v
                JOIN candidate_profiles p ON p.user_id=v.user_id
                LEFT JOIN search_runs r ON r.user_id=v.user_id
                WHERE r.user_id IS NULL AND v.is_active=1 AND v.parsed_data!='{}'
            """).fetchall()
            for row in existing:
                enqueue(conn, row[0])

    await asyncio.to_thread(setup)
    if os.getenv("PYTEST_CURRENT_TEST"):
        yield
        return
    task = asyncio.create_task(search_loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def ranked_portals(conn, uid, threshold, category, platform, search, limit, offset):
    run = conn.execute("SELECT * FROM search_runs WHERE user_id=?", (uid,)).fetchone()
    if not run:
        return None
    from src.application.reviewed import BOARD_JOIN, catalog_target

    where = (
        """ FROM job_matches m
        LEFT JOIN canonical_jobs c ON m.job_key LIKE 'c:%' AND c.job_id=substr(m.job_key,3)
        LEFT JOIN jobs j ON m.job_key LIKE 'j:%' AND CAST(j.id AS TEXT)=substr(m.job_key,3)
        LEFT JOIN companies co ON co.id=c.company_id
        """
        + BOARD_JOIN
        + """
        WHERE m.user_id=? AND m.generation=? AND m.score>=? AND m.eligibility!='ineligible'
          AND (coalesce(c.expires_at,'')='' or julianday(c.expires_at)>julianday('now'))
          AND (coalesce(c.posted_at,'')='' OR julianday(c.posted_at)<=julianday('now'))
          AND NOT EXISTS (SELECT 1 FROM dispatch_policy dp WHERE dp.user_id=m.user_id
            AND dp.window_hours IS NOT NULL AND (coalesce(c.publication_precision,'')!='instant'
              OR julianday(c.posted_at) IS NULL OR julianday(c.posted_at)<julianday('now')-dp.window_hours/24.0))
          AND ((c.job_status='OPEN' AND c.application_status IN ('FORM_VERIFIED','FORM_EMBEDDED','AUTH_REQUIRED','SESSION_REQUIRED')
                AND c.updated_at=m.revision)
            OR (j.status='active' AND (j.owner_user_id IS NULL OR j.owner_user_id=m.user_id)
                AND coalesce(j.source_updated_at,'')||j.created_at=m.revision
                AND NOT EXISTS(SELECT 1 FROM canonical_jobs WHERE legacy_job_id=j.id)))
    """
    )
    params = [uid, run["generation"], round(threshold * 100, 6)]
    if search:
        where += """ AND (coalesce(c.title,j.title) LIKE ? OR coalesce(co.canonical_name,j.company,c.ats_tenant) LIKE ?
                     OR coalesce(c.description,j.description) LIKE ?)"""
        params += [f"%{search}%"] * 3
    counts = dict(
        conn.execute(
            "SELECT m.provider,count(*) " + where + " GROUP BY m.provider", params
        )
    )
    easy = counts.get("LinkedIn Easy Apply", 0)
    external = counts.get("LinkedIn external", 0)
    total = sum(counts.values())
    if category == "external":
        where += " AND m.provider NOT IN ('LinkedIn Easy Apply','LinkedIn external')"
    elif category in ("linkedin", "linkedin_easy", "linkedin_external"):
        where += " AND m.provider=?"
        params.append(
            "LinkedIn external"
            if category == "linkedin_external"
            else "LinkedIn Easy Apply"
        )
    if platform:
        where += " AND m.provider=? COLLATE NOCASE"
        params.append(platform)
    limit = min(100, limit or 50)
    rows = conn.execute(
        """
        SELECT c.posted_at,c.publication_precision,c.publication_source,m.job_key AS id,coalesce(j.stable_id,m.job_key) AS stable_id,m.provider AS platform,
          coalesce(c.title,j.title) AS title,coalesce(co.canonical_name,j.company,c.ats_tenant) AS company,
          coalesce(c.description,j.description) AS description,coalesce(c.location,j.location) AS location,
          coalesce(nullif(c.apply_url,''),c.job_url,j.application_url) AS apply_url,
          c.ats_tenant,c.ats_job_id,b.board_url,c.application_status AS form_status,m.score/100.0 AS match_score,m.eligibility
        """
        + where
        + """ ORDER BY cast(m.score/10 as integer) DESC,
          CASE WHEN c.publication_precision='instant' AND coalesce(c.posted_at,'')!='' THEN
            CASE
              WHEN julianday(c.posted_at)>=julianday('now')-1.0/24 THEN 0
              WHEN julianday(c.posted_at)>=julianday('now')-6.0/24 THEN 1
              WHEN julianday(c.posted_at)>=julianday('now')-1.0 THEN 2
              WHEN julianday(c.posted_at)>=julianday('now')-3.0 THEN 3
              WHEN julianday(c.posted_at)>=julianday('now')-7.0 THEN 4
              ELSE 5
            END
          ELSE 6 END,
          m.eligibility='eligible' DESC, c.application_status='FORM_VERIFIED' DESC,
          m.score DESC,c.first_seen_at,m.job_key LIMIT ? OFFSET ?""",
        [*params, limit + 1, offset],
    ).fetchall()

    jobs = []
    # Fetch tracker and queue state once per page, scoped to the same candidate.
    keys = [r["stable_id"] for r in rows[:limit]]
    placeholders = ",".join("?" for _ in keys)
    tracked = {r["job_id"]: r for r in conn.execute(
        f"SELECT job_id,status,proof_screenshot FROM applications WHERE user_id=? AND job_id IN ({placeholders})",
        (uid, *keys),
    )}
    queued = {r[0] for r in conn.execute(
        f"SELECT job_key FROM application_queue WHERE user_id=? AND state!='manual' AND job_key IN ({placeholders})",
        (uid, *keys),
    )}
    for row in rows[:limit]:
        from src.discovery.verification.freshness_intl import publication_bucket
        job = dict(row)
        job["freshness"] = publication_bucket(job["posted_at"], job["publication_precision"])
        link = job["apply_url"] or ""
        if link.startswith(("https://", "http://")):
            if "linkedin.com/" in link:
                job["linkedin_url"] = link
            else:
                job["public_form_url"] = link
        destination = catalog_target(
            job["platform"],
            link,
            job.pop("ats_tenant"),
            job.pop("ats_job_id"),
            job.pop("board_url"),
        )
        job["can_queue"] = (
            run["version"] is not None
            and job["form_status"] == "FORM_VERIFIED"
            and bool(destination)
        )
        tracker = tracked.get(job["stable_id"])
        if tracker:
            job.update(status=tracker["status"], proof_screenshot=tracker["proof_screenshot"])
        if job["id"] in queued or job.get("status") in {
            "applied", "submitted", "interview", "offer", "rejected", "applying"
        }:
            job["can_queue"] = False
        jobs.append(job)
    return {
        "jobs": jobs,
        "grand_total": total,
        "platforms": counts,
        "linkedin_easy_count": easy,
        "linkedin_external_count": external,
        "direct_ats_count": total - easy - external,
        "has_more": len(rows) > limit,
        "limit": limit,
        "offset": offset,
        "pipeline": {k: run[k] for k in ("state", "scored", "warning", "version")},
    }
