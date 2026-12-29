"""
Discovery Scheduler & Background Synchronization Worker for AutoBot v2.3.1.
Consumes per-board refresh_interval and concurrency_limit, prevents concurrent duplicate syncs,
implements bounded exponential backoff with jitter for rate limits / 5xx errors,
isolates failures per board, and supports graceful startup, shutdown, and restart recovery.
"""

import asyncio
from datetime import datetime
import json
import os
import random
import sqlite3
import time
from typing import Any, Dict, List, Optional
import uuid
import aiohttp

from src.discovery.board_registry import BoardRegistry
from src.discovery.models import JobSourceConfig, NormalizedJob
from src.discovery.registry import FetchSourceResult, JobDiscoveryEngine
from src.storage.db import (
    acquire_scheduler_lease,
    get_db_connection,
    get_db_path,
    get_scheduler_lease,
    init_db,
    release_scheduler_lease,
    renew_scheduler_lease,
)
from src.utils.logger import logger


class DiscoveryScheduler:
    """
    Background worker orchestrating recurring synchronization of registered ATS job boards.
    """

    def __init__(self, db_path: Optional[str] = None, poll_interval_sec: float = 5.0, worker_id: Optional[str] = None):
        self.db_path = db_path or get_db_path()
        init_db(self.db_path)
        self.engine = JobDiscoveryEngine(self.db_path)
        self.registry: BoardRegistry = self.engine.board_registry
        self.poll_interval_sec = poll_interval_sec
        self.worker_id = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._running: bool = False
        self._paused: bool = False
        self._task: Optional[asyncio.Task] = None
        self._board_locks: Dict[str, asyncio.Lock] = {}
        self._persist_lock: asyncio.Lock = asyncio.Lock()
        self._cycles_completed: int = 0
        self._last_cycle_at: str = ""
        self._last_fast_feeds_ts: float = 0.0

    def pause(self) -> None:
        self._paused = True
        logger.info("[scheduler]Discovery scheduler paused.")

    def resume(self) -> None:
        self._paused = False
        logger.info("[scheduler]Discovery scheduler resumed.")

    @property
    def is_paused(self) -> bool:
        return self._paused

    def get_status(self) -> Dict[str, Any]:
        with get_db_connection(self.db_path) as conn:
            pending_tasks = conn.execute("SELECT COUNT(*) FROM crawl_tasks WHERE status = 'pending'").fetchone()[0]
            completed_tasks = conn.execute("SELECT COUNT(*) FROM crawl_tasks WHERE status = 'completed'").fetchone()[0]
            active_boards = conn.execute("SELECT COUNT(*) FROM job_sources WHERE is_active = 1").fetchone()[0]
            tier_rows = conn.execute(
                "SELECT activity_tier, COUNT(*) FROM job_sources WHERE is_active = 1 GROUP BY activity_tier"
            ).fetchall()
            tiers = {str(r[0]): int(r[1]) for r in tier_rows}
        return {
            "running": self._running,
            "paused": self._paused,
            "worker_id": self.worker_id,
            "cycles_completed": self._cycles_completed,
            "last_cycle_at": self._last_cycle_at,
            "pending_crawl_tasks": pending_tasks,
            "completed_crawl_tasks": completed_tasks,
            "active_boards": active_boards,
            "fast_tier_boards": tiers.get("tier_s", 0) + tiers.get("frequent", 0),
            "tier_counts": tiers,
        }

    def acquire_lease(self, resource_key: str, ttl_seconds: int = 60) -> Optional[str]:
        """
        Attempt to acquire a database-backed distributed lease across worker processes.
        Returns the unique ownership token if successful; None if lease held by another worker.
        """
        token = f"{self.worker_id}:{uuid.uuid4().hex[:12]}"
        meta = json.dumps({"worker_id": self.worker_id, "pid": os.getpid()})
        ok = acquire_scheduler_lease(resource_key, token, ttl_seconds=ttl_seconds, metadata=meta, db_path=self.db_path)
        return token if ok else None

    def renew_lease(self, resource_key: str, token: str, ttl_seconds: int = 60) -> bool:
        """Extend an active lease if still owned by token."""
        return renew_scheduler_lease(resource_key, token, ttl_seconds=ttl_seconds, db_path=self.db_path)

    def release_lease(self, resource_key: str, token: str) -> bool:
        """Safely release the lease matching the ownership token."""
        return release_scheduler_lease(resource_key, token, db_path=self.db_path)

    def _get_board_lock(self, source_type: str, board_slug: str) -> asyncio.Lock:
        """Get or initialize mutual exclusion lock for a specific ATS board."""
        key = f"{source_type.lower().strip()}:{board_slug.strip()}"
        if key not in self._board_locks:
            self._board_locks[key] = asyncio.Lock()
        return self._board_locks[key]

    def is_due_for_sync(self, source: JobSourceConfig) -> bool:
        """
        Check if a job source is due for synchronization based on its scheduled time.
        Supports restart recovery when next_sync_at is overdue or not set.
        """
        if not source.is_active or source.status == "paused":
            return False

        if not source.next_sync_at:
            # First run or restarted without schedule
            return True

        try:
            scheduled_time = datetime.fromisoformat(source.next_sync_at)
            return datetime.now() >= scheduled_time
        except Exception:
            return True

    def calculate_backoff(self, failure_count: int, refresh_interval: int) -> float:
        """
        Calculate bounded exponential backoff with jitter for transient errors and rate limits.
        Formula: min(refresh_interval, 10 * (2 ** min(failure_count, 6))) + uniform(0.5, 3.0)
        """
        base = min(float(refresh_interval), 10.0 * (2 ** min(failure_count, 6)))
        jitter = random.uniform(0.5, 3.0)
        return round(base + jitter, 2)

    async def sync_board(
        self,
        source: JobSourceConfig,
        session: aiohttp.ClientSession,
        force: bool = False,
    ) -> Optional[FetchSourceResult]:
        """
        Execute an isolated sync for a single board with concurrency and duplicate sync prevention.
        One failing board will never crash or halt other boards.
        """
        lock = self._get_board_lock(source.source_type.value, source.board_token_or_slug)

        if lock.locked():
            logger.info(
                f"[scheduler]Sync already in progress for '{source.name}' ({source.board_token_or_slug}). Skipping concurrent invocation."
            )
            return None

        if not force and not self.is_due_for_sync(source):
            return None

        resource_key = f"{source.source_type.value}:{source.board_token_or_slug}"
        # Multi-process lease acquisition offloaded from event loop to avoid SQLite wait blocking HTTP handlers
        lease_ttl = max(60, int(source.refresh_interval) if getattr(source, "refresh_interval", None) else 60)
        lease_token = await asyncio.to_thread(self.acquire_lease, resource_key, lease_ttl)
        if not lease_token:
            logger.info(
                f"[scheduler]Board '{source.name}' ({resource_key}) is leased by another worker process. Skipping concurrent sync."
            )
            return None

        from src.discovery.adapters.throttle import request_count, storage
        token = request_count.set(0)
        location = storage.set(self.db_path)
        started = time.monotonic()
        fetched = None
        ok = False
        try:
            async with lock:
                logger.info(f"[scheduler]Starting sync for '{source.name}' ({source.source_type.value}:{source.board_token_or_slug})")
                try:
                    res: FetchSourceResult = await self.engine._fetch_single_source(source, session)
                    fetched = time.monotonic()
                    src, jobs, err = res
                    is_complete = res.is_complete

                    if err is None and getattr(res, "not_modified", False):
                        def _touch_304() -> None:
                            with self.engine._DB_WRITE_LOCK:
                                self.registry.record_sync_success(
                                    source_type=src.source_type.value,
                                    board_slug=src.board_token_or_slug,
                                    retrieved_count=src.last_retrieved_count,
                                    expired_count=0,
                                    is_complete=True,
                                    jobs_added=0,
                                )
                        async with self._persist_lock:
                            await asyncio.to_thread(_touch_304)
                        logger.info(f"[scheduler]HTTP 304 Not Modified for '{source.name}' (zero delta skipped).")
                        ok = True
                        return res

                    if err is None and isinstance(jobs, list):
                        # Serialize persistence via asyncio.Lock before to_thread so blocked threads never starve the ThreadPoolExecutor
                        async with self._persist_lock:
                            await asyncio.to_thread(
                                self.engine.persist_and_update_freshness,
                                src,
                                jobs,
                                is_complete=is_complete,
                                lease_token=lease_token,
                            )
                            if is_complete and (getattr(res, "etag", "") or getattr(res, "last_modified", "")):
                                def _save_etag() -> None:
                                    with self.engine._DB_WRITE_LOCK:
                                        self.registry.save_http_cache_headers(
                                            src.source_type.value,
                                            src.board_token_or_slug,
                                            etag=getattr(res, "etag", ""),
                                            last_modified=getattr(res, "last_modified", ""),
                                        )
                                await asyncio.to_thread(_save_etag)
                        ok = bool(is_complete)
                        logger.info(
                            f"[scheduler]Sync completed for '{source.name}': {len(jobs)} jobs (is_complete={is_complete})"
                        )
                    else:
                        # Transient or 429 failure: calculate bounded jittered backoff off event loop
                        def _schedule_backoff() -> tuple[str, float]:
                            with get_db_connection(self.db_path) as conn:
                                row = conn.execute(
                                    "SELECT failure_count FROM job_sources WHERE source_type = ? AND board_token_or_slug = ?",
                                    (source.source_type.value, source.board_token_or_slug),
                                ).fetchone()
                                fc = (row[0] if row else 0)
                            b_delay = self.calculate_backoff(fc, source.refresh_interval)
                            n_retry = datetime.fromtimestamp(datetime.now().timestamp() + b_delay).isoformat()
                            with get_db_connection(self.db_path) as conn:
                                conn.execute(
                                    "UPDATE job_sources SET next_sync_at = ? WHERE source_type = ? AND board_token_or_slug = ?",
                                    (n_retry, source.source_type.value, source.board_token_or_slug),
                                )
                                conn.commit()
                            return n_retry, b_delay

                        next_retry, backoff_delay = await asyncio.to_thread(_schedule_backoff)
                        logger.warning(
                            f"[scheduler]Sync failure on '{source.name}': {err}. Backoff retry scheduled at {next_retry} (+{backoff_delay}s)"
                        )

                    return res
                except Exception as e:
                    err_desc = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    logger.error(f"[scheduler]Unhandled exception during sync of '{source.name}': {err_desc}")
                    await asyncio.to_thread(self.registry.record_sync_failure, source.source_type.value, source.board_token_or_slug, err_desc)
                    return FetchSourceResult(source, None, e, is_complete=False)
        finally:
            count = request_count.get()
            request_count.reset(token)
            storage.reset(location)
            end = time.monotonic()
            await asyncio.to_thread(self.release_lease, resource_key, lease_token)
            if count:
                def record():
                    with get_db_connection(self.db_path) as db:
                        db.execute("""insert into board_observations(provider,tenant,requests,fetch_ms,process_ms,success)
                            values(?,?,?,?,?,?)""",(source.source_type.value,source.board_token_or_slug,count,
                            round(((fetched or end)-started)*1000),round((end-(fetched or end))*1000),int(ok)))
                        db.execute("delete from board_observations where ts<unixepoch()-604800")
                try:
                    await asyncio.to_thread(record)
                except sqlite3.Error:
                    logger.warning("Board timing unavailable")

    def recover_stale_tasks(self) -> int:
        """Reset interrupted running crawl tasks and clean expired leases on startup."""
        now_iso = datetime.now().isoformat()
        with get_db_connection(self.db_path) as conn:
            cur = conn.execute(
                "UPDATE crawl_tasks SET status = 'pending', updated_at = ? WHERE status = 'running'",
                (now_iso,),
            )
            conn.execute("DELETE FROM scheduler_leases WHERE expires_at < ?", (now_iso,))
            conn.commit()
            return cur.rowcount

    async def run_sync_cycle(self, session: Optional[aiohttp.ClientSession] = None, batch_limit: int = 10) -> List[FetchSourceResult]:
        """Inspect registered boards using SQL-bounded priority queue with starvation prevention."""
        batch = await asyncio.to_thread(self.registry.get_due_boards_batch, batch_limit)
        if not batch:
            return []

        logger.info(f"[scheduler]Syncing adaptive priority batch of {len(batch)} due boards.")
        close_session = False
        if session is None:
            session = aiohttp.ClientSession()
            close_session = True

        results: List[FetchSourceResult] = []
        provider_failures: Dict[str, int] = {}
        try:
            bounded_batch = []
            for b in batch:
                p = b.source_type.value
                if provider_failures.get(p, 0) >= 8:
                    continue
                bounded_batch.append(b)
            tasks = [self.sync_board(board, session, force=False) for board in bounded_batch]
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
            for r in raw_results:
                if isinstance(r, FetchSourceResult):
                    results.append(r)
                    if r.error is not None:
                        p = r.src.source_type.value
                        provider_failures[p] = provider_failures.get(p, 0) + 1
                elif isinstance(r, Exception):
                    logger.error(f"[scheduler]Task exception in sync cycle: {r}")
            # Evaluate deduplicated job alerts after discovering new jobs
            if any(isinstance(r, FetchSourceResult) and r.jobs for r in results):
                try:
                    from src.discovery.alerts import evaluate_alerts
                    with get_db_connection(self.db_path) as conn:
                        evaluate_alerts(conn)
                        conn.commit()
                except Exception:
                    pass
        finally:
            if close_session and not session.closed:
                await session.close()

        return results

    async def process_crawl_queue(
        self,
        session: Optional[aiohttp.ClientSession] = None,
        limit: int = 20,
    ) -> int:
        """Process pending `crawl_tasks` (newly discovered ATS boards or career URL discovery) off the event loop."""
        from src.discovery.crawlers.career_crawler import PersistentCrawlQueue
        from src.discovery.models import SourceType
        from src.discovery.orchestrator import DiscoveryOrchestrator
        from src.discovery.sources.base import BoardCandidate, ConnectorResult
        from src.discovery.sources.datasets.career_scout import detect_ats_links_in_html

        queue = PersistentCrawlQueue()

        def _fetch_due():
            with get_db_connection(self.db_path) as conn:
                return queue.fetch_due_tasks(conn, limit=limit)

        def _mark_task(task_id: int, status: str = "completed", error: str = "") -> None:
            with get_db_connection(self.db_path) as conn:
                queue.mark_done(conn, task_id, status=status, error=error)
                conn.commit()

        due = await asyncio.to_thread(_fetch_due)
        if not due:
            return 0

        close_session = session is None
        if session is None:
            session = aiohttp.ClientSession()

        processed = 0
        try:
            for task in due:
                if self._paused:
                    break
                if task["task_type"] == "board_sync":
                    parts = task["target_key"].split(":")
                    if len(parts) >= 2:
                        prov, slug = parts[0], parts[1]
                        try:
                            st = SourceType(prov)
                            cfg = JobSourceConfig(
                                name=slug,
                                source_type=st,
                                board_token_or_slug=slug,
                                base_url=task["target_url"] or None,
                            )
                            res = await self.sync_board(cfg, session, force=True)
                            if res and res.error is None:
                                await asyncio.to_thread(_mark_task, task["id"], "completed", "")
                            else:
                                await asyncio.to_thread(_mark_task, task["id"], "failed", str(getattr(res, "error", "sync_error")))
                            processed += 1
                            await asyncio.sleep(0.05)
                            continue
                        except Exception as exc:
                            await asyncio.to_thread(_mark_task, task["id"], "failed", str(exc))
                            continue
                elif task["task_type"] == "career_discovery" and task.get("target_url"):
                    base_url = str(task["target_url"]).rstrip("/")
                    discovered_boards: list[BoardCandidate] = []
                    try:
                        for suffix in ("/careers", "/jobs", ""):
                            probe_url = f"{base_url}{suffix}"
                            try:
                                async with session.get(
                                    probe_url,
                                    headers={"User-Agent": "AutoBot-Discovery/2.4"},
                                    timeout=aiohttp.ClientTimeout(total=8),
                                    allow_redirects=True,
                                ) as resp:
                                    if resp.status != 200:
                                        continue
                                    html_text = await resp.text(errors="replace")
                                    for b in detect_ats_links_in_html(html_text, base_url=str(resp.url)):
                                        discovered_boards.append(b)
                                    if discovered_boards:
                                        break
                            except Exception:
                                continue
                        if discovered_boards:
                            async with self._persist_lock:
                                await DiscoveryOrchestrator(self.db_path).ingest_connector_result(
                                    ConnectorResult("career_discovery", boards=discovered_boards, status="ok"),
                                    live_verify_forms=False,
                                    register_active_boards=True,
                                )
                        await asyncio.to_thread(_mark_task, task["id"], "completed", "")
                    except Exception as exc:
                        await asyncio.to_thread(_mark_task, task["id"], "failed", str(exc))
                    processed += 1
                    continue
                await asyncio.to_thread(_mark_task, task["id"], "completed", "")
                processed += 1
        finally:
            if close_session and not session.closed:
                await session.close()
        return processed

    async def _worker_loop(self) -> None:
        """Main background scheduling loop with tuned bounded TCP connection pool and adaptive burst cadence."""
        logger.info("[scheduler]Discovery background scheduler worker started (Tier S/A Fast Pool).")
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=6, ttl_dns_cache=300)
        async with aiohttp.ClientSession(connector=connector) as session:
            while self._running:
                synced_count = 0
                if not self._paused:
                    try:
                        cycle_res = await self.run_sync_cycle(session, batch_limit=12)
                        synced_count = len(cycle_res)
                        await self.process_crawl_queue(session, limit=5)
                        now_ts = datetime.now().timestamp()
                        if now_ts - self._last_fast_feeds_ts >= 900.0:
                            self._last_fast_feeds_ts = now_ts
                            try:
                                from src.discovery.orchestrator import DiscoveryOrchestrator
                                from src.discovery.sources.fast_feeds import FastFeedsConnector
                                from src.discovery.sources.national_feeds import JobTechSwedenConnector

                                ff_res, jt_res = await asyncio.gather(
                                    asyncio.wait_for(FastFeedsConnector().discover(session=session), timeout=35.0),
                                    asyncio.wait_for(JobTechSwedenConnector().discover(session=session), timeout=25.0),
                                    return_exceptions=True,
                                )
                                async with self._persist_lock:
                                    for c_res in (ff_res, jt_res):
                                        if not isinstance(c_res, Exception) and (c_res.jobs or c_res.boards):
                                            await DiscoveryOrchestrator(self.db_path).ingest_connector_result(
                                                c_res,
                                                live_verify_forms=False,
                                                register_active_boards=True,
                                            )
                                            if c_res.boards:
                                                await asyncio.to_thread(
                                                    self.registry.promote_boards_to_tier_s,
                                                    [(b.provider, b.tenant_key) for b in c_res.boards if b.provider and b.tenant_key],
                                                    600,
                                                )
                            except Exception as ff_exc:
                                logger.debug(f"[scheduler]Fast/national periodic poll note: {ff_exc}")
                        self._cycles_completed += 1
                        self._last_cycle_at = datetime.now().isoformat()
                    except asyncio.CancelledError:
                        break
                    except Exception as e:
                        logger.error(f"[scheduler]Unexpected error in scheduler loop: {e}")

                # Yield 1.0s during active bursts so the web server remains responsive alongside background scraping
                sleep_sec = 1.0 if synced_count >= 8 else self.poll_interval_sec
                ticks = max(1, int(round(sleep_sec * 4))) if sleep_sec < 1.0 else max(1, int(sleep_sec * 2))
                tick_delay = sleep_sec / ticks
                for _ in range(ticks):
                    if not self._running:
                        break
                    try:
                        await asyncio.sleep(tick_delay)
                    except asyncio.CancelledError:
                        self._running = False
                        break

        logger.info("[scheduler]Discovery background scheduler worker stopped.")

    def start(self) -> None:
        """Start background worker task after recovering any stale interrupted tasks."""
        if not self._running:
            try:
                recovered = self.recover_stale_tasks()
                if recovered:
                    logger.info(f"[scheduler]Recovered {recovered} stale crawl task(s) on startup.")
            except Exception as exc:
                logger.warning(f"[scheduler]Stale task recovery note: {exc}")
            self._running = True
            self._task = asyncio.create_task(self._worker_loop())
            logger.info("[scheduler]Scheduler service started.")

    async def stop(self) -> None:
        """Stop background worker task gracefully."""
        if self._running:
            self._running = False
            if self._task and not self._task.done():
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            logger.info("[scheduler]Scheduler service stopped gracefully.")
