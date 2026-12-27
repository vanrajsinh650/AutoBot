"""
Persistent crawl task queue & domain career crawler with shared URL cache.
"""

from datetime import datetime
import sqlite3
from typing import Any, Dict, List


class PersistentCrawlQueue:
    """SQLite-backed crawl task queue and shared URL cache."""

    def enqueue_task(self, conn: sqlite3.Connection, task_type: str, target_key: str, target_url: str = "", priority: int = 50) -> None:
        now = datetime.now().isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO crawl_tasks (task_type, target_key, target_url, priority, status, attempts, next_run_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (task_type, target_key, target_url, priority, now, now, now),
        )

    def fetch_due_tasks(self, conn: sqlite3.Connection, limit: int = 20) -> List[Dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, task_type, target_key, target_url, priority, attempts
            FROM crawl_tasks
            WHERE status = 'pending'
            ORDER BY priority ASC, id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {"id": r[0], "task_type": r[1], "target_key": r[2], "target_url": r[3], "priority": r[4], "attempts": r[5]}
            for r in rows
        ]

    def mark_done(self, conn: sqlite3.Connection, task_id: int, status: str = "completed", error: str = "") -> None:
        now = datetime.now().isoformat()
        conn.execute(
            "UPDATE crawl_tasks SET status = ?, attempts = attempts + 1, last_error = ?, updated_at = ? WHERE id = ?",
            (status, error, now, task_id),
        )
