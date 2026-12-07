"""
Durable draft queue for the AutoBot v2 staging vertical slice.

Flow (review-only, never auto-submits):
  1. enqueue_draft()  — atomically persists the draft request + a queue row.
     Idempotent: the idempotency key is derived from
     (user_id, job_stable_id, profile_version, draft_type), so re-enqueueing
     the same request returns the existing row instead of duplicating work.
  2. lease_next_draft() — a worker atomically claims the next queued item, or
     reclaims an item whose lease expired (restart-safe recovery).
  3. complete_draft() / fail_draft() — finish or retry. Retries reuse the same
     queue row (no duplicate drafts, no review reset). After max_attempts the
     item moves to a clear 'failed' state.

All SQL is dialect-aware (SQLite "?" / INSERT OR IGNORE vs Postgres "%s" /
ON CONFLICT / RETURNING) and every read is scoped by user_id so one candidate
can never see or mutate another candidate's queue.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from src.storage.staging import is_pg_connection, placeholder
from src.utils.logger import logger


# ── Idempotency ────────────────────────────────────────────────────────────

def make_idempotency_key(
    user_id: int,
    job_stable_id: str,
    profile_version: str,
    draft_type: str,
) -> str:
    """Stable key: same candidate + job + profile version + draft type => same key."""
    raw = f"{user_id}|{job_stable_id}|{profile_version}|{draft_type}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now().isoformat()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _row_get(row: Any, key: str) -> Any:
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


# ── Enqueue (atomic request + queue persist) ───────────────────────────────

def enqueue_draft(
    conn: Any,
    user_id: int,
    job_stable_id: str,
    draft_type: str = "cover_letter",
    profile_version: str = "1",
    request_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Atomically persist a draft request and its queue row.

    Returns {"status": "queued"|"duplicate", "queue_id": int, "idempotency_key": str}.
    A duplicate enqueue never creates a second row and never resets review state.
    """
    ph = placeholder(conn)
    key = make_idempotency_key(user_id, job_stable_id, profile_version, draft_type)
    now = _now()
    payload = json.dumps(request_payload or {}, sort_keys=True)

    # 1) Persist the request payload (idempotent).
    if is_pg_connection(conn):
        conn.execute(
            f"""
            INSERT INTO draft_requests
                (idempotency_key, user_id, job_stable_id, draft_type,
                 profile_version, request_payload, created_at)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            ON CONFLICT (idempotency_key) DO NOTHING
            """,
            (key, user_id, job_stable_id, draft_type, profile_version, payload, now),
        )
    else:
        conn.execute(
            f"""
            INSERT OR IGNORE INTO draft_requests
                (idempotency_key, user_id, job_stable_id, draft_type,
                 profile_version, request_payload, created_at)
            VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            """,
            (key, user_id, job_stable_id, draft_type, profile_version, payload, now),
        )

    # 2) Persist the queue row (idempotent on the same key).
    if is_pg_connection(conn):
        cur = conn.execute(
            f"""
            INSERT INTO draft_queue
                (request_id, idempotency_key, user_id, job_stable_id, draft_type,
                 profile_version, status, lease_owner, lease_expires_at,
                 attempts, max_attempts, last_error, created_at, updated_at)
            SELECT r.id, {ph}, {ph}, {ph}, {ph}, {ph}, 'queued', '', NULL,
                   0, 3, '', {ph}, {ph}
            FROM draft_requests r
            WHERE r.idempotency_key = {ph}
            ON CONFLICT (idempotency_key) DO NOTHING
            """,
            (key, user_id, job_stable_id, draft_type, profile_version, now, now, key),
        )
    else:
        cur = conn.execute(
            f"""
            INSERT OR IGNORE INTO draft_queue
                (request_id, idempotency_key, user_id, job_stable_id, draft_type,
                 profile_version, status, lease_owner, lease_expires_at,
                 attempts, max_attempts, last_error, created_at, updated_at)
            SELECT r.id, {ph}, {ph}, {ph}, {ph}, {ph}, 'queued', '', NULL,
                   0, 3, '', {ph}, {ph}
            FROM draft_requests r
            WHERE r.idempotency_key = {ph}
            """,
            (key, user_id, job_stable_id, draft_type, profile_version, now, now, key),
        )
    conn.commit()
    inserted = cur.rowcount > 0

    row = _fetch_queue_by_key(conn, key)
    if row is None:
        raise RuntimeError(f"draft_queue row missing after enqueue for key {key[:12]}…")
    queue_id = int(_row_get(row, "id"))
    return {
        "status": "queued" if inserted else "duplicate",
        "queue_id": queue_id,
        "idempotency_key": key,
    }


