"""
Company Board Registry for AutoBot v2.3.
Provides persistent, configurable management of ATS company job boards,
SSRF validation, refresh intervals, health tracking, and concurrency limits.
"""

import asyncio
import random
import sqlite3
from datetime import datetime
from typing import Any

from src.discovery.models import JobSourceConfig, SourceType
from src.discovery.security import (
    SSRFValidationError,
    validate_ats_url,
    validate_board_slug,
)
from src.storage.db import get_db_connection, get_db_path, init_db
from src.utils.logger import logger

# Default company boards: verified, public ATS endpoints with direct application forms
# (Greenhouse, Lever, Ashby). Zero login required, 100% guest forms.
DEFAULT_COMPANY_BOARDS: list[JobSourceConfig] = [
    JobSourceConfig(
        name="Cloudflare",
        source_type=SourceType.GREENHOUSE,
        board_token_or_slug="cloudflare",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Figma",
        source_type=SourceType.GREENHOUSE,
        board_token_or_slug="figma",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Datadog",
        source_type=SourceType.GREENHOUSE,
        board_token_or_slug="datadog",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Discord",
        source_type=SourceType.GREENHOUSE,
        board_token_or_slug="discord",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Ramp",
        source_type=SourceType.ASHBY,
        board_token_or_slug="ramp",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Notion",
        source_type=SourceType.ASHBY,
        board_token_or_slug="notion",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
    JobSourceConfig(
        name="Lever Demo",
        source_type=SourceType.LEVER,
        board_token_or_slug="leverdemo",
        refresh_interval=3600,
        concurrency_limit=2,
    ),
]


class BoardRegistry:
    """
    Manages configured ATS company job boards with persistence in SQLite,
    health monitoring, refresh intervals, and concurrency limits.
    """

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or get_db_path()
        init_db(self.db_path)
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._seed_default_boards_if_empty()

    def _seed_default_boards_if_empty(self) -> None:
        """Seed default verified public ATS boards if table is empty."""
        with get_db_connection(self.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM job_sources")
            count = cur.fetchone()[0]
            if count == 0:
                now = datetime.now().isoformat()
                for b in DEFAULT_COMPANY_BOARDS:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO job_sources (
                            name, source_type, board_token_or_slug, base_url, is_active,
                            refresh_interval, status, last_synced_at, concurrency_limit,
                            failure_count, last_error, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b.name,
                            b.source_type.value,
                            b.board_token_or_slug,
                            b.base_url,
                            1 if b.is_active else 0,
                            b.refresh_interval,
                            b.status,
                            "",
                            b.concurrency_limit,
                            0,
                            "",
                            now,
                        ),
                    )
                conn.commit()

    def get_boards(self, active_only: bool = False, *, limit: int = 500, offset: int = 0, health: bool = False, providers: list[str] | None = None, due_only: bool = False) -> list[JobSourceConfig]:
        """Fetch a bounded page of registered boards from SQLite."""
        with get_db_connection(self.db_path) as conn:
            query = "SELECT * FROM job_sources"
            params: list[object] = []
            conditions = []
            if active_only:
                conditions.append("is_active = 1 AND status != 'paused'")
            if providers is not None:
                if not providers:
                    return []
                conditions.append("source_type IN (" + ",".join("?" for _ in providers) + ")")
                params.extend(providers)
            if due_only:
                conditions.append("(next_sync_at IS NULL OR next_sync_at='' OR next_sync_at<=?)")
                params.append(datetime.now().isoformat())
            if conditions:
                query += " WHERE " + " AND ".join(conditions)
            query += (" ORDER BY (last_synced_at != '') DESC, last_retrieved_count DESC, name, id" if health else " ORDER BY id ASC")
            query += " LIMIT ? OFFSET ?"
            params.extend([max(1, min(500, limit)), max(0, offset)])

            rows = conn.execute(query, params).fetchall()
            configs: list[JobSourceConfig] = []
            for r in rows:
                row_dict = dict(r)
                # Map source_type string to Enum safely
                st_str = row_dict.get("source_type", "manual")
                try:
                    st = SourceType(st_str)
                except ValueError:
                    st = SourceType.MANUAL

                configs.append(
                    JobSourceConfig(
                        name=row_dict.get("name", ""),
                        source_type=st,
                        board_token_or_slug=row_dict.get("board_token_or_slug", ""),
                        base_url=row_dict.get("base_url"),
                        is_active=bool(row_dict.get("is_active", 1)),
                        refresh_interval=int(row_dict.get("refresh_interval", 3600)),
                        status=str(row_dict.get("status", "active")),
                        last_synced_at=row_dict.get("last_synced_at") or None,
                        concurrency_limit=int(row_dict.get("concurrency_limit", 2)),
                        failure_count=int(row_dict.get("failure_count", 0)),
                        last_error=str(row_dict.get("last_error", "")),
                        last_success_at=row_dict.get("last_success_at") or None,
                        last_failure_at=row_dict.get("last_failure_at") or None,
                        next_sync_at=row_dict.get("next_sync_at") or None,
                        last_sync_complete=bool(row_dict.get("last_sync_complete", 0)),
                        last_retrieved_count=int(row_dict.get("last_retrieved_count", 0)),
                        last_expired_count=int(row_dict.get("last_expired_count", 0)),
                    )
                )
            return configs

    def get_due_boards_batch(self, limit: int = 20) -> list[JobSourceConfig]:
        """
        SQL-level bounded priority fetch for due boards across large registries (100k+ boards).
        Reserve a tenth each for unvisited and overdue boards when the budget permits.
        """
        now_iso = datetime.now().isoformat()
        safe_limit = max(1, int(limit or 20))
        aging_slots = max(1, safe_limit // 10)
        prio_slots = max(1, safe_limit - aging_slots)

        def _row_to_cfg(r: sqlite3.Row) -> JobSourceConfig:
            d = dict(r)
            try:
                st = SourceType(d.get("source_type", "manual"))
            except ValueError:
                st = SourceType.MANUAL
            return JobSourceConfig(
                name=d.get("name", ""),
                source_type=st,
                board_token_or_slug=d.get("board_token_or_slug", ""),
                base_url=d.get("base_url"),
                is_active=bool(d.get("is_active", 1)),
                refresh_interval=int(d.get("refresh_interval", 3600)),
                status=str(d.get("status", "active")),
                last_synced_at=d.get("last_synced_at") or None,
                concurrency_limit=int(d.get("concurrency_limit", 2)),
                failure_count=int(d.get("failure_count", 0)),
                last_error=str(d.get("last_error", "")),
                last_success_at=d.get("last_success_at") or None,
                last_failure_at=d.get("last_failure_at") or None,
                next_sync_at=d.get("next_sync_at") or None,
                last_sync_complete=bool(d.get("last_sync_complete", 0)),
                last_retrieved_count=int(d.get("last_retrieved_count", 0)),
                last_expired_count=int(d.get("last_expired_count", 0)),
            )

        with get_db_connection(self.db_path) as conn:
            new_rows = conn.execute("""
                SELECT * FROM job_sources WHERE is_active=1 AND status!='paused'
                AND coalesce(last_synced_at,'')='' AND coalesce(next_sync_at,'')<=?
                ORDER BY failure_count,id LIMIT ?""",(now_iso,safe_limit//10)).fetchall()
            prio_rows = conn.execute(
                """
                SELECT * FROM job_sources
                WHERE is_active = 1 AND status != 'paused'
                  AND (next_sync_at IS NULL OR next_sync_at = '' OR next_sync_at <= ?)
                ORDER BY
                    CASE
                        WHEN activity_tier = 'tier_s' THEN 0
                        WHEN activity_tier = 'frequent' THEN 1
                        WHEN activity_tier = 'regular' THEN 2
                        WHEN last_synced_at = '' THEN 3
                        WHEN activity_tier = 'normal' THEN 4
                        WHEN activity_tier = 'low' THEN 5
                        ELSE 6
                    END,
                    CASE WHEN source_type IN ('greenhouse', 'lever', 'ashby', 'smartrecruiters', 'workable', 'personio', 'recruitee', 'peopleforce', 'manatal', 'talexio', 'jibe', 'eightfold') THEN 0 ELSE 1 END,
                    COALESCE(NULLIF(next_sync_at, ''), '1970') ASC
                LIMIT ?
                """,
                (now_iso, prio_slots),
            ).fetchall()

            aging_rows = conn.execute(
                """
                SELECT * FROM job_sources
                WHERE is_active = 1 AND status != 'paused'
                  AND (next_sync_at IS NULL OR next_sync_at = '' OR next_sync_at <= ?)
                  AND last_synced_at != ''
                ORDER BY next_sync_at ASC
                LIMIT ?
                """,
                (now_iso, aging_slots),
            ).fetchall()

        seen: set[tuple[str, str]] = set()
        out: list[JobSourceConfig] = []
        for r in list(new_rows) + list(prio_rows[:max(0,prio_slots-len(new_rows))]) + list(aging_rows) + list(prio_rows):
            cfg = _row_to_cfg(r)
            k = (cfg.source_type.value, cfg.board_token_or_slug)
            if k not in seen:
                seen.add(k)
                out.append(cfg)
        return out[:safe_limit]

    def get_http_cache_headers(self, source_type: str, board_slug: str) -> dict[str, str]:
        """Return stored ETag / Last-Modified headers for conditional HTTP fetching."""
        with get_db_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT etag, last_modified_hdr FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                (source_type.lower().strip(), board_slug.strip()),
            ).fetchone()
        hdrs: dict[str, str] = {}
        if row:
            if row[0]:
                hdrs["If-None-Match"] = row[0]
            if row[1]:
                hdrs["If-Modified-Since"] = row[1]
        return hdrs

    def save_http_cache_headers(self, source_type: str, board_slug: str, etag: str = "", last_modified: str = "") -> None:
        if not etag and not last_modified:
            return
        with get_db_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE job_sources SET etag = CASE WHEN ? != '' THEN ? ELSE etag END, last_modified_hdr = CASE WHEN ? != '' THEN ? ELSE last_modified_hdr END WHERE source_type = ? AND board_token_or_slug = ?",
                (etag, etag, last_modified, last_modified, source_type.lower().strip(), board_slug.strip()),
            )
            conn.commit()

    def get_board(self, source_type: str, board_slug: str) -> JobSourceConfig | None:
        """Fetch a specific board by source type and slug."""
        with get_db_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                (source_type.lower().strip(), board_slug.strip()),
            ).fetchone()
            if not row:
                return None
            row_dict = dict(row)
            try:
                st = SourceType(row_dict.get("source_type", "manual"))
            except ValueError:
                st = SourceType.MANUAL
            return JobSourceConfig(
                name=row_dict.get("name", ""),
                source_type=st,
                board_token_or_slug=row_dict.get("board_token_or_slug", ""),
                base_url=row_dict.get("base_url"),
                is_active=bool(row_dict.get("is_active", 1)),
                refresh_interval=int(row_dict.get("refresh_interval", 3600)),
                status=str(row_dict.get("status", "active")),
                last_synced_at=row_dict.get("last_synced_at") or None,
                concurrency_limit=int(row_dict.get("concurrency_limit", 2)),
                failure_count=int(row_dict.get("failure_count", 0)),
                last_error=str(row_dict.get("last_error", "")),
                last_success_at=row_dict.get("last_success_at") or None,
                last_failure_at=row_dict.get("last_failure_at") or None,
                next_sync_at=row_dict.get("next_sync_at") or None,
                last_sync_complete=bool(row_dict.get("last_sync_complete", 0)),
                last_retrieved_count=int(row_dict.get("last_retrieved_count", 0)),
                last_expired_count=int(row_dict.get("last_expired_count", 0)),
            )

    def add_board(
        self,
        name: str,
        source_type: str,
        board_slug: str,
        base_url: str | None = None,
        refresh_interval: int = 3600,
        concurrency_limit: int = 2,
    ) -> JobSourceConfig:
        """
        Validate and register a new company board with SSRF protection.
        """
        # 1. Validate board slug
        valid_slug = validate_board_slug(board_slug)

        # 2. Validate source type
        st_clean = source_type.lower().strip()
        try:
            st_enum = SourceType(st_clean)
        except ValueError:
            raise SSRFValidationError(
                f"Unsupported source type '{source_type}'. Permitted: {[s.value for s in SourceType]}"
            )

        # 3. Validate base_url if provided
        if base_url:
            validate_ats_url(base_url, expected_source_type=st_enum)

        name_clean = name.strip() or f"{st_clean.capitalize()}:{valid_slug}"
        now = datetime.now().isoformat()

        with get_db_connection(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO job_sources (
                    name, source_type, board_token_or_slug, base_url, is_active,
                    refresh_interval, status, last_synced_at, concurrency_limit,
                    failure_count, last_error, created_at
                ) VALUES (?, ?, ?, ?, 1, ?, 'active', '', ?, 0, '', ?)
                ON CONFLICT(source_type, board_token_or_slug) DO UPDATE SET
                    name = excluded.name,
                    base_url = excluded.base_url,
                    refresh_interval = excluded.refresh_interval,
                    concurrency_limit = excluded.concurrency_limit,
                    is_active = 1,
                    status = 'active'
                """,
                (name_clean, st_clean, valid_slug, base_url, refresh_interval, concurrency_limit, now),
            )
            conn.commit()

        logger.info(f"[discovery]Registered company board '{name_clean}' ({st_clean}:{valid_slug})")
        return JobSourceConfig(
            name=name_clean,
            source_type=st_enum,
            board_token_or_slug=valid_slug,
            base_url=base_url,
            is_active=True,
            refresh_interval=refresh_interval,
            status="active",
            concurrency_limit=concurrency_limit,
        )

    def record_sync_success(
        self,
        source_type: str,
        board_slug: str,
        retrieved_count: int = 0,
        expired_count: int = 0,
        is_complete: bool = True,
        jobs_added: int = 0,
    ) -> None:
        """
        Mark board synchronization successful and dynamically adapt polling tier:
        - frequent (1800s / 30m): added new jobs OR >= 15 active roles
        - regular (7200s / 2h): 1-14 active roles
        - low (86400s / 24h): first empty sync
        - inactive (259200s-604800s / 3-7d): repeated empty syncs
        """
        now = datetime.now()
        now_iso = now.isoformat()
        with get_db_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT empty_streak FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                (source_type.lower().strip(), board_slug.strip()),
            ).fetchone()
            prev_streak = int(row[0]) if row and row[0] is not None else 0

            if jobs_added >= 2 or retrieved_count >= 50:
                tier = "frequent"
                interval = 600   # Tier S: 10-minute high-velocity polling
                streak = 0
            elif jobs_added > 0 or retrieved_count >= 15:
                tier = "frequent"
                interval = 900   # Tier A: 15-minute active tech polling
                streak = 0
            elif retrieved_count >= 5:
                tier = "regular"
                interval = 3600  # Tier B: 1-hour regular polling
                streak = 0
            elif retrieved_count >= 1:
                tier = "regular"
                interval = 7200  # Tier C-fast: 2-hour polling
                streak = 0
            elif prev_streak == 0:
                tier = "low"
                interval = 86400
                streak = 1
            else:
                tier = "inactive"
                streak = prev_streak + 1
                interval = min(604800, 259200 * (2 ** min(streak - 2, 2)))

            next_sync = datetime.fromtimestamp(now.timestamp() + interval + random.uniform(0,min(30,interval/20))).isoformat()

            conn.execute(
                """
                UPDATE job_sources
                SET last_synced_at = ?,
                    last_success_at = ?,
                    next_sync_at = ?,
                    refresh_interval = ?,
                    activity_tier = ?,
                    empty_streak = ?,
                    jobs_added_last_run = ?,
                    failure_count = 0,
                    last_error = '',
                    status = 'active',
                    last_sync_complete = ?,
                    last_retrieved_count = ?,
                    last_expired_count = ?
                WHERE source_type = ? AND board_token_or_slug = ?
                """,
                (
                    now_iso,
                    now_iso,
                    next_sync,
                    interval,
                    tier,
                    streak,
                    jobs_added,
                    1 if is_complete else 0,
                    retrieved_count,
                    expired_count,
                    source_type.lower().strip(),
                    board_slug.strip(),
                ),
            )
            conn.commit()

    def record_sync_failure(
        self,
        source_type: str,
        board_slug: str,
        error_msg: str,
        is_complete: bool = False,
    ) -> None:
        """Record board synchronization error without false deactivation, scheduling exponential retry."""
        now = datetime.now()
        now_iso = now.isoformat()
        with get_db_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT failure_count, refresh_interval FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                (source_type.lower().strip(), board_slug.strip()),
            ).fetchone()
            fc = (row[0] if row and row[0] is not None else 0) + 1
            interval = (row[1] if row and row[1] is not None else 3600)
            # Bounded exponential backoff: 30s * 2^(fc), max interval
            backoff_sec = min(interval, 30 * (2 ** min(fc, 6)))
            next_sync = datetime.fromtimestamp(now.timestamp() + backoff_sec).isoformat()
            new_status = "error" if fc >= 5 else "active"

            conn.execute(
                """
                UPDATE job_sources
                SET failure_count = ?,
                    last_error = ?,
                    last_failure_at = ?,
                    next_sync_at = ?,
                    last_sync_complete = ?,
                    status = ?
                WHERE source_type = ? AND board_token_or_slug = ?
                """,
                (
                    fc,
                    str(error_msg)[:500],
                    now_iso,
                    next_sync,
                    1 if is_complete else 0,
                    new_status,
                    source_type.lower().strip(),
                    board_slug.strip(),
                ),
            )
            conn.commit()

    def record_sync_run(
        self,
        sync_run_id: str,
        source_name: str,
        source_type: str,
        board_slug: str,
        status: str,
        is_complete: bool,
        total_retrieved: int,
        new_jobs: int,
        updated_jobs: int,
        duplicates_removed: int,
        expired_jobs: int,
        error_message: str = "",
        started_at: str = "",
        completed_at: str = "",
    ) -> None:
        """Persist a completed sync run record into sync_runs."""
        with get_db_connection(self.db_path) as conn:
            # Find source_id if present
            src_row = conn.execute(
                "SELECT id FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                (source_type.lower().strip(), board_slug.strip()),
            ).fetchone()
            source_id = src_row[0] if src_row else None

            conn.execute(
                """
                INSERT OR REPLACE INTO sync_runs (
                    sync_run_id, source_id, source_name, source_type, board_slug,
                    status, is_complete, total_retrieved, new_jobs,
                    updated_jobs, duplicates_removed, expired_jobs,
                    error_message, started_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sync_run_id,
                    source_id,
                    source_name,
                    source_type.lower().strip(),
                    board_slug.strip(),
                    status,
                    1 if is_complete else 0,
                    total_retrieved,
                    new_jobs,
                    updated_jobs,
                    duplicates_removed,
                    expired_jobs,
                    str(error_message)[:500],
                    started_at,
                    completed_at,
                ),
            )
            conn.commit()

    def get_sync_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch historical sync runs."""
        with get_db_connection(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_semaphore(self, source_type: str, limit: int = 2) -> asyncio.Semaphore:
        """Get or create concurrency semaphore for source type."""
        key = source_type.lower().strip()
        if key in ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "personio", "recruitee", "teamtailor", "pinpoint"):
            limit = min(2, limit)
        if key not in self._semaphores:
            self._semaphores[key] = asyncio.Semaphore(max(1, limit))
        return self._semaphores[key]

    def promote_boards_to_tier_s(
        self,
        board_pairs: list[tuple[str, str]],
        refresh_interval: int = 600,
    ) -> int:
        """Promote specific (source_type, board_slug) pairs to 10-min Tier S fast polling immediately."""
        if not board_pairs:
            return 0
        now_iso = datetime.now().isoformat()
        updated = 0
        with get_db_connection(self.db_path) as conn:
            for stype, slug in board_pairs:
                cur = conn.execute(
                    """
                    UPDATE job_sources
                    SET activity_tier = 'tier_s',
                        refresh_interval = ?,
                        next_sync_at = ?,
                        status = 'active',
                        is_active = 1
                    WHERE source_type = ? AND board_token_or_slug = ?
                    """,
                    (max(300, int(refresh_interval)), now_iso, stype.lower().strip(), slug.strip()),
                )
                updated += cur.rowcount
            conn.commit()
        return updated

    def promote_boards_for_keywords(self, keywords: list[str], limit: int = 100) -> int:
        """Promote active boards recently publishing matching roles (e.g. from user resume) into Tier S."""
        clean_kws = [str(k).strip().lower() for k in (keywords or []) if len(str(k).strip()) >= 3][:8]
        if not clean_kws:
            return 0
        clauses = " OR ".join("LOWER(title) LIKE ?" for _ in clean_kws)
        params: list[Any] = [f"%{kw}%" for kw in clean_kws] + [limit]
        with get_db_connection(self.db_path) as conn:
            pairs = conn.execute(
                f"""
                SELECT DISTINCT ats_provider, ats_tenant
                FROM canonical_jobs
                WHERE closed_at = '' AND ats_provider != '' AND ats_tenant != '' AND ({clauses})
                LIMIT ?
                """,
                params,
            ).fetchall()
        return self.promote_boards_to_tier_s([(r[0], r[1]) for r in pairs])
