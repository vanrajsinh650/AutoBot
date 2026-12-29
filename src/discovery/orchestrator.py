"""
Central Universal Discovery Orchestrator.
Routes EVERY discovery connector result through:
  1. Company & ATS Board identity resolution
  2. 5-level canonical deduplication (preventing duplicate vacancies across sources)
  3. Direct application-form resolution & strict validation
  4. Bidirectional sync with legacy `jobs` table so matching & packs work seamlessly
  5. Persistent crawl queue & source manifest usage tracking
"""

from datetime import datetime
import json
import sqlite3
from typing import Any, Dict, List, Optional

from src.discovery.applications.form_resolver import ApplicationFormResolver, ResolvedApplication
from src.discovery.applications.form_validator import PUBLISHABLE_STRICT_STATES, SEPARATE_AUTH_STATES
from src.discovery.crawlers.career_crawler import PersistentCrawlQueue
from src.discovery.identity.board_resolver import BoardResolver, detect_board_from_url
from src.discovery.identity.company_resolver import CompanyResolver
from src.discovery.identity.deduplicator import CanonicalDeduplicator
from src.discovery.identity.job_identity import normalized_text_hash
from src.discovery.sources.base import BoardCandidate, ConnectorResult, DiscoveryCandidate
from src.discovery.sources.manifest import sync_manifest_to_db
from src.storage.db import get_db_connection, get_db_path, init_db