def _fetch_queue_by_key(conn: Any, key: str) -> Optional[Any]:
    ph = placeholder(conn)
    cur = conn.execute(
        f"SELECT * FROM draft_queue WHERE idempotency_key = {ph}", (key,)
    )
    return cur.fetchone()


# ── Worker lease ───────────────────────────────────────────────────────────

def lease_next_draft(
    conn: Any,
    worker_id: str,
    lease_seconds: int = 60,
) -> Optional[Dict[str, Any]]:
    """
    Atomically claim the next queued item, or reclaim one whose lease expired.

    Returns the claimed row as a dict, or None when nothing is claimable.
    Restart-safe: items left 'processing' with an expired lease are reclaimed.
    """
    ph = placeholder(conn)
    now = _now()
    expires = _iso(datetime.now() + timedelta(seconds=lease_seconds))

    if is_pg_connection(conn):
        cur = conn.execute(
            f"""
            UPDATE draft_queue
            SET status = 'processing',
                lease_owner = {ph},
                lease_expires_at = {ph},
                attempts = attempts + 1,
                updated_at = {ph}
            WHERE id = (
                SELECT id FROM draft_queue
                WHERE status = 'queued'
                   OR (status = 'processing' AND lease_expires_at < {ph})
                ORDER BY id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            RETURNING *
            """,
            (worker_id, expires, now, now),
        )
        row = cur.fetchone()
        conn.commit()
        return dict(row) if row else None

    # SQLite: guarded select-then-update (single-writer in staging).
    cur = conn.execute(
        f"""
        SELECT id FROM draft_queue
        WHERE status = 'queued'
           OR (status = 'processing' AND lease_expires_at < {ph})
        ORDER BY id
        LIMIT 1
        """,
        (now,),
    )
    target = cur.fetchone()
    if target is None:
        return None
    queue_id = int(_row_get(target, "id"))
    cur = conn.execute(
        f"""
        UPDATE draft_queue
        SET status = 'processing',
            lease_owner = {ph},
            lease_expires_at = {ph},
            attempts = attempts + 1,
            updated_at = {ph}
        WHERE id = {ph}
          AND (status = 'queued'
               OR (status = 'processing' AND lease_expires_at < {ph}))
        """,
        (worker_id, expires, now, queue_id, now),
    )
    conn.commit()
    if cur.rowcount == 0:
        return None  # another worker won the race
    cur = conn.execute(f"SELECT * FROM draft_queue WHERE id = {ph}", (queue_id,))
    row = cur.fetchone()
    return dict(row) if row else None


