"""
Database schema migrations for AutoBot v2.
Non-destructive migrations ensuring tenant isolation and backward compatibility.
"""

import sqlite3
from datetime import datetime

from src.utils.logger import logger

CURRENT_SCHEMA_VERSION = 19


def _ensure_v18_production_engine(conn: sqlite3.Connection) -> None:
    """Additive v18 production schema: fact provenance, modes, attention reuse, usage metrics."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS profile_facts (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            fact_key            TEXT NOT NULL,
            category            TEXT NOT NULL DEFAULT 'general',
            value_json          TEXT NOT NULL DEFAULT '""',
            source              TEXT NOT NULL DEFAULT 'resume',
            resume_version      INTEGER,
            supporting_text     TEXT NOT NULL DEFAULT '',
            verification_status TEXT NOT NULL DEFAULT 'extracted',
            updated_at          TEXT NOT NULL,
            UNIQUE(user_id, fact_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_profile_facts_user ON profile_facts(user_id, category)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS groq_usage_logs (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id            INTEGER,
            task               TEXT NOT NULL,
            model              TEXT NOT NULL,
            prompt_tokens      INTEGER NOT NULL DEFAULT 0,
            completion_tokens  INTEGER NOT NULL DEFAULT 0,
            latency_ms         INTEGER NOT NULL DEFAULT 0,
            cached             INTEGER NOT NULL DEFAULT 0,
            success            INTEGER NOT NULL DEFAULT 1,
            estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
            created_at         INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS browser_usage_logs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER,
            provider      TEXT NOT NULL,
            action        TEXT NOT NULL,
            session_id    TEXT NOT NULL DEFAULT '',
            duration_ms   INTEGER NOT NULL DEFAULT 0,
            success       INTEGER NOT NULL DEFAULT 1,
            error_detail  TEXT NOT NULL DEFAULT '',
            created_at    INTEGER NOT NULL
        )
    """)
    dp_cols = {r[1] for r in conn.execute("PRAGMA table_info(dispatch_policy)")}
    for col, ddl in (
        ("application_mode", "TEXT NOT NULL DEFAULT 'manual'"),
        ("auto_scope", "TEXT NOT NULL DEFAULT '{}'"),
        ("authorized_at", "INTEGER"),
        ("scope_revision", "TEXT NOT NULL DEFAULT ''"),
        ("onboarding_completed", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in dp_cols:
            conn.execute(f"ALTER TABLE dispatch_policy ADD COLUMN {col} {ddl}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS review_memory_rules (
            user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            scope            TEXT NOT NULL,
            reuse_mode       TEXT NOT NULL DEFAULT 'remember_auto',
            employer_context TEXT NOT NULL DEFAULT '',
            country          TEXT NOT NULL DEFAULT '',
            currency         TEXT NOT NULL DEFAULT '',
            units            TEXT NOT NULL DEFAULT '',
            intent           TEXT NOT NULL DEFAULT '',
            updated          INTEGER NOT NULL,
            PRIMARY KEY(user_id, scope)
        )
    """)
    cp_cols = {r[1] for r in conn.execute("PRAGMA table_info(candidate_profiles)")}
    for col, ddl in (
        ("first_name", "TEXT NOT NULL DEFAULT ''"),
        ("middle_name", "TEXT NOT NULL DEFAULT ''"),
        ("last_name", "TEXT NOT NULL DEFAULT ''"),
        ("country_calling_code", "TEXT NOT NULL DEFAULT ''"),
        ("personal_website", "TEXT NOT NULL DEFAULT ''"),
        ("explicit_years_experience", "TEXT NOT NULL DEFAULT ''"),
        ("spoken_languages", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if col not in cp_cols:
            conn.execute(f"ALTER TABLE candidate_profiles ADD COLUMN {col} {ddl}")


    _ensure_v19_readiness_and_storage(conn)


def _ensure_v19_readiness_and_storage(conn: sqlite3.Connection) -> None:
    """v19 schema: worker heartbeats, object storage resume keys, browser cost telemetry."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS worker_heartbeats (
            worker_id     TEXT PRIMARY KEY,
            lane          TEXT NOT NULL DEFAULT 'all',
            provider      TEXT NOT NULL DEFAULT 'chromium',
            status        TEXT NOT NULL DEFAULT 'running',
            active_claims INTEGER NOT NULL DEFAULT 0,
            last_seen_at  INTEGER NOT NULL,
            detail        TEXT NOT NULL DEFAULT ''
        )
    """)
    bul_cols = {r[1] for r in conn.execute("PRAGMA table_info(browser_usage_logs)")}
    if "estimated_cost_usd" not in bul_cols:
        conn.execute("ALTER TABLE browser_usage_logs ADD COLUMN estimated_cost_usd REAL NOT NULL DEFAULT 0.0")
    rv_cols = {r[1] for r in conn.execute("PRAGMA table_info(resume_versions)")}
    if "object_key" not in rv_cols:
        conn.execute("ALTER TABLE resume_versions ADD COLUMN object_key TEXT NOT NULL DEFAULT ''")


def _review_storage(conn: sqlite3.Connection) -> None:
    """Complete early v15 databases without rebuilding the live job catalog."""
    columns = {row[1] for row in conn.execute("pragma table_info(review_memory)")}
    for name in ("label", "options"):
        if name not in columns:
            conn.execute(f"ALTER TABLE review_memory ADD COLUMN {name} TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_review_sampling ON application_queue(user_id,provider,updated,state)")
    conn.execute("""CREATE TABLE IF NOT EXISTS board_observations(
        provider TEXT NOT NULL, tenant TEXT NOT NULL, ts INTEGER NOT NULL DEFAULT(unixepoch()),
        requests INTEGER NOT NULL, fetch_ms INTEGER NOT NULL, process_ms INTEGER NOT NULL,
        success INTEGER NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_board_observed ON board_observations(ts)")
    # Board sync tests these keys for every posting inside a single write
    # transaction. A scan of every open posting blocks unrelated queue writes.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_board_posting ON canonical_jobs(ats_provider,ats_tenant,ats_job_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_company_status ON canonical_jobs(company_id,job_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_company_alias_domain ON company_aliases(alias_domain)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_company_alias_name ON company_aliases(alias_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_source_prefix ON jobs(stable_id COLLATE NOCASE)")


def run_migrations(conn: sqlite3.Connection) -> None:
    """Run all schema migrations idempotently against the given connection."""
    # Fast read-only check before acquiring any SQLite write lock across concurrent processes
    try:
        has_ver = conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version = ? LIMIT 1",
            (CURRENT_SCHEMA_VERSION,),
        ).fetchone()
        if has_ver:
            conn.execute("PRAGMA foreign_keys = ON")
            return
    except sqlite3.OperationalError:
        pass

    conn.execute("PRAGMA foreign_keys = ON")

    if conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('schema_migrations','review_memory','application_queue','origin_cooldown','canonical_jobs','company_aliases','jobs')").fetchone()[0] == 7 and conn.execute(
        "SELECT 1 FROM schema_migrations WHERE version IN (15,16,17,18)"
    ).fetchone():
        with conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            _review_storage(conn)
            _ensure_v18_production_engine(conn)
            _ensure_v19_readiness_and_storage(conn)
            conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES (?,?,?)",
                         (CURRENT_SCHEMA_VERSION, datetime.now().isoformat(), "Production engine: provenance, modes, attention reuse, usage metrics"))
        return

    # 1. Migration tracking table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL,
            description TEXT NOT NULL
        )
    """)

    # 2. Base tables (applications and sessions from legacy)
    # Using composite UNIQUE(user_id, job_id) to ensure complete tenant isolation
    conn.execute("""
        CREATE TABLE IF NOT EXISTS applications (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id         TEXT NOT NULL,
            job_title      TEXT NOT NULL,
            company        TEXT NOT NULL,
            location       TEXT,
            apply_type     TEXT NOT NULL,
            match_score    REAL DEFAULT 0.0,
            status         TEXT NOT NULL,
            url            TEXT,
            applied_at     TEXT NOT NULL,
            notes          TEXT,
            user_id        INTEGER DEFAULT 1,
            proof_screenshot TEXT DEFAULT '',
            failure_reason TEXT DEFAULT '',
            UNIQUE(user_id, job_id)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at     TEXT NOT NULL,
            ended_at       TEXT,
            total_applied  INTEGER DEFAULT 0,
            total_skipped  INTEGER DEFAULT 0,
            total_failed   INTEGER DEFAULT 0
        )
    """)

    # Ensure user_id, proof_screenshot, failure_reason columns exist on applications table
    app_cols = [r[1] for r in conn.execute("PRAGMA table_info(applications)").fetchall()]
    if "user_id" not in app_cols:
        conn.execute("ALTER TABLE applications ADD COLUMN user_id INTEGER DEFAULT 1")
    if "proof_screenshot" not in app_cols:
        conn.execute("ALTER TABLE applications ADD COLUMN proof_screenshot TEXT DEFAULT ''")
    if "failure_reason" not in app_cols:
        conn.execute("ALTER TABLE applications ADD COLUMN failure_reason TEXT DEFAULT ''")

    # Migrate legacy applications table with job_id UNIQUE constraint to UNIQUE(user_id, job_id)
    cur_app = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='applications'").fetchone()
    if cur_app and cur_app[0]:
        app_sql = cur_app[0]
        if "UNIQUE(user_id, job_id)" not in app_sql and ("job_id TEXT UNIQUE" in app_sql or "job_id         TEXT UNIQUE" in app_sql):
            conn.execute("""
                CREATE TABLE IF NOT EXISTS applications_migrated (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id         TEXT NOT NULL,
                    job_title      TEXT NOT NULL,
                    company        TEXT NOT NULL,
                    location       TEXT,
                    apply_type     TEXT NOT NULL,
                    match_score    REAL DEFAULT 0.0,
                    status         TEXT NOT NULL,
                    url            TEXT,
                    applied_at     TEXT NOT NULL,
                    notes          TEXT,
                    user_id        INTEGER DEFAULT 1,
                    UNIQUE(user_id, job_id)
                )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO applications_migrated
                SELECT id, job_id, job_title, company, location, apply_type, match_score, status, url, applied_at, notes, COALESCE(user_id, 1)
                FROM applications
            """)
            conn.execute("DROP TABLE applications")
            conn.execute("ALTER TABLE applications_migrated RENAME TO applications")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_user_id ON applications(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_job_id ON applications(job_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status)")

    # 3. Multi-User Foundations: users
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            email          TEXT UNIQUE NOT NULL,
            password_hash  TEXT NOT NULL,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            is_active      INTEGER DEFAULT 1,
            is_admin       INTEGER DEFAULT 0
        )
    """)
    if "is_admin" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")

    # Create default user if none exists (for backward compatibility)
    cur = conn.execute("SELECT id FROM users WHERE id = 1")
    if cur.fetchone() is None:
        # Default placeholder user for legacy single-tenant data
        # Default password is an unguessable locked placeholder; user can register their own
        now = datetime.now().isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO users (id, email, password_hash, created_at, updated_at, is_active, is_admin)
            VALUES (1, 'default@autobot.local', 'LOCKED_LEGACY_ACCOUNT', ?, ?, 1, 1)
            """,
            (now, now),
        )
    else:
        # Ensure user 1 has admin flag
        conn.execute("UPDATE users SET is_admin = 1 WHERE id = 1 AND is_admin = 0")

    # 3b. Persistent User Sessions
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_sessions (
            token          TEXT PRIMARY KEY,
            user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            email          TEXT NOT NULL,
            expires_at     TEXT NOT NULL,
            created_at     TEXT NOT NULL
        )
    """)
    # Retire legacy plaintext bearer tokens on upgrade.
    conn.execute("DELETE FROM user_sessions WHERE token NOT LIKE 'sha256:%'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at ON user_sessions(expires_at)")

    # 4. candidate_profiles
    conn.execute("""
        CREATE TABLE IF NOT EXISTS candidate_profiles (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id            INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            full_name          TEXT NOT NULL,
            email              TEXT,
            phone              TEXT,
            location           TEXT,
            country            TEXT,
            headline           TEXT,
            summary            TEXT,
            technical_skills   TEXT DEFAULT '[]',
            primary_skills     TEXT DEFAULT '[]',
            secondary_skills   TEXT DEFAULT '[]',
            experience         TEXT DEFAULT '[]',
            projects           TEXT DEFAULT '[]',
            education          TEXT DEFAULT '[]',
            certifications     TEXT DEFAULT '[]',
            achievements       TEXT DEFAULT '[]',
            contact_info       TEXT DEFAULT '{}',
            linkedin_url       TEXT,
            portfolio_url      TEXT,
            github_url         TEXT,
            created_at         TEXT NOT NULL,
            updated_at         TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_candidate_profiles_user_id ON candidate_profiles(user_id)")

    # 5. resume_versions
    conn.execute("""
        CREATE TABLE IF NOT EXISTS resume_versions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            version_name   TEXT NOT NULL,
            file_path      TEXT NOT NULL,
            file_hash      TEXT NOT NULL,
            parsed_data    TEXT DEFAULT '{}',
            is_active      INTEGER DEFAULT 1,
            created_at     TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_resume_versions_user_id ON resume_versions(user_id)")

    # 6. resume_evidence
    conn.execute("""
        CREATE TABLE IF NOT EXISTS resume_evidence (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            resume_version_id INTEGER NOT NULL REFERENCES resume_versions(id) ON DELETE CASCADE,
            user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            section           TEXT NOT NULL,
            content           TEXT NOT NULL,
            metadata          TEXT DEFAULT '{}',
            created_at        TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_resume_evidence_user ON resume_evidence(user_id, resume_version_id)")

    # 7. job_preferences
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_preferences (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id            INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            employment_types   TEXT DEFAULT '["full-time"]',
            target_roles       TEXT DEFAULT '[]',
            primary_skills     TEXT DEFAULT '[]',
            secondary_skills   TEXT DEFAULT '[]',
            experience_level   TEXT DEFAULT 'mid-senior',
            work_arrangement   TEXT DEFAULT 'remote',
            target_locations   TEXT DEFAULT '[]',
            eligible_countries TEXT DEFAULT '[]',
            min_salary         REAL DEFAULT 0.0,
            min_fit_threshold  REAL DEFAULT 60.0,
            created_at         TEXT NOT NULL,
            updated_at         TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_preferences_user_id ON job_preferences(user_id)")

    # 8. job_sources
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_sources (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            name                 TEXT NOT NULL,
            source_type          TEXT NOT NULL,
            board_token_or_slug  TEXT NOT NULL,
            base_url             TEXT,
            is_active            INTEGER DEFAULT 1,
            created_at           TEXT NOT NULL,
            UNIQUE(source_type, board_token_or_slug)
        )
    """)

    # 9. jobs
    conn.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            stable_id        TEXT UNIQUE NOT NULL,
            source_id        INTEGER REFERENCES job_sources(id),
            source_name      TEXT NOT NULL,
            title            TEXT NOT NULL,
            company          TEXT NOT NULL,
            description      TEXT NOT NULL,
            employment_type  TEXT DEFAULT 'full-time',
            location         TEXT DEFAULT '',
            country          TEXT DEFAULT '',
            is_remote        INTEGER DEFAULT 0,
            salary_info      TEXT DEFAULT '',
            publication_date TEXT DEFAULT '',
            application_url  TEXT DEFAULT '',
            raw_data         TEXT DEFAULT '{}',
            fingerprint      TEXT NOT NULL,
            created_at       TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_stable_id ON jobs(stable_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_fingerprint ON jobs(fingerprint)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_company_title ON jobs(company, title)")

    # NULL means a public listing. Imported postings belong only to their importer.
    # Historical imports with no surviving event must never become public.
    if "owner_user_id" not in {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}:
        conn.execute("ALTER TABLE jobs ADD COLUMN owner_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE")

    # 8b. v2.3 Columns on job_sources
    source_cols = {r[1] if isinstance(r, (tuple, list)) else r["name"] for r in conn.execute("PRAGMA table_info(job_sources)").fetchall()}
    if "refresh_interval" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN refresh_interval INTEGER DEFAULT 3600")
    if "status" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN status TEXT DEFAULT 'active'")
    if "last_synced_at" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_synced_at TEXT DEFAULT ''")
    if "concurrency_limit" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN concurrency_limit INTEGER DEFAULT 2")
    if "failure_count" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN failure_count INTEGER DEFAULT 0")
    if "last_error" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_error TEXT DEFAULT ''")
    if "last_success_at" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_success_at TEXT DEFAULT ''")
    if "last_failure_at" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_failure_at TEXT DEFAULT ''")
    if "next_sync_at" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN next_sync_at TEXT DEFAULT ''")
    if "last_sync_complete" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_sync_complete INTEGER DEFAULT 0")
    if "last_retrieved_count" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_retrieved_count INTEGER DEFAULT 0")
    if "last_expired_count" not in source_cols:
        conn.execute("ALTER TABLE job_sources ADD COLUMN last_expired_count INTEGER DEFAULT 0")

    # 9b. v2.3 Columns on jobs
    job_cols = {r[1] if isinstance(r, (tuple, list)) else r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "workplace_type" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN workplace_type TEXT DEFAULT 'on-site'")
    if "status" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN status TEXT DEFAULT 'active'")
    if "compensation_min" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN compensation_min REAL")
    if "compensation_max" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN compensation_max REAL")
    if "currency" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN currency TEXT DEFAULT 'USD'")
    if "discovered_at" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN discovered_at TEXT DEFAULT ''")
    if "source_updated_at" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN source_updated_at TEXT DEFAULT ''")
    if "last_verified_at" not in job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN last_verified_at TEXT DEFAULT ''")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_workplace ON jobs(workplace_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_sources_status ON job_sources(status)")

    # 10. job_requirements
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_requirements (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            req_type      TEXT NOT NULL,
            text          TEXT NOT NULL,
            weight        REAL DEFAULT 1.0,
            is_mandatory  INTEGER DEFAULT 0,
            created_at    TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_requirements_job_id ON job_requirements(job_id)")

    # 11. match_evaluations
    conn.execute("""
        CREATE TABLE IF NOT EXISTS match_evaluations (
            id                       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id                  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id                   INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            resume_version_id        INTEGER REFERENCES resume_versions(id),
            eligibility_status       TEXT NOT NULL,
            overall_score            REAL NOT NULL,
            required_skills_score    REAL NOT NULL,
            responsibilities_score   REAL NOT NULL,
            target_role_score        REAL NOT NULL,
            experience_edu_score     REAL NOT NULL,
            preferred_skills_score   REAL NOT NULL,
            matched_requirements     TEXT DEFAULT '[]',
            missing_requirements     TEXT DEFAULT '[]',
            evidence_references      TEXT DEFAULT '[]',
            mandatory_failures       TEXT DEFAULT '[]',
            explanation              TEXT NOT NULL,
            created_at               TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_match_eval_user_job ON match_evaluations(user_id, job_id)")

    # 12. application_packs
    conn.execute("""
        CREATE TABLE IF NOT EXISTS application_packs (
            id                        INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id                   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id                    INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            resume_version_id         INTEGER REFERENCES resume_versions(id),
            match_evaluation_id       INTEGER REFERENCES match_evaluations(id),
            tailored_resume_summary   TEXT DEFAULT '',
            tailored_experiences      TEXT DEFAULT '[]',
            cover_letter              TEXT DEFAULT '',
            question_drafts           TEXT DEFAULT '[]',
            missing_info_checklist    TEXT DEFAULT '[]',
            job_match_explanation    TEXT DEFAULT '',
            user_approved             INTEGER DEFAULT 0,
            created_at                TEXT NOT NULL,
            updated_at                TEXT NOT NULL
        )
    """)
    pack_cols = [r[1] for r in conn.execute("PRAGMA table_info(application_packs)").fetchall()]
    if "job_match_explanation" not in pack_cols:
        conn.execute("ALTER TABLE application_packs ADD COLUMN job_match_explanation TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_application_packs_user_job ON application_packs(user_id, job_id)")

    # 13. application_events
    conn.execute("""
        CREATE TABLE IF NOT EXISTS application_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_id          INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            pack_id         INTEGER REFERENCES application_packs(id),
            event_type      TEXT NOT NULL,
            status          TEXT NOT NULL,
            user_confirmed  INTEGER DEFAULT 0,
            proof_notes     TEXT DEFAULT '',
            created_at      TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_app_events_user ON application_events(user_id, job_id)")

    # 14. audit_logs
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
            action         TEXT NOT NULL,
            resource_type  TEXT NOT NULL,
            resource_id    TEXT,
            details        TEXT DEFAULT '{}',
            ip_address     TEXT DEFAULT '',
            prev_hash      TEXT DEFAULT '',
            entry_hash     TEXT DEFAULT '',
            created_at     TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_user ON audit_logs(user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action)")

    # Ensure prev_hash and entry_hash columns exist on existing tables
    audit_cols = {row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)").fetchall()}
    if "prev_hash" not in audit_cols:
        conn.execute("ALTER TABLE audit_logs ADD COLUMN prev_hash TEXT DEFAULT ''")
    if "entry_hash" not in audit_cols:
        conn.execute("ALTER TABLE audit_logs ADD COLUMN entry_hash TEXT DEFAULT ''")

    # 15. sync_runs (Discovery run tracking & completeness)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sync_runs (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            sync_run_id          TEXT UNIQUE NOT NULL,
            source_id            INTEGER REFERENCES job_sources(id),
            source_name          TEXT NOT NULL,
            source_type          TEXT NOT NULL,
            board_slug           TEXT NOT NULL,
            status               TEXT NOT NULL,
            is_complete          INTEGER DEFAULT 0,
            total_retrieved      INTEGER DEFAULT 0,
            new_jobs             INTEGER DEFAULT 0,
            updated_jobs         INTEGER DEFAULT 0,
            duplicates_removed   INTEGER DEFAULT 0,
            expired_jobs         INTEGER DEFAULT 0,
            error_message        TEXT DEFAULT '',
            started_at           TEXT NOT NULL,
            completed_at         TEXT DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_runs_slug ON sync_runs(source_type, board_slug)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_runs_status ON sync_runs(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sync_runs_started ON sync_runs(started_at)")

    # 16. scheduler_leases (Multi-process distributed leases with ownership tokens & crash recovery)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scheduler_leases (
            resource_key       TEXT PRIMARY KEY,
            owner_token        TEXT NOT NULL,
            acquired_at        TEXT NOT NULL,
            expires_at         TEXT NOT NULL,
            last_heartbeat_at  TEXT NOT NULL,
            metadata           TEXT DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scheduler_leases_expires ON scheduler_leases(expires_at)")

    # 17. learned_qa_rules (Self-learning persistent user instructions & Q&A answers)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learned_qa_rules (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id              INTEGER NOT NULL DEFAULT 1,
            question_pattern     TEXT NOT NULL,
            normalized_question  TEXT NOT NULL,
            field_type           TEXT DEFAULT 'text',
            options_json         TEXT DEFAULT '[]',
            user_answer          TEXT NOT NULL,
            instruction_note     TEXT DEFAULT '',
            source_job_id        TEXT DEFAULT '',
            source_company       TEXT DEFAULT '',
            hit_count            INTEGER DEFAULT 0,
            is_active            INTEGER DEFAULT 1,
            created_at           TEXT NOT NULL,
            updated_at           TEXT NOT NULL,
            UNIQUE(user_id, normalized_question)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_learned_qa_user ON learned_qa_rules(user_id, is_active)")

    # 18. pending_form_questions (Unknown questions where AutoBot paused with proof image for user input)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_form_questions (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id              INTEGER NOT NULL DEFAULT 1,
            job_id               TEXT NOT NULL,
            job_title            TEXT DEFAULT '',
            company              TEXT DEFAULT '',
            question_text        TEXT NOT NULL,
            normalized_question  TEXT NOT NULL,
            field_type           TEXT DEFAULT 'text',
            options_json         TEXT DEFAULT '[]',
            reason               TEXT DEFAULT '',
            proof_screenshot     TEXT DEFAULT '',
            status               TEXT DEFAULT 'pending',
            resolved_answer      TEXT DEFAULT '',
            created_at           TEXT NOT NULL,
            resolved_at          TEXT DEFAULT '',
            UNIQUE(user_id, job_id, normalized_question)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_q_user_job ON pending_form_questions(user_id, job_id, status)")

    # Legacy indexes
    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_job_id ON applications(job_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status)")

    # ── Phase 1 Universal ATS Discovery & Canonical Identity Tables ────────
    conn.execute("""
        CREATE TABLE IF NOT EXISTS companies (
            id              TEXT PRIMARY KEY,
            canonical_name  TEXT NOT NULL,
            normalized_name TEXT NOT NULL,
            primary_domain  TEXT NOT NULL DEFAULT '',
            website_url     TEXT NOT NULL DEFAULT '',
            metadata_json   TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            UNIQUE(normalized_name, primary_domain)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_companies_domain ON companies(primary_domain)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS company_aliases (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id    TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            alias_name    TEXT NOT NULL DEFAULT '',
            alias_domain  TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL,
            UNIQUE(alias_name, alias_domain)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS ats_boards (
            id               TEXT PRIMARY KEY,
            company_id       TEXT REFERENCES companies(id) ON DELETE SET NULL,
            provider         TEXT NOT NULL,
            tenant_key       TEXT NOT NULL,
            career_site_key  TEXT NOT NULL DEFAULT 'default',
            board_url        TEXT NOT NULL DEFAULT '',
            api_url          TEXT NOT NULL DEFAULT '',
            status           TEXT NOT NULL DEFAULT 'active',
            last_verified_at TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL,
            UNIQUE(provider, tenant_key, career_site_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ats_boards_provider ON ats_boards(provider, tenant_key)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS board_aliases (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            board_id    TEXT NOT NULL REFERENCES ats_boards(id) ON DELETE CASCADE,
            alias_url   TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            UNIQUE(alias_url)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS canonical_jobs (
            job_id             TEXT PRIMARY KEY,
            company_id         TEXT REFERENCES companies(id) ON DELETE SET NULL,
            board_id           TEXT REFERENCES ats_boards(id) ON DELETE SET NULL,
            ats_provider       TEXT NOT NULL DEFAULT 'custom_website',
            ats_tenant         TEXT NOT NULL DEFAULT '',
            ats_job_id         TEXT NOT NULL DEFAULT '',
            requisition_id     TEXT DEFAULT '',
            title              TEXT NOT NULL,
            location           TEXT NOT NULL DEFAULT '',
            country            TEXT NOT NULL DEFAULT '',
            workplace_type     TEXT NOT NULL DEFAULT 'on-site',
            employment_type    TEXT NOT NULL DEFAULT 'full-time',
            description        TEXT NOT NULL DEFAULT '',
            description_status TEXT NOT NULL DEFAULT 'PENDING',
            job_url            TEXT NOT NULL DEFAULT '',
            apply_url          TEXT NOT NULL DEFAULT '',
            application_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
            job_status         TEXT NOT NULL DEFAULT 'OPEN',
            source_count       INTEGER NOT NULL DEFAULT 1,
            legacy_job_id      INTEGER,
            discovered_at      TEXT NOT NULL,
            verified_at        TEXT NOT NULL DEFAULT '',
            updated_at         TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_jobs_status ON canonical_jobs(application_status, job_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_jobs_company ON canonical_jobs(company_id, title)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_identities (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id              TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            identity_namespace  TEXT NOT NULL,
            identity_value      TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            UNIQUE(identity_namespace, identity_value)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_identities_job ON job_identities(job_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_aliases (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id          TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            alias_url       TEXT NOT NULL,
            normalized_url  TEXT NOT NULL,
            url_kind        TEXT NOT NULL DEFAULT 'posting',
            created_at      TEXT NOT NULL,
            UNIQUE(normalized_url)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_aliases_job ON job_aliases(job_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS application_forms (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id              TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            form_url            TEXT NOT NULL,
            normalized_form_url TEXT NOT NULL,
            provider            TEXT NOT NULL DEFAULT 'custom_website',
            form_kind           TEXT NOT NULL DEFAULT 'external',
            verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
            employer_verified   INTEGER NOT NULL DEFAULT 0,
            job_id_verified     INTEGER NOT NULL DEFAULT 0,
            evidence_json       TEXT NOT NULL DEFAULT '{}',
            verified_at         TEXT NOT NULL DEFAULT '',
            UNIQUE(job_id, normalized_form_url)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS canonical_job_sources (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id            TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            source_id         TEXT NOT NULL,
            source_record_id  TEXT NOT NULL,
            raw_url           TEXT NOT NULL DEFAULT '',
            observed_at       TEXT NOT NULL,
            metadata_json     TEXT NOT NULL DEFAULT '{}',
            UNIQUE(source_id, source_record_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cjs_job ON canonical_job_sources(job_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS discovery_candidates (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id           TEXT NOT NULL,
            source_record_id    TEXT NOT NULL,
            company_name        TEXT NOT NULL DEFAULT '',
            company_domain      TEXT NOT NULL DEFAULT '',
            title               TEXT NOT NULL DEFAULT '',
            raw_url             TEXT NOT NULL DEFAULT '',
            apply_url_hint      TEXT NOT NULL DEFAULT '',
            ats_provider_hint   TEXT NOT NULL DEFAULT '',
            ats_job_id_hint     TEXT NOT NULL DEFAULT '',
            requisition_id_hint TEXT NOT NULL DEFAULT '',
            signal_kind         TEXT NOT NULL DEFAULT 'job_posting',
            status              TEXT NOT NULL DEFAULT 'pending',
            canonical_job_id    TEXT DEFAULT '',
            payload_json        TEXT NOT NULL DEFAULT '{}',
            created_at          TEXT NOT NULL,
            UNIQUE(source_id, source_record_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dc_status ON discovery_candidates(status)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS verification_history (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id           TEXT NOT NULL,
            target_url       TEXT NOT NULL,
            previous_status  TEXT NOT NULL DEFAULT '',
            new_status       TEXT NOT NULL,
            http_status      INTEGER DEFAULT 0,
            reason           TEXT NOT NULL DEFAULT '',
            checked_at       TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS crawl_tasks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            task_type   TEXT NOT NULL,
            target_key  TEXT NOT NULL,
            target_url  TEXT NOT NULL DEFAULT '',
            priority    INTEGER NOT NULL DEFAULT 50,
            status      TEXT NOT NULL DEFAULT 'pending',
            attempts    INTEGER NOT NULL DEFAULT 0,
            next_run_at TEXT NOT NULL DEFAULT '',
            last_error  TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            UNIQUE(task_type, target_key)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS source_registry (
            source_id             TEXT PRIMARY KEY,
            name                  TEXT NOT NULL,
            category              TEXT NOT NULL,
            license               TEXT NOT NULL DEFAULT '',
            commercial_allowed    INTEGER NOT NULL DEFAULT 1,
            requires_credentials  INTEGER NOT NULL DEFAULT 0,
            paid                  INTEGER NOT NULL DEFAULT 0,
            enabled               INTEGER NOT NULL DEFAULT 0,
            frequency             TEXT NOT NULL DEFAULT 'daily',
            availability          TEXT NOT NULL DEFAULT 'available',
            config_json           TEXT NOT NULL DEFAULT '{}',
            last_run_at           TEXT NOT NULL DEFAULT '',
            last_status           TEXT NOT NULL DEFAULT '',
            updated_at            TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS source_usage (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id           TEXT NOT NULL,
            period_ym           TEXT NOT NULL,
            records_retrieved   INTEGER NOT NULL DEFAULT 0,
            requests_made       INTEGER NOT NULL DEFAULT 0,
            estimated_cost_usd  REAL NOT NULL DEFAULT 0.0,
            quota_limit         INTEGER NOT NULL DEFAULT 0,
            updated_at          TEXT NOT NULL,
            UNIQUE(source_id, period_ym)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_merge_history (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source_job_id     TEXT NOT NULL,
            target_job_id     TEXT NOT NULL,
            merge_reason      TEXT NOT NULL,
            similarity_score  REAL NOT NULL DEFAULT 1.0,
            status            TEXT NOT NULL DEFAULT 'merged',
            details_json      TEXT NOT NULL DEFAULT '{}',
            created_at        TEXT NOT NULL,
            reverted_at       TEXT NOT NULL DEFAULT ''
        )
    """)

    # ── Phase 9: Freshness, International Eligibility, Checkpoints, Alerts, Cache ──
    def _ensure_columns(table: str, col_defs: list[tuple[str, str]]) -> int:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        added = 0
        for col_name, col_sql in col_defs:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_sql}")
                added += 1
        return added

    added_cj_cols = _ensure_columns("canonical_jobs", [
        ("posted_at", "TEXT NOT NULL DEFAULT ''"),
        ("first_seen_at", "TEXT NOT NULL DEFAULT ''"),
        ("last_seen_at", "TEXT NOT NULL DEFAULT ''"),
        ("last_verified_at", "TEXT NOT NULL DEFAULT ''"),
        ("expires_at", "TEXT NOT NULL DEFAULT ''"),
        ("closed_at", "TEXT NOT NULL DEFAULT ''"),
        ("employer_location", "TEXT NOT NULL DEFAULT ''"),
        ("job_location", "TEXT NOT NULL DEFAULT ''"),
        ("visa_sponsorship", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("relocation_assistance", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("work_authorization", "TEXT NOT NULL DEFAULT ''"),
        ("remote_geo_restrictions", "TEXT NOT NULL DEFAULT ''"),
        ("international_eligible", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("eligibility_evidence", "TEXT NOT NULL DEFAULT ''"),
        ("salary_text", "TEXT NOT NULL DEFAULT ''"),
        ("salary_currency", "TEXT NOT NULL DEFAULT ''"),
        ("language_code", "TEXT NOT NULL DEFAULT ''"),
    ])
    # Preserve existing first_seen_at / last_seen_at / last_verified_at without re-scanning on every request
    if added_cj_cols:
        conn.execute("""
            UPDATE canonical_jobs
            SET first_seen_at = CASE WHEN first_seen_at = '' THEN discovered_at ELSE first_seen_at END,
                last_seen_at = CASE WHEN last_seen_at = '' THEN updated_at ELSE last_seen_at END,
                last_verified_at = CASE WHEN last_verified_at = '' THEN verified_at ELSE last_verified_at END,
                job_location = CASE WHEN job_location = '' THEN location ELSE job_location END
            WHERE first_seen_at = '' OR last_seen_at = '' OR (last_verified_at = '' AND verified_at != '') OR (job_location = '' AND location != '')
        """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_freshness ON canonical_jobs(job_status, application_status, posted_at DESC, first_seen_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_country ON canonical_jobs(country, visa_sponsorship, international_eligible)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_provider ON canonical_jobs(ats_provider, job_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_title ON canonical_jobs(title)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_last_seen ON canonical_jobs(last_seen_at)")

    _ensure_columns("companies", [
        ("industry", "TEXT NOT NULL DEFAULT ''"),
        ("hq_country", "TEXT NOT NULL DEFAULT ''"),
        ("company_size", "TEXT NOT NULL DEFAULT ''"),
        ("career_page_url", "TEXT NOT NULL DEFAULT ''"),
        ("ats_provider", "TEXT NOT NULL DEFAULT ''"),
        ("last_synced_at", "TEXT NOT NULL DEFAULT ''"),
    ])

    _ensure_columns("job_sources", [
        ("activity_tier", "TEXT NOT NULL DEFAULT 'normal'"),
        ("etag", "TEXT NOT NULL DEFAULT ''"),
        ("last_modified_hdr", "TEXT NOT NULL DEFAULT ''"),
        ("empty_streak", "INTEGER NOT NULL DEFAULT 0"),
        ("jobs_added_last_run", "INTEGER NOT NULL DEFAULT 0"),
    ])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_js_due ON job_sources(is_active, status, next_sync_at, activity_tier, failure_count)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS ingestion_checkpoints (
            source_id         TEXT PRIMARY KEY,
            cursor_or_offset  TEXT NOT NULL DEFAULT '',
            etag              TEXT NOT NULL DEFAULT '',
            total_processed   INTEGER NOT NULL DEFAULT 0,
            imported_count    INTEGER NOT NULL DEFAULT 0,
            rejected_count    INTEGER NOT NULL DEFAULT 0,
            duplicate_count   INTEGER NOT NULL DEFAULT 0,
            verified_count    INTEGER NOT NULL DEFAULT 0,
            unresolved_count  INTEGER NOT NULL DEFAULT 0,
            stats_json        TEXT NOT NULL DEFAULT '{}',
            last_status       TEXT NOT NULL DEFAULT '',
            updated_at        TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS api_credentials_meta (
            provider_id          TEXT PRIMARY KEY,
            env_var              TEXT NOT NULL,
            signup_url           TEXT NOT NULL DEFAULT '',
            docs_url             TEXT NOT NULL DEFAULT '',
            free_tier_note       TEXT NOT NULL DEFAULT '',
            configured           INTEGER NOT NULL DEFAULT 0,
            key_hint             TEXT NOT NULL DEFAULT '',
            last_test_at         TEXT NOT NULL DEFAULT '',
            last_test_status     TEXT NOT NULL DEFAULT '',
            last_test_message    TEXT NOT NULL DEFAULT '',
            last_success_at      TEXT NOT NULL DEFAULT '',
            unique_verified_jobs INTEGER NOT NULL DEFAULT 0,
            updated_at           TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_alerts (
            id                     TEXT PRIMARY KEY,
            user_id                INTEGER NOT NULL DEFAULT 1,
            name                   TEXT NOT NULL DEFAULT '',
            keywords               TEXT NOT NULL DEFAULT '',
            country                TEXT NOT NULL DEFAULT '',
            ats_provider           TEXT NOT NULL DEFAULT '',
            visa_sponsorship       TEXT NOT NULL DEFAULT '',
            international_eligible TEXT NOT NULL DEFAULT '',
            workplace_type         TEXT NOT NULL DEFAULT '',
            max_age_hours          INTEGER NOT NULL DEFAULT 168,
            active                 INTEGER NOT NULL DEFAULT 1,
            last_checked_at        TEXT NOT NULL DEFAULT '',
            created_at             TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_notifications (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            alert_id          TEXT NOT NULL REFERENCES job_alerts(id) ON DELETE CASCADE,
            canonical_job_id  TEXT NOT NULL REFERENCES canonical_jobs(job_id) ON DELETE CASCADE,
            title             TEXT NOT NULL DEFAULT '',
            company_name      TEXT NOT NULL DEFAULT '',
            apply_url         TEXT NOT NULL DEFAULT '',
            posted_at         TEXT NOT NULL DEFAULT '',
            status            TEXT NOT NULL DEFAULT 'unread',
            created_at        TEXT NOT NULL,
            UNIQUE(alert_id, canonical_job_id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_notif_status ON alert_notifications(status, created_at DESC)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS resume_match_cache (
            user_id       INTEGER NOT NULL DEFAULT 1,
            job_key       TEXT NOT NULL,
            resume_hash   TEXT NOT NULL,
            content_hash  TEXT NOT NULL,
            score         REAL NOT NULL DEFAULT 0.0,
            aligned       INTEGER NOT NULL DEFAULT 0,
            reason        TEXT NOT NULL DEFAULT '',
            updated_at    TEXT NOT NULL,
            PRIMARY KEY (user_id, job_key, resume_hash, content_hash)
        )
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_cj_legacy ON canonical_jobs(legacy_job_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS search_runs (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            version INTEGER REFERENCES resume_versions(id) ON DELETE CASCADE,
            generation TEXT NOT NULL, state TEXT NOT NULL, discover INTEGER NOT NULL,
            scored INTEGER DEFAULT 0, warning TEXT DEFAULT '', updated INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_matches (
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL, generation TEXT NOT NULL, revision TEXT NOT NULL,
            score REAL NOT NULL, eligibility TEXT NOT NULL, provider TEXT NOT NULL,
            PRIMARY KEY(user_id,job_key)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_match_rank ON job_matches(user_id,generation,score DESC,job_key)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS application_queue (
            id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            job_key TEXT NOT NULL, generation TEXT NOT NULL, version INTEGER NOT NULL,
            target TEXT NOT NULL, state TEXT NOT NULL, detail TEXT DEFAULT '',
            answers TEXT NOT NULL, form TEXT DEFAULT '', before_png TEXT DEFAULT '',
            after_png TEXT DEFAULT '', receipt TEXT DEFAULT '', updated INTEGER NOT NULL,
            UNIQUE(user_id,job_key), UNIQUE(user_id,target)
        )
    """)
    conn.execute("""
        UPDATE jobs SET owner_user_id = (
            SELECT e.user_id FROM application_events e
            WHERE e.job_id = jobs.id AND e.event_type = 'discovered'
            ORDER BY e.id DESC LIMIT 1
        ), workplace_type = CASE WHEN is_remote THEN 'remote' ELSE workplace_type END
        WHERE stable_id LIKE 'manual:%' AND source_name = 'LinkedIn (User Supplied)'
          AND owner_user_id IS NULL
    """)
    conn.execute("""
        UPDATE jobs SET status = 'private_unassigned'
        WHERE stable_id LIKE 'manual:%' AND source_name = 'LinkedIn (User Supplied)'
          AND owner_user_id IS NULL
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_user_id)")
    if "screening_answers" not in {r[1] for r in conn.execute("PRAGMA table_info(job_preferences)")}:
        conn.execute("ALTER TABLE job_preferences ADD COLUMN screening_answers TEXT DEFAULT '{}'")
    _ensure_columns("application_queue", [
        ("lease", "TEXT DEFAULT ''"), ("attempt", "TEXT DEFAULT ''"), ("provider", "TEXT DEFAULT ''"),
        ("approval","TEXT DEFAULT ''"), ("expires","INTEGER DEFAULT 0"), ("signature","TEXT DEFAULT ''"),
        ("sent_at","INTEGER"), ("reason","TEXT DEFAULT ''"), ("review_at","INTEGER"),
        ("review_ms","INTEGER"), ("checked_eligibility","INTEGER DEFAULT 0"),
    ])
    _ensure_columns("canonical_jobs", [("publication_source","TEXT DEFAULT ''"), ("publication_precision","TEXT DEFAULT ''")])
    conn.execute("""CREATE TABLE IF NOT EXISTS dispatch_policy(
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        zone TEXT NOT NULL DEFAULT 'Asia/Kolkata', goal INTEGER NOT NULL DEFAULT 150,
        cap INTEGER NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0,
        fixture INTEGER NOT NULL DEFAULT 0, window_hours INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dispatch_keys(
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,identity TEXT NOT NULL,
        attempt TEXT NOT NULL, PRIMARY KEY(user_id,identity))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dispatch_attempts(
        attempt TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        job_key TEXT NOT NULL,snapshot TEXT NOT NULL,sent_at INTEGER NOT NULL,
        confirmed_at INTEGER,proof_hash TEXT, UNIQUE(user_id,job_key))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS attempt_events(
        id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        job_key TEXT NOT NULL,attempt TEXT NOT NULL,provider TEXT NOT NULL,
        stage TEXT NOT NULL,reason TEXT NOT NULL,ts INTEGER NOT NULL DEFAULT(unixepoch()),
        elapsed_ms INTEGER,adapter TEXT NOT NULL,evidence TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_attempt_history ON attempt_events(user_id,attempt,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dispatch_day ON application_queue(user_id,sent_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS review_memory(
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        scope TEXT NOT NULL, answer TEXT NOT NULL, updated INTEGER NOT NULL,
        PRIMARY KEY(user_id,scope))""")
    _review_storage(conn)
    _ensure_v18_production_engine(conn)
    _ensure_v19_readiness_and_storage(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS origin_cooldown(
        origin TEXT PRIMARY KEY, until_ts INTEGER NOT NULL)""")
    queue_columns = {r[1] for r in conn.execute("PRAGMA table_info(application_queue)")}
    if "inspection_ms" not in queue_columns:
        conn.execute("ALTER TABLE application_queue ADD COLUMN inspection_ms INTEGER")
    if "attempt_ms" not in queue_columns:
        conn.execute("ALTER TABLE application_queue ADD COLUMN attempt_ms INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_state ON application_queue(state,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_queue_progress ON application_queue(user_id,state,updated)")
    conn.execute(
        "INSERT OR REPLACE INTO schema_migrations (version, applied_at, description) VALUES (?, ?, ?)",
        (CURRENT_SCHEMA_VERSION, datetime.now().isoformat(), "Reviewed dispatch leases, scoped approvals and transmission evidence"),
    )
    conn.commit()
    logger.info("[db]✓ Database schema migrations applied successfully[/db]")