class DiscoveryOrchestrator:
    """Coordinates universal discovery ingestion, identity dedup, and form verification."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_db_path()
        init_db(self.db_path)
        self.deduplicator = CanonicalDeduplicator()
        self.company_resolver = CompanyResolver()
        self.board_resolver = BoardResolver()
        self.form_resolver = ApplicationFormResolver()
        self.crawl_queue = PersistentCrawlQueue()

    def sync_manifest(self) -> int:
        with get_db_connection(self.db_path) as conn:
            return sync_manifest_to_db(conn)

    async def ingest_connector_result(
        self,
        result: ConnectorResult,
        *,
        live_verify_forms: bool = False,
        register_active_boards: bool = False,
    ) -> Dict[str, Any]:
        """
        Transactionally ingest boards and job candidates from any connector.
        General hiring announcements without concrete job URLs are queued for
        board/career discovery rather than published as verified vacancies.
        """
        now = datetime.now().isoformat()
        boards_added = 0
        jobs_created = 0
        jobs_deduped = 0
        forms_verified = 0

        with get_db_connection(self.db_path) as conn:
            conn.execute(
                "UPDATE source_registry SET last_run_at = ?, last_status = ?, updated_at = ? WHERE source_id = ?",
                (now, result.status, now, result.source_id),
            )

            for bc in result.boards:
                boards_added += self._ingest_board_candidate(
                    conn, bc, register_active_boards=register_active_boards
                )

            for cand in result.jobs:
                res = await self._ingest_job_candidate(conn, cand, live_verify_forms=live_verify_forms)
                if res["created"]:
                    jobs_created += 1
                elif not res.get("queued_only"):
                    jobs_deduped += 1
                if res.get("verification_status") in PUBLISHABLE_STRICT_STATES:
                    forms_verified += 1

        return {
            "source_id": result.source_id,
            "status": result.status,
            "boards_processed": len(result.boards),
            "boards_created": boards_added,
            "jobs_created": jobs_created,
            "jobs_deduplicated": jobs_deduped,
            "forms_verified": forms_verified,
        }

    def _ingest_board_candidate(
        self,
        conn: sqlite3.Connection,
        bc: BoardCandidate,
        *,
        register_active_boards: bool = False,
    ) -> int:
        det = detect_board_from_url(bc.board_url or bc.api_url)
        provider = (bc.provider or det.provider).lower()
        tenant = (bc.tenant_key or det.tenant_key).lower()
        existed = conn.execute(
            "SELECT id FROM ats_boards WHERE provider = ? AND tenant_key = ? AND career_site_key = ?",
            (provider, tenant, det.career_site_key),
        ).fetchone()
        cid = self.company_resolver.resolve_or_create(
            conn,
            company_name=bc.company_name or tenant,
            domain_or_url=bc.company_domain or bc.board_url,
        )
        self.board_resolver.resolve_or_create(
            conn,
            company_id=cid,
            provider=provider,
            tenant_key=tenant,
            career_site_key=det.career_site_key,
            board_url=bc.board_url or det.board_url,
            api_url=bc.api_url or det.api_url,
        )
        if register_active_boards and tenant:
            conn.execute(
                """
                INSERT OR IGNORE INTO job_sources
                    (name, source_type, board_token_or_slug, base_url, is_active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (
                    bc.company_name or tenant,
                    provider,
                    tenant,
                    bc.api_url or bc.board_url or det.api_url,
                    datetime.now().isoformat(),
                ),
            )
        if not existed:
            self.crawl_queue.enqueue_task(
                conn,
                task_type="board_sync",
                target_key=f"{provider}:{tenant}:{det.career_site_key}",
                target_url=bc.api_url or bc.board_url or det.api_url,
            )
            return 1
        return 0

    async def _ingest_job_candidate(
        self,
        conn: sqlite3.Connection,
        cand: DiscoveryCandidate,
        *,
        live_verify_forms: bool = False,
    ) -> Dict[str, Any]:
        now = datetime.now().isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO discovery_candidates (
                source_id, source_record_id, company_name, company_domain, title,
                raw_url, apply_url_hint, ats_provider_hint, ats_job_id_hint,
                requisition_id_hint, signal_kind, status, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                cand.source_id,
                cand.source_record_id,
                cand.company_name,
                cand.company_domain,
                cand.title,
                cand.raw_url,
                cand.apply_url_hint,
                cand.ats_provider_hint,
                cand.ats_job_id_hint,
                cand.requisition_id_hint,
                cand.signal_kind,
                json.dumps(cand.metadata or {}),
                now,
            ),
        )

        if cand.signal_kind == "hiring_announcement" and not cand.apply_url_hint and not cand.ats_job_id_hint:
            self.crawl_queue.enqueue_task(
                conn,
                task_type="discover_announcement",
                target_key=f"{cand.source_id}:{cand.source_record_id}",
                target_url=cand.raw_url,
            )
            return {"created": False, "queued_only": True, "verification_status": "UNVERIFIED"}

        resolved = await self.form_resolver.resolve(
            job_url=cand.raw_url,
            apply_url_hint=cand.apply_url_hint,
            provider_hint=cand.ats_provider_hint,
            expected_company_name=cand.company_name,
            expected_company_domain=cand.company_domain,
            expected_job_id=cand.ats_job_id_hint,
            raw_data=cand.metadata,
            live_fetch=live_verify_forms,
        )

        posted_at_hint = ""
        expires_at_hint = ""
        if cand.metadata:
            posted_at_hint = str(
                cand.metadata.get("posted_at")
                or cand.metadata.get("publication_date")
                or cand.metadata.get("published_at")
                or cand.metadata.get("publishedAt")
                or cand.metadata.get("openingDate")
                or ""
            )
            expires_at_hint = str(cand.metadata.get("expires_at") or cand.metadata.get("validThrough") or "")

        upsert_res = self.deduplicator.upsert_canonical_job(
            conn,
            source_id=cand.source_id,
            source_record_id=cand.source_record_id,
            company_name=cand.company_name,
            title=cand.title,
            job_url=cand.raw_url,
            apply_url=resolved.form_url,
            ats_provider=cand.ats_provider_hint or resolved.provider,
            ats_tenant=cand.ats_tenant_hint,
            ats_job_id=cand.ats_job_id_hint,
            requisition_id=cand.requisition_id_hint,
            company_domain=cand.company_domain,
            location=cand.location,
            country=cand.country,
            workplace_type=cand.workplace_type,
            employment_type=cand.employment_type,
            description=cand.description,
            application_status=resolved.verification_status,
            posted_at=posted_at_hint,
            expires_at=expires_at_hint,
            metadata=cand.metadata,
        )
        self.form_resolver.record_resolution(conn, upsert_res["job_id"], resolved)

        # Sync verified canonical jobs into legacy `jobs` table for matching & application packs
        if resolved.verification_status in PUBLISHABLE_STRICT_STATES:
            self._sync_canonical_to_legacy_jobs(
                conn,
                canonical_job_id=upsert_res["job_id"],
                company_name=cand.company_name,
                title=cand.title,
                description=cand.description or cand.title,
                location=cand.location,
                country=cand.country,
                workplace_type=cand.workplace_type,
                employment_type=cand.employment_type,
                apply_url=resolved.form_url,
                provider=resolved.provider,
                ats_tenant=cand.ats_tenant_hint,
                ats_job_id=cand.ats_job_id_hint,
            )

        conn.execute(
            "UPDATE discovery_candidates SET status = 'processed', canonical_job_id = ? WHERE source_id = ? AND source_record_id = ?",
            (upsert_res["job_id"], cand.source_id, cand.source_record_id),
        )
        upsert_res["verification_status"] = resolved.verification_status
        return upsert_res

    def _sync_canonical_to_legacy_jobs(
        self,
        conn: sqlite3.Connection,
        *,
        canonical_job_id: str,
        company_name: str,
        title: str,
        description: str,
        location: str,
        country: str,
        workplace_type: str,
        employment_type: str,
        apply_url: str,
        provider: str,
        ats_tenant: str,
        ats_job_id: str,
    ) -> None:
        now = datetime.now().isoformat()
        stable_id = f"{provider}:{ats_tenant or 'board'}:{ats_job_id or canonical_job_id}"
        existing = conn.execute(
            "SELECT id FROM jobs WHERE stable_id = ? LIMIT 1",
            (stable_id,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE canonical_jobs SET legacy_job_id = ? WHERE job_id = ? AND legacy_job_id IS NULL",
                (existing[0], canonical_job_id),
            )
            return

        fp = normalized_text_hash(company_name, title, location, description)
        fp_row = conn.execute("SELECT id FROM jobs WHERE fingerprint = ? LIMIT 1", (fp,)).fetchone()
        if fp_row:
            conn.execute(
                "UPDATE canonical_jobs SET legacy_job_id = ? WHERE job_id = ? AND legacy_job_id IS NULL",
                (fp_row[0], canonical_job_id),
            )
            return

        cur = conn.execute(
            """
            INSERT INTO jobs (
                stable_id, source_name, title, company, description,
                employment_type, location, country, is_remote, workplace_type,
                status, discovered_at, last_verified_at, application_url,
                fingerprint, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
            """,
            (
                stable_id,
                provider,
                title,
                company_name,
                description,
                employment_type,
                location,
                country,
                1 if workplace_type == "remote" else 0,
                workplace_type,
                now,
                now,
                apply_url,
                fp,
                now,
            ),
        )
        conn.execute(
            "UPDATE canonical_jobs SET legacy_job_id = ? WHERE job_id = ?",
            (cur.lastrowid, canonical_job_id),
        )

    def record_board_sync_into_canonical(
        self,
        conn: sqlite3.Connection,
        *,
        provider: str,
        board_slug: str,
        company_name: str,
        title: str,
        job_url: str,
        apply_url: str,
        ats_job_id: str,
        requisition_id: str = "",
        location: str = "",
        country: str = "",
        workplace_type: str = "on-site",
        employment_type: str = "full-time",
        description: str = "",
        posted_at: str = "",
        expires_at: str = "",
        raw_data: Optional[Dict[str, Any]] = None,
        legacy_job_id: Optional[int] = None,
    ) -> str:
        """Route a live ATS board sync job into canonical_jobs & application_forms synchronously."""
        from src.discovery.applications.provider_handlers import resolve_provider_apply_hint
        from src.discovery.applications.form_validator import validate_resolved_form
        from src.discovery.identity.url_normalizer import normalize_job_url

        hint = resolve_provider_apply_hint(
            provider,
            job_url=job_url or apply_url,
            apply_url_hint=apply_url,
            raw_data=raw_data,
        )
        cand_url = hint.form_url or apply_url or job_url
        final_status, emp_ok, jid_ok, reason = validate_resolved_form(
            form_url=cand_url,
            proposed_status=hint.default_status,
            expected_company_name=company_name,
            expected_job_id=ats_job_id,
        )
        up = self.deduplicator.upsert_canonical_job(
            conn,
            source_id=f"ats_adapter:{provider}",
            source_record_id=f"{provider}:{board_slug}:{ats_job_id}",
            company_name=company_name,
            title=title,
            job_url=job_url or cand_url,
            apply_url=cand_url,
            ats_provider=provider,
            ats_tenant=board_slug,
            ats_job_id=ats_job_id,
            requisition_id=requisition_id,
            location=location,
            country=country,
            workplace_type=workplace_type,
            employment_type=employment_type,
            description=description,
            application_status=final_status,
            posted_at=posted_at,
            expires_at=expires_at,
            metadata=raw_data,
        )
        job_id = up["job_id"]
        if legacy_job_id is not None:
            conn.execute("UPDATE canonical_jobs SET legacy_job_id = ? WHERE job_id = ?", (legacy_job_id, job_id))

        self.form_resolver.record_resolution(
            conn,
            job_id,
            ResolvedApplication(
                form_url=cand_url,
                normalized_form_url=normalize_job_url(cand_url).canonical_url or cand_url,
                provider=provider,
                form_kind=hint.form_kind,
                verification_status=final_status,
                employer_verified=emp_ok,
                job_id_verified=jid_ok,
                reason=reason,
            ),
        )
        return job_id

    def query_canonical_jobs(
        self,
        *,
        strict_ats_only: bool = True,
        include_auth_required: bool = False,
        freshness_mode: str = "",
        freshness_hours: Optional[int] = 168,
        include_older_than_30d: bool = False,
        country: str = "",
        ats_provider: str = "",
        workplace_type: str = "",
        visa_sponsorship: str = "",
        relocation_assistance: str = "",
        international_eligible: str = "",
        search: str = "",
        providers: Optional[List[str]] = None,
        match_user: Optional[int] = None,
        minimum_score: float = 0.0,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Fast DB-backed paginated query for canonical jobs with Phase 10 strict freshness & international filters.
        Default freshness window: confirmed posted within last 7 days (168h).
        Never conflates first_seen_at with posted_at; unknown dates remain isolated under freshness_mode='unknown'.
        """
        from datetime import timedelta, timezone

        allowed = set(PUBLISHABLE_STRICT_STATES)
        if include_auth_required:
            allowed |= set(SEPARATE_AUTH_STATES)

        where_clauses = ["cj.job_status = 'OPEN'"]
        params: list[Any] = []

        match_join = ""
        match_column = ""
        if match_user is not None:
            match_join = """JOIN job_matches m ON m.job_key='c:'||cj.job_id AND m.revision=cj.updated_at
                            JOIN search_runs r ON r.user_id=m.user_id AND r.generation=m.generation"""
            match_column = ", m.score / 100.0"
            where_clauses.append("m.user_id=? AND m.score>=? AND m.eligibility!='ineligible'")
            params.extend([match_user, round(minimum_score*100,6)])
        if providers:
            names = sorted({name.strip().lower() for name in providers if name.strip()})
            where_clauses.append("cj.ats_provider IN (" + ",".join("?" for _ in names) + ")")
            params.extend(names)
        if strict_ats_only:
            placeholders = ",".join("?" for _ in allowed)
            where_clauses.append(f"cj.application_status IN ({placeholders})")
            params.extend(sorted(allowed))

        now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
        now_utc_iso = now_dt.isoformat(timespec="seconds")
        mode = (freshness_mode or "").strip().lower()
        where_clauses.append("(cj.posted_at = '' OR cj.posted_at <= ?)")
        params.append(now_utc_iso)
        if mode == "unknown":
            where_clauses.append("(cj.posted_at = '' OR coalesce(cj.publication_precision,'') NOT IN ('instant','date'))")
        elif mode == "date_only":
            where_clauses.append("cj.publication_precision='date'")
        elif mode == "older":
            cutoff_30d = (now_dt - timedelta(days=30)).isoformat(timespec="seconds")
            where_clauses.append("cj.posted_at != '' AND cj.posted_at < ?")
            params.append(cutoff_30d)
        elif mode.startswith("appeared"):
            app_hours = {
                "appeared_1h": 1,
                "appeared_6h": 6,
                "appeared_24h": 24,
                "appeared_7d": 168,
            }.get(mode, freshness_hours or 24)
            cutoff_iso = (now_dt - timedelta(hours=app_hours)).isoformat(timespec="seconds")
            where_clauses.append("cj.first_seen_at != '' AND cj.first_seen_at >= ? AND cj.first_seen_at <= ?")
            params.extend([cutoff_iso, now_utc_iso])
        elif freshness_hours and freshness_hours > 0:
            cutoff_iso = (now_dt - timedelta(hours=freshness_hours)).isoformat(timespec="seconds")
            where_clauses.append("cj.posted_at != '' AND cj.posted_at >= ?")
            params.append(cutoff_iso)
            if freshness_hours <= 1:
                where_clauses.append("cj.publication_precision='instant'")

        if not include_older_than_30d and mode not in ("older", "all", "unknown") and not mode.startswith("appeared"):
            cutoff_30d = (now_dt - timedelta(days=30)).isoformat(timespec="seconds")
            where_clauses.append("(cj.posted_at = '' OR cj.posted_at >= ?)")
            params.append(cutoff_30d)

        if country:
            c_val = country.strip()
            if c_val.lower() in ("worldwide", "global"):
                where_clauses.append("(cj.international_eligible = 'yes' OR LOWER(cj.country) LIKE '%worldwide%' OR LOWER(cj.remote_geo_restrictions) LIKE '%worldwide%')")
            else:
                where_clauses.append("LOWER(cj.country) LIKE ?")
                params.append(f"%{c_val.lower()}%")

        if ats_provider:
            where_clauses.append("LOWER(cj.ats_provider) = ?")
            params.append(ats_provider.strip().lower())

        if workplace_type:
            where_clauses.append("LOWER(cj.workplace_type) = ?")
            params.append(workplace_type.strip().lower())

        if visa_sponsorship:
            where_clauses.append("LOWER(cj.visa_sponsorship) = ?")
            params.append(visa_sponsorship.strip().lower())

        if relocation_assistance:
            where_clauses.append("LOWER(cj.relocation_assistance) = ?")
            params.append(relocation_assistance.strip().lower())

        if international_eligible:
            where_clauses.append("LOWER(cj.international_eligible) = ?")
            params.append(international_eligible.strip().lower())

        if search:
            q = f"%{search.strip().lower()}%"
            where_clauses.append("(LOWER(cj.title) LIKE ? OR LOWER(c.canonical_name) LIKE ? OR LOWER(cj.location) LIKE ?)")
            params.extend([q, q, q])

        where_sql = " AND ".join(where_clauses)
        safe_limit = max(1, min(500, int(limit or 50)))
        safe_offset = max(0, int(offset or 0))

        order_sql = (
            "cj.first_seen_at DESC, cj.posted_at DESC, cj.source_count DESC"
            if mode.startswith("appeared")
            else "CASE WHEN cj.posted_at != '' THEN 0 ELSE 1 END, cj.posted_at DESC, cj.first_seen_at DESC, cj.source_count DESC"
        )

        with get_db_connection(self.db_path) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM canonical_jobs cj LEFT JOIN companies c ON c.id = cj.company_id {match_join} WHERE {where_sql}",
                tuple(params),
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT cj.job_id, c.canonical_name, cj.title, cj.ats_provider, cj.ats_tenant,
                       cj.ats_job_id, cj.requisition_id, cj.location, cj.country, cj.workplace_type,
                       cj.employment_type, cj.job_url, cj.apply_url, cj.application_status, cj.job_status,
                       cj.source_count, cj.verified_at, c.website_url,
                       cj.posted_at, cj.first_seen_at, cj.last_seen_at, cj.last_verified_at,
                       cj.expires_at, cj.visa_sponsorship, cj.relocation_assistance,
                       cj.work_authorization, cj.remote_geo_restrictions, cj.international_eligible,
                       cj.eligibility_evidence, cj.salary_text, cj.salary_currency, cj.language_code, cj.publication_precision, cj.publication_source {match_column}
                FROM canonical_jobs cj
                LEFT JOIN companies c ON c.id = cj.company_id
                {match_join}
                WHERE {where_sql}
                ORDER BY {order_sql}, cj.job_id
                LIMIT ? OFFSET ?
                """,
                (*params, safe_limit, safe_offset),
            ).fetchall()

        keys = [
            "job_id", "company", "title", "ats_provider", "ats_tenant", "ats_job_id",
            "requisition_id", "location", "country", "workplace_type", "employment_type",
            "job_url", "apply_url", "application_status", "job_status",
            "source_count", "verified_at", "company_website",
            "posted_at", "first_seen_at", "last_seen_at", "last_verified_at",
            "expires_at", "visa_sponsorship", "relocation_assistance",
            "work_authorization", "remote_geo_restrictions", "international_eligible",
            "eligibility_evidence", "salary_text", "salary_currency", "language_code", "publication_precision", "publication_source",
        ]
        if match_user is not None:
            keys.append("match_score")
        items = [dict(zip(keys, r)) for r in rows]
        return {"jobs": items, "total": total, "limit": safe_limit, "offset": safe_offset}

    def get_canonical_jobs(
        self,
        *,
        strict_ats_only: bool = True,
        include_auth_required: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Query canonical jobs respecting strict ATS-form publication rules (backward-compatible)."""
        return self.query_canonical_jobs(
            strict_ats_only=strict_ats_only,
            include_auth_required=include_auth_required,
            freshness_hours=None,
            include_older_than_30d=True,
            limit=limit,
            offset=0,
        )["jobs"]

    def get_extended_stats(self) -> Dict[str, Any]:
        """Return real database counts across canonical jobs, boards, forms, merges, and sources."""
        with get_db_connection(self.db_path) as conn:
            verified_jobs = conn.execute(
                "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')"
            ).fetchone()[0]
            embedded_forms = conn.execute(
                "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status = 'FORM_EMBEDDED'"
            ).fetchone()[0]
            auth_required = conn.execute(
                "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('AUTH_REQUIRED', 'SESSION_REQUIRED')"
            ).fetchone()[0]
            unresolved = conn.execute(
                "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('JOB_PAGE_ONLY', 'BOARD_ONLY', 'UNVERIFIED', 'BLOCKED', 'EMAIL_ONLY')"
            ).fetchone()[0]
            closed_expired = conn.execute(
                "SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'CLOSED' OR application_status = 'EXPIRED'"
            ).fetchone()[0]
            unique_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
            unique_boards = conn.execute("SELECT COUNT(*) FROM ats_boards").fetchone()[0]
            verified_forms = conn.execute(
                "SELECT COUNT(*) FROM application_forms WHERE verification_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')"
            ).fetchone()[0]
            total_observations = conn.execute("SELECT COUNT(*) FROM canonical_job_sources").fetchone()[0]
            total_open = conn.execute("SELECT COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN'").fetchone()[0]
            source_contrib = [
                {"source_id": r[0], "observations": r[1]}
                for r in conn.execute(
                    "SELECT source_id, COUNT(*) FROM canonical_job_sources GROUP BY source_id ORDER BY COUNT(*) DESC"
                ).fetchall()
            ]
            # Phase 10 strict 9-bucket freshness & international metrics (zero fake dates)
            from datetime import timedelta, timezone
            now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
            cut_1h = (now_dt - timedelta(hours=1)).isoformat(timespec="seconds")
            cut_6h = (now_dt - timedelta(hours=6)).isoformat(timespec="seconds")
            cut_24h = (now_dt - timedelta(hours=24)).isoformat(timespec="seconds")
            cut_3d = (now_dt - timedelta(days=3)).isoformat(timespec="seconds")
            cut_7d = (now_dt - timedelta(days=7)).isoformat(timespec="seconds")
            cut_14d = (now_dt - timedelta(days=14)).isoformat(timespec="seconds")
            cut_30d = (now_dt - timedelta(days=30)).isoformat(timespec="seconds")
            fresh_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN publication_precision='instant' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at >= ? AND julianday(posted_at)<=julianday('now') THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at != '' AND posted_at < ? THEN 1 ELSE 0 END),
                    SUM(CASE WHEN posted_at = '' THEN 1 ELSE 0 END)
                FROM canonical_jobs
                WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                """,
                (cut_1h, cut_6h, cut_24h, cut_3d, cut_7d, cut_14d, cut_30d, cut_30d),
            ).fetchone()
            posted_1h, posted_6h, posted_24h, posted_3d, posted_7d, posted_14d, posted_30d, older_than_30d, unknown_date = [
                int(x or 0) for x in fresh_row
            ]
            now_utc_iso = now_dt.isoformat(timespec="seconds")
            appeared_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN first_seen_at != '' AND first_seen_at >= ? AND first_seen_at <= ? THEN 1 ELSE 0 END),
                    SUM(CASE WHEN first_seen_at != '' AND first_seen_at >= ? AND first_seen_at <= ? THEN 1 ELSE 0 END),
                    SUM(CASE WHEN first_seen_at != '' AND first_seen_at >= ? AND first_seen_at <= ? THEN 1 ELSE 0 END)
                FROM canonical_jobs
                WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                """,
                (cut_1h, now_utc_iso, cut_6h, now_utc_iso, cut_24h, now_utc_iso),
            ).fetchone()
            appeared_1h, appeared_6h, appeared_24h = [int(x or 0) for x in appeared_row]
            intl_row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN visa_sponsorship = 'available' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN visa_sponsorship = 'unavailable' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN visa_sponsorship = 'unknown' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN relocation_assistance = 'available' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN international_eligible = 'yes' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN international_eligible = 'no' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN international_eligible = 'unknown' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN remote_geo_restrictions != '' AND LOWER(remote_geo_restrictions) NOT LIKE '%worldwide%' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN work_authorization != '' THEN 1 ELSE 0 END)
                FROM canonical_jobs
                WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED')
                """
            ).fetchone()
            visa_available, visa_unavailable, visa_unknown, reloc_available, intl_yes, intl_no, intl_unknown, restricted_remote, work_auth_count = [
                int(x or 0) for x in intl_row
            ]
            countries_top = [
                {"country": r[0] or "Unspecified", "count": r[1]}
                for r in conn.execute(
                    "SELECT country, COUNT(*) FROM canonical_jobs WHERE job_status = 'OPEN' AND application_status IN ('FORM_VERIFIED', 'FORM_EMBEDDED') GROUP BY country ORDER BY COUNT(*) DESC LIMIT 20"
                ).fetchall()
            ]
            pending_crawl = conn.execute("SELECT COUNT(*) FROM crawl_tasks WHERE status = 'pending'").fetchone()[0]
        return {
            "verified_jobs": verified_jobs,
            "embedded_forms": embedded_forms,
            "auth_required_jobs": auth_required,
            "unresolved_destinations": unresolved,
            "closed_expired_jobs": closed_expired,
            "unique_companies": unique_companies,
            "unique_boards": unique_boards,
            "verified_forms": verified_forms,
            "total_observations": total_observations,
            "duplicates_prevented": max(0, total_observations - total_open),
            "source_contributions": source_contrib,
            "posted_1h": posted_1h,
            "posted_6h": posted_6h,
            "posted_24h": posted_24h,
            "appeared_1h": appeared_1h,
            "appeared_6h": appeared_6h,
            "appeared_24h": appeared_24h,
            "posted_3d": posted_3d,
            "posted_7d": posted_7d,
            "posted_14d": posted_14d,
            "posted_30d": posted_30d,
            "older_than_30d": older_than_30d,
            "unknown_date": unknown_date,
            "visa_available": visa_available,
            "visa_unavailable": visa_unavailable,
            "visa_unknown": visa_unknown,
            "relocation_available": reloc_available,
            "international_eligible_yes": intl_yes,
            "international_eligible_no": intl_no,
            "international_eligible_unknown": intl_unknown,
            "country_restricted_remote": restricted_remote,
            "work_auth_specified": work_auth_count,
            "countries_breakdown": countries_top,
            "pending_crawl_tasks": pending_crawl,
        }