def complete_draft(
    conn: Any,
    queue_id: int,
    worker_id: str,
    content: Dict[str, Any],
) -> bool:
    """
    Mark a leased item completed and store its result (idempotent on queue_id).

    Returns True when this call performed the completion.
    """
    ph = placeholder(conn)
    now = _now()
    content_json = json.dumps(content, sort_keys=True)

    if is_pg_connection(conn):
        cur = conn.execute(
            f"""
            UPDATE draft_queue
            SET status = 'completed',
                lease_owner = {ph},
                lease_expires_at = NULL,
                completed_at = {ph},
                updated_at = {ph}
            WHERE id = {ph} AND lease_owner = {ph} AND status = 'processing'
            """,
            (worker_id, now, now, queue_id, worker_id),
        )
    else:
        cur = conn.execute(
            f"""
            UPDATE draft_queue
            SET status = 'completed',
                lease_owner = {ph},
                lease_expires_at = NULL,
                completed_at = {ph},
                updated_at = {ph}
            WHERE id = {ph} AND lease_owner = {ph} AND status = 'processing'
            """,
            (worker_id, now, now, queue_id, worker_id),
        )
    completed = cur.rowcount > 0
    if not completed:
        conn.commit()
        return False

    # Store the result (idempotent: one result per queue row).
    row = _fetch_queue_by_id(conn, queue_id)
    if row is not None:
        user_id = int(_row_get(row, "user_id"))
        job_stable_id = _row_get(row, "job_stable_id")
        draft_type = _row_get(row, "draft_type")
        if is_pg_connection(conn):
            conn.execute(
                f"""
                INSERT INTO draft_results
                    (queue_id, user_id, job_stable_id, draft_type, content, created_at)
                VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                ON CONFLICT (queue_id) DO NOTHING
                """,
                (queue_id, user_id, job_stable_id, draft_type, content_json, now),
            )
        else:
            conn.execute(
                f"""
                INSERT OR IGNORE INTO draft_results
                    (queue_id, user_id, job_stable_id, draft_type, content, created_at)
                VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                """,
                (queue_id, user_id, job_stable_id, draft_type, content_json, now),
            )
    conn.commit()
    return True


def fail_draft(
    conn: Any,
    queue_id: int,
    worker_id: str,
    error: str,
) -> str:
    """
    Record a failed attempt. Returns the new status:
      'queued'   — will be retried (attempts < max_attempts)
      'failed'   — bounded retries exhausted, clear terminal state
    Retries reuse the same row: no duplicate draft, no review reset.
    """
    ph = placeholder(conn)
    now = _now()
    row = _fetch_queue_by_id(conn, queue_id)
    if row is None:
        return "missing"
    attempts = int(_row_get(row, "attempts") or 0)
    max_attempts = int(_row_get(row, "max_attempts") or 3)
    if _row_get(row, "lease_owner") != worker_id or _row_get(row, "status") != "processing":
        return "not_owner"

    if attempts >= max_attempts:
        new_status = "failed"
    else:
        new_status = "queued"

    conn.execute(
        f"""
        UPDATE draft_queue
        SET status = {ph},
            lease_owner = '',
            lease_expires_at = NULL,
            last_error = {ph},
            updated_at = {ph}
        WHERE id = {ph}
        """,
        (new_status, error[:500], now, queue_id),
    )
    conn.commit()
    return new_status


def _fetch_queue_by_id(conn: Any, queue_id: int) -> Optional[Any]:
    ph = placeholder(conn)
    cur = conn.execute(f"SELECT * FROM draft_queue WHERE id = {ph}", (queue_id,))
    return cur.fetchone()


def get_request_payload(conn: Any, queue_id: int) -> Dict[str, Any]:
    """Return the persisted request payload for a queue row ({} when absent)."""
    ph = placeholder(conn)
    cur = conn.execute(
        f"""
        SELECT r.request_payload
        FROM draft_queue q
        JOIN draft_requests r ON r.id = q.request_id
        WHERE q.id = {ph}
        """,
        (queue_id,),
    )
    row = cur.fetchone()
    if row is None:
        return {}
    raw = _row_get(row, "request_payload")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


# ── Read-back (user-scoped) ────────────────────────────────────────────────

