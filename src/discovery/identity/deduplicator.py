"""
5-Level Canonical Deduplication Engine with Transactional Upserts and Reversible Merge History.
"""

from datetime import datetime
import json
import sqlite3
from typing import Any
import uuid

from src.discovery.identity.board_resolver import BoardResolver, detect_board_from_url
from src.discovery.identity.company_resolver import CompanyResolver
from src.discovery.identity.job_identity import build_job_identities, text_shingle_similarity
from src.discovery.identity.url_normalizer import normalize_job_url


class CanonicalDeduplicator:
    """
    Routes every discovered job candidate through 5 levels of identity resolution:
      1. Verified company identity
      2. ATS provider + tenant + career site
      3. ATS namespace + native posting ID
      4. Verified employer + requisition ID
      5. Canonical application destination + job-specific URL identity

    Never auto-merges two postings with identical titles when their requisition IDs
    or native ATS IDs explicitly differ.
    """

    def __init__(self) -> None:
        self.company_resolver = CompanyResolver()
        self.board_resolver = BoardResolver()

    def upsert_canonical_job(
        self,
        conn: sqlite3.Connection,
        *,
        source_id: str,
        source_record_id: str,
        company_name: str,
        title: str,
        job_url: str,
        apply_url: str = "",
        ats_provider: str = "",
        ats_tenant: str = "",
        ats_job_id: str = "",
        requisition_id: str = "",
        career_site_key: str = "default",
        company_domain: str = "",
        location: str = "",
        country: str = "",
        workplace_type: str = "on-site",
        employment_type: str = "full-time",
        description: str = "",
        application_status: str = "UNVERIFIED",
        job_status: str = "OPEN",
        posted_at: str = "",
        expires_at: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Transactionally resolve or insert a canonical job and record its source observation.
        Returns dict with `job_id`, `created` (bool), `company_id`, `board_id`, `quarantined_matches`.
        Never invents `posted_at` and never resets `posted_at` or `first_seen_at` on re-sync.
        """
        from src.discovery.verification.freshness_intl import (
            extract_international_eligibility,
            parse_iso_timestamp,
            utc_now_iso,
        )

        now = utc_now_iso()
        meta = metadata or {}
        raw_posted = (
            posted_at
            or meta.get("first_published")
            or meta.get("posted_at")
            or meta.get("publication_date")
            or meta.get("published_at")
            or meta.get("publishedAt")
            or meta.get("published_date")
            or meta.get("published")
            or meta.get("published_on")
            or meta.get("releasedDate")
            or meta.get("datePosted")
            or meta.get("openingDate")
            or meta.get("postingDate")
            or meta.get("PostedDate")
            or meta.get("postDate")
            or meta.get("pubDate")
            or ""
        )
        # Lever exposes creation time in the legacy DTO. Keep it out of publication buckets.
        if ats_provider=="lever" and meta.get("createdAt") and parse_iso_timestamp(meta["createdAt"])==parse_iso_timestamp(raw_posted):
            raw_posted=meta.get("publishedAt","")
        clean_posted_at = parse_iso_timestamp(raw_posted)
        clean_expires_at = parse_iso_timestamp(expires_at or meta.get("expires_at") or meta.get("validThrough") or "")
        intl = extract_international_eligibility(
            title=title,
            description=description,
            location=location,
            workplace_type=workplace_type,
            explicit_country=country,
            raw_meta=meta,
        )
        final_country = intl["country"] or country
        board_hint = detect_board_from_url(apply_url or job_url)
        provider = (ats_provider or board_hint.provider).strip().lower()
        tenant = (ats_tenant or board_hint.tenant_key).strip().lower()
        site_key = (career_site_key or board_hint.career_site_key).strip() or "default"

        company_id = self.company_resolver.resolve_or_create(
            conn,
            company_name=company_name,
            domain_or_url=company_domain or job_url,
        )
        board_id = self.board_resolver.resolve_or_create(
            conn,
            company_id=company_id,
            provider=provider,
            tenant_key=tenant,
            career_site_key=site_key,
            board_url=board_hint.board_url,
            api_url=board_hint.api_url,
        )

        norm_job = normalize_job_url(job_url)
        norm_apply = normalize_job_url(apply_url)

        identities = build_job_identities(
            company_id=company_id,
            ats_provider=provider,
            ats_tenant=tenant,
            ats_job_id=ats_job_id,
            requisition_id=requisition_id,
            job_url=norm_job.canonical_url,
            apply_url=norm_apply.canonical_url,
        )

        # Look up existing canonical job by exact identity match (Levels 3-5)
        matched_job_id: str | None = None
        for ns, val in identities:
            row = conn.execute(
                "SELECT job_id FROM job_identities WHERE identity_namespace = ? AND identity_value = ? LIMIT 1",
                (ns, val),
            ).fetchone()
            if row:
                candidate_jid = row[0]
                # Guard: never merge if both have explicit, different requisition IDs or native ATS IDs
                existing = conn.execute(
                    "SELECT ats_job_id, requisition_id, ats_provider, company_id FROM canonical_jobs WHERE job_id = ?",
                    (candidate_jid,),
                ).fetchone()
                if existing:
                    ex_ats_id, ex_req_id = existing[0] or "", existing[1] or ""
                    if existing[2] != provider and existing[2] and provider and ns.startswith("req:"):
                        # A shared company name alone cannot authorize a cross-board merge.
                        if not (company_domain and existing[3] == company_id and requisition_id == ex_req_id
                                and conn.execute("""select 1 from companies where id=? and primary_domain!=''
                                    and lower(primary_domain)=lower(?)""",(company_id,company_domain)).fetchone()
                                and conn.execute("""select 1 from application_forms where job_id=?
                                    and employer_verified=1 and job_id_verified=1""",(candidate_jid,)).fetchone()
                                and application_status=="FORM_VERIFIED"):
                            continue
                    elif ats_job_id and ex_ats_id and ex_ats_id != ats_job_id:
                        continue
                    if requisition_id and ex_req_id and ex_req_id != requisition_id:
                        continue
                matched_job_id = candidate_jid
                break

        # Also check canonical URL alias table if still unmatched
        if not matched_job_id:
            for norm_u in (norm_apply.canonical_url, norm_job.canonical_url):
                if not norm_u:
                    continue
                row = conn.execute(
                    "SELECT job_id FROM job_aliases WHERE normalized_url = ? LIMIT 1",
                    (norm_u,),
                ).fetchone()
                if row:
                    existing = conn.execute(
                        "SELECT ats_job_id, requisition_id FROM canonical_jobs WHERE job_id = ?",
                        (row[0],),
                    ).fetchone()
                    if existing:
                        ex_ats_id, ex_req_id = existing[0] or "", existing[1] or ""
                        if ats_job_id and ex_ats_id and ex_ats_id != ats_job_id:
                            continue
                        if requisition_id and ex_req_id and ex_req_id != requisition_id:
                            continue
                    matched_job_id = row[0]
                    break

        created = False
        if matched_job_id:
            job_id = matched_job_id
            # Record source observation idempotently
            obs_cur = conn.execute(
                """
                INSERT OR IGNORE INTO canonical_job_sources
                    (job_id, source_id, source_record_id, raw_url, observed_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (job_id, source_id, source_record_id, apply_url or job_url, now, json.dumps(metadata or {})),
            )
            src_count = conn.execute(
                "SELECT COUNT(*) FROM canonical_job_sources WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0]

            desc_status = "READY" if description else "PENDING"
            conn.execute(
                """
                UPDATE canonical_jobs
                SET source_count = ?,
                    ats_job_id = CASE WHEN ats_job_id = '' THEN ? ELSE ats_job_id END,
                    requisition_id = CASE WHEN requisition_id = '' THEN ? ELSE requisition_id END,
                    apply_url = CASE WHEN ? != '' AND apply_url = '' THEN ? ELSE apply_url END,
                    description = CASE WHEN description = '' AND ? != '' THEN ? ELSE description END,
                    description_status = CASE WHEN description = '' AND ? = '' THEN description_status ELSE ? END,
                    posted_at = CASE WHEN posted_at = '' AND ? != '' THEN ? ELSE posted_at END,
                    first_seen_at = CASE WHEN first_seen_at = '' THEN COALESCE(NULLIF(discovered_at, ''), ?) ELSE first_seen_at END,
                    last_seen_at = ?,
                    expires_at = CASE WHEN expires_at = '' AND ? != '' THEN ? ELSE expires_at END,
                    country = CASE WHEN country = '' AND ? != '' THEN ? ELSE country END,
                    job_location = CASE WHEN job_location = '' AND ? != '' THEN ? ELSE job_location END,
                    visa_sponsorship = CASE WHEN visa_sponsorship = 'unknown' AND ? != 'unknown' THEN ? ELSE visa_sponsorship END,
                    relocation_assistance = CASE WHEN relocation_assistance = 'unknown' AND ? != 'unknown' THEN ? ELSE relocation_assistance END,
                    work_authorization = CASE WHEN work_authorization = '' AND ? != '' THEN ? ELSE work_authorization END,
                    remote_geo_restrictions = CASE WHEN remote_geo_restrictions = '' AND ? != '' THEN ? ELSE remote_geo_restrictions END,
                    international_eligible = CASE WHEN international_eligible = 'unknown' AND ? != 'unknown' THEN ? ELSE international_eligible END,
                    eligibility_evidence = CASE WHEN eligibility_evidence = '' AND ? != '' THEN ? ELSE eligibility_evidence END,
                    salary_text = CASE WHEN salary_text = '' AND ? != '' THEN ? ELSE salary_text END,
                    salary_currency = CASE WHEN salary_currency = '' AND ? != '' THEN ? ELSE salary_currency END,
                    language_code = CASE WHEN language_code = '' AND ? != '' THEN ? ELSE language_code END,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    src_count,
                    ats_job_id,
                    requisition_id,
                    norm_apply.canonical_url,
                    norm_apply.original_url,
                    description,
                    description,
                    description,
                    desc_status,
                    clean_posted_at,
                    clean_posted_at,
                    now,
                    now,
                    clean_expires_at,
                    clean_expires_at,
                    final_country,
                    final_country,
                    intl["job_location"],
                    intl["job_location"],
                    intl["visa_sponsorship"],
                    intl["visa_sponsorship"],
                    intl["relocation_assistance"],
                    intl["relocation_assistance"],
                    intl["work_authorization"],
                    intl["work_authorization"],
                    intl["remote_geo_restrictions"],
                    intl["remote_geo_restrictions"],
                    intl["international_eligible"],
                    intl["international_eligible"],
                    intl["eligibility_evidence"],
                    intl["eligibility_evidence"],
                    intl["salary_text"],
                    intl["salary_text"],
                    intl["salary_currency"],
                    intl["salary_currency"],
                    intl["language_code"],
                    intl["language_code"],
                    now,
                    job_id,
                ),
            )
        else:
            created = True
            job_id = str(uuid.uuid4())
            desc_status = "READY" if description else "PENDING"
            conn.execute(
                """
                INSERT INTO canonical_jobs (
                    job_id, company_id, board_id, ats_provider, ats_tenant, ats_job_id,
                    requisition_id, title, location, country, workplace_type, employment_type,
                    description, description_status, job_url, apply_url, application_status,
                    job_status, source_count, discovered_at, verified_at, updated_at,
                    posted_at, first_seen_at, last_seen_at, last_verified_at, expires_at,
                    employer_location, job_location, visa_sponsorship, relocation_assistance,
                    work_authorization, remote_geo_restrictions, international_eligible,
                    eligibility_evidence, salary_text, salary_currency, language_code
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, '', ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    company_id,
                    board_id,
                    provider,
                    tenant,
                    ats_job_id,
                    requisition_id,
                    title,
                    location,
                    final_country,
                    workplace_type,
                    employment_type,
                    description,
                    desc_status,
                    norm_job.canonical_url or job_url,
                    norm_apply.canonical_url or apply_url,
                    application_status,
                    job_status,
                    now,
                    now,
                    clean_posted_at,
                    now,
                    now,
                    clean_expires_at,
                    intl["employer_location"],
                    intl["job_location"],
                    intl["visa_sponsorship"],
                    intl["relocation_assistance"],
                    intl["work_authorization"],
                    intl["remote_geo_restrictions"],
                    intl["international_eligible"],
                    intl["eligibility_evidence"],
                    intl["salary_text"],
                    intl["salary_currency"],
                    intl["language_code"],
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO canonical_job_sources
                    (job_id, source_id, source_record_id, raw_url, observed_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (job_id, source_id, source_record_id, apply_url or job_url, now, json.dumps(metadata or {})),
            )

        from src.discovery.verification.freshness_intl import publication_origin
        origin, precision = publication_origin(meta, clean_posted_at)
        if origin and source_id.startswith("ats_adapter:"):
            conn.execute("""UPDATE canonical_jobs SET publication_source=?, publication_precision=?
                WHERE job_id=? AND posted_at=? AND coalesce(publication_source,'')=''""",
                (origin, precision, job_id, clean_posted_at))

        for ns, val in identities:
            conn.execute(
                """
                INSERT OR IGNORE INTO job_identities (job_id, identity_namespace, identity_value, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (job_id, ns, val, now),
            )

        for raw_u, norm_u, kind in (
            (job_url, norm_job.canonical_url, "posting"),
            (apply_url, norm_apply.canonical_url, "apply"),
        ):
            if norm_u:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO job_aliases (job_id, alias_url, normalized_url, url_kind, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (job_id, raw_u, norm_u, kind, now),
                )

        # Quarantine potential fuzzy matches (never auto-merge ambiguous titles)
        quarantined = self._detect_fuzzy_candidates(
            conn,
            job_id=job_id,
            company_id=company_id,
            title=title,
            location=location,
            description=description,
            requisition_id=requisition_id,
            now=now,
        )

        return {
            "job_id": job_id,
            "created": created,
            "company_id": company_id,
            "board_id": board_id,
            "quarantined_matches": quarantined,
        }

    def _detect_fuzzy_candidates(
        self,
        conn: sqlite3.Connection,
        *,
        job_id: str,
        company_id: str,
        title: str,
        location: str,
        description: str,
        requisition_id: str,
        now: str,
    ) -> list[str]:
        rows = conn.execute(
            """
            SELECT job_id, title, location, description, requisition_id
            FROM canonical_jobs
            WHERE company_id = ? AND job_id != ? AND job_status = 'OPEN'
            LIMIT 25
            """,
            (company_id, job_id),
        ).fetchall()
        flagged: list[str] = []
        for other_id, o_title, o_loc, o_desc, o_req in rows:
            if requisition_id and o_req and requisition_id != o_req:
                continue
            title_sim = text_shingle_similarity(title, o_title)
            if title_sim >= 0.85:
                desc_sim = text_shingle_similarity(f"{location} {description}", f"{o_loc} {o_desc}") if description and o_desc else title_sim
                if desc_sim >= 0.78:
                    existing = conn.execute(
                        "SELECT id FROM job_merge_history WHERE source_job_id = ? AND target_job_id = ? AND status = 'pending_review'",
                        (job_id, other_id),
                    ).fetchone()
                    if not existing:
                        conn.execute(
                            """
                            INSERT INTO job_merge_history
                                (source_job_id, target_job_id, merge_reason, similarity_score, status, details_json, created_at)
                            VALUES (?, ?, 'fuzzy_candidate_quarantine', ?, 'pending_review', ?, ?)
                            """,
                            (job_id, other_id, desc_sim, json.dumps({"title": title, "other_title": o_title}), now),
                        )
                    flagged.append(other_id)
        return flagged

    def merge_jobs(self, conn: sqlite3.Connection, source_job_id: str, target_job_id: str, reason: str = "manual_merge") -> int:
        """Merge source_job_id into target_job_id with reversible audit trail."""
        now = datetime.now().isoformat()
        snapshot = {
            "identities": [list(r) for r in conn.execute("SELECT identity_namespace, identity_value FROM job_identities WHERE job_id = ?", (source_job_id,)).fetchall()],
            "aliases": [list(r) for r in conn.execute("SELECT alias_url, normalized_url, url_kind FROM job_aliases WHERE job_id = ?", (source_job_id,)).fetchall()],
        }
        conn.execute("UPDATE OR IGNORE job_identities SET job_id = ? WHERE job_id = ?", (target_job_id, source_job_id))
        conn.execute("UPDATE OR IGNORE job_aliases SET job_id = ? WHERE job_id = ?", (target_job_id, source_job_id))
        conn.execute("UPDATE OR IGNORE canonical_job_sources SET job_id = ? WHERE job_id = ?", (target_job_id, source_job_id))
        conn.execute("UPDATE canonical_jobs SET job_status = 'MERGED', updated_at = ? WHERE job_id = ?", (now, source_job_id))
        src_count = conn.execute("SELECT COUNT(*) FROM canonical_job_sources WHERE job_id = ?", (target_job_id,)).fetchone()[0]
        conn.execute("UPDATE canonical_jobs SET source_count = ?, updated_at = ? WHERE job_id = ?", (src_count, now, target_job_id))
        cur = conn.execute(
            """
            INSERT INTO job_merge_history
                (source_job_id, target_job_id, merge_reason, similarity_score, status, details_json, created_at)
            VALUES (?, ?, ?, 1.0, 'merged', ?, ?)
            """,
            (source_job_id, target_job_id, reason, json.dumps(snapshot), now),
        )
        return int(cur.lastrowid)

    def revert_merge(self, conn: sqlite3.Connection, merge_id: int) -> bool:
        """Revert a previously recorded merge using its saved snapshot."""
        row = conn.execute(
            "SELECT source_job_id, target_job_id, details_json, status FROM job_merge_history WHERE id = ?",
            (merge_id,),
        ).fetchone()
        if not row or row[3] != "merged":
            return False
        source_job_id, target_job_id, details_raw, _ = row
        now = datetime.now().isoformat()
        details = json.loads(details_raw or "{}")
        for ns, val in details.get("identities", []):
            conn.execute(
                "UPDATE job_identities SET job_id = ? WHERE identity_namespace = ? AND identity_value = ?",
                (source_job_id, ns, val),
            )
        for _, norm_u, _ in details.get("aliases", []):
            conn.execute(
                "UPDATE job_aliases SET job_id = ? WHERE normalized_url = ?",
                (source_job_id, norm_u),
            )
        conn.execute("UPDATE canonical_jobs SET job_status = 'OPEN', updated_at = ? WHERE job_id = ?", (now, source_job_id))
        conn.execute("UPDATE job_merge_history SET status = 'reverted', reverted_at = ? WHERE id = ?", (now, merge_id))
        return True