def get_draft_result(
    conn: Any,
    user_id: int,
    queue_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Read a completed draft back, scoped to the requesting user.

    Returns None when the draft is not completed yet or belongs to another user.
    """
    ph = placeholder(conn)
    if queue_id is not None:
        cur = conn.execute(
            f"""
            SELECT q.id AS queue_id, q.status, q.job_stable_id, q.draft_type,
                   q.profile_version, r.content, q.completed_at
            FROM draft_queue q
            LEFT JOIN draft_results r ON r.queue_id = q.id
            WHERE q.id = {ph} AND q.user_id = {ph}
            """,
            (queue_id, user_id),
        )
    elif idempotency_key is not None:
        cur = conn.execute(
            f"""
            SELECT q.id AS queue_id, q.status, q.job_stable_id, q.draft_type,
                   q.profile_version, r.content, q.completed_at
            FROM draft_queue q
            LEFT JOIN draft_results r ON r.queue_id = q.id
            WHERE q.idempotency_key = {ph} AND q.user_id = {ph}
            """,
            (idempotency_key, user_id),
        )
    else:
        raise ValueError("queue_id or idempotency_key required")
    row = cur.fetchone()
    if row is None:
        return None
    out = {
        "queue_id": int(_row_get(row, "queue_id")),
        "status": _row_get(row, "status"),
        "job_stable_id": _row_get(row, "job_stable_id"),
        "draft_type": _row_get(row, "draft_type"),
        "profile_version": _row_get(row, "profile_version"),
        "completed_at": _row_get(row, "completed_at"),
        "content": json.loads(_row_get(row, "content")) if _row_get(row, "content") else None,
    }
    return out


def list_user_queue(conn: Any, user_id: int) -> List[Dict[str, Any]]:
    """List the requesting user's queue items (isolation: never other users')."""
    ph = placeholder(conn)
    cur = conn.execute(
        f"""
        SELECT id, job_stable_id, draft_type, profile_version, status,
               attempts, max_attempts, last_error, created_at, updated_at, completed_at
        FROM draft_queue
        WHERE user_id = {ph}
        ORDER BY id
        """,
        (user_id,),
    )
    rows = cur.fetchall()
    return [
        {
            "queue_id": int(_row_get(r, "id")),
            "job_stable_id": _row_get(r, "job_stable_id"),
            "draft_type": _row_get(r, "draft_type"),
            "profile_version": _row_get(r, "profile_version"),
            "status": _row_get(r, "status"),
            "attempts": int(_row_get(r, "attempts") or 0),
            "max_attempts": int(_row_get(r, "max_attempts") or 3),
            "last_error": _row_get(r, "last_error"),
            "created_at": _row_get(r, "created_at"),
            "updated_at": _row_get(r, "updated_at"),
            "completed_at": _row_get(r, "completed_at"),
        }
        for r in rows
    ]


# ── Worker loop ────────────────────────────────────────────────────────────

def run_draft_worker(
    conn_factory,
    worker_id: str,
    handler,
    poll_seconds: float = 1.0,
    lease_seconds: int = 60,
    max_cycles: Optional[int] = None,
) -> Dict[str, int]:
    """
    Run the draft worker loop until stopped (max_cycles=None) or exhausted.

    conn_factory: callable returning a fresh connection (sqlite or pg).
    handler: callable(row_dict, conn) -> content_dict; raising marks the attempt failed.
        The connection lets the handler read the persisted request payload.
    Restart-safe: on startup, expired leases are reclaimed by lease_next_draft.

    Returns {"processed": n, "failed": n, "idle_cycles": n}.
    """
    stats = {"processed": 0, "failed": 0, "idle_cycles": 0}
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        conn = conn_factory()
        try:
            item = lease_next_draft(conn, worker_id, lease_seconds=lease_seconds)
            if item is None:
                stats["idle_cycles"] += 1
                conn.close()
                if max_cycles is None:
                    time.sleep(poll_seconds)
                continue
            queue_id = int(item["id"])
            try:
                content = handler(item, conn)
                complete_draft(conn, queue_id, worker_id, content)
                stats["processed"] += 1
            except Exception as exc:  # bounded retry, never duplicate
                fail_draft(conn, queue_id, worker_id, str(exc))
                stats["failed"] += 1
                logger.warning(f"[draft-worker] queue_id={queue_id} attempt failed: {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return stats