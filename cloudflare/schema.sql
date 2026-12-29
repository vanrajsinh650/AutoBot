-- AutoBot Production D1 Schema (Cloudflare Workers + D1 SQLite)

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  is_active INTEGER DEFAULT 1,
  is_admin INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  email TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id ON user_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at ON user_sessions(expires_at);

CREATE TABLE IF NOT EXISTS candidate_profiles (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  full_name TEXT NOT NULL DEFAULT '',
  email TEXT DEFAULT '',
  phone TEXT DEFAULT '',
  location TEXT DEFAULT '',
  country TEXT DEFAULT '',
  headline TEXT DEFAULT '',
  summary TEXT DEFAULT '',
  technical_skills TEXT DEFAULT '[]',
  primary_skills TEXT DEFAULT '[]',
  secondary_skills TEXT DEFAULT '[]',
  experience TEXT DEFAULT '[]',
  projects TEXT DEFAULT '[]',
  education TEXT DEFAULT '[]',
  certifications TEXT DEFAULT '[]',
  achievements TEXT DEFAULT '[]',
  contact_info TEXT DEFAULT '{}',
  linkedin_url TEXT DEFAULT '',
  portfolio_url TEXT DEFAULT '',
  github_url TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resume_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  version_name TEXT NOT NULL,
  file_path TEXT NOT NULL,
  file_hash TEXT NOT NULL,
  parsed_data TEXT DEFAULT '{}',
  raw_text TEXT DEFAULT '',
  is_active INTEGER DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resume_versions_user_id ON resume_versions(user_id);

CREATE TABLE IF NOT EXISTS job_preferences (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  employment_types TEXT DEFAULT '["full-time"]',
  target_roles TEXT DEFAULT '["Software Engineer"]',
  primary_skills TEXT DEFAULT '[]',
  secondary_skills TEXT DEFAULT '[]',
  experience_level TEXT DEFAULT 'mid-senior',
  work_arrangement TEXT DEFAULT 'remote',
  target_locations TEXT DEFAULT '[]',
  eligible_countries TEXT DEFAULT '[]',
  min_salary REAL DEFAULT 0.0,
  min_fit_threshold REAL DEFAULT 60.0,
  screening_answers TEXT DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  source_type TEXT NOT NULL,
  board_token_or_slug TEXT NOT NULL,
  base_url TEXT DEFAULT '',
  is_active INTEGER DEFAULT 1,
  refresh_interval INTEGER DEFAULT 3600,
  status TEXT DEFAULT 'active',
  last_synced_at TEXT DEFAULT '',
  last_success_at TEXT DEFAULT '',
  last_failure_at TEXT DEFAULT '',
  next_sync_at TEXT DEFAULT '',
  last_sync_complete INTEGER DEFAULT 0,
  last_retrieved_count INTEGER DEFAULT 0,
  last_expired_count INTEGER DEFAULT 0,
  concurrency_limit INTEGER DEFAULT 2,
  failure_count INTEGER DEFAULT 0,
  last_error TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(source_type, board_token_or_slug)
);

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  stable_id TEXT UNIQUE NOT NULL,
  source_id INTEGER REFERENCES job_sources(id),
  source_name TEXT NOT NULL,
  title TEXT NOT NULL,
  company TEXT NOT NULL,
  description TEXT NOT NULL,
  employment_type TEXT DEFAULT 'full-time',
  workplace_type TEXT DEFAULT 'on-site',
  location TEXT DEFAULT '',
  country TEXT DEFAULT '',
  is_remote INTEGER DEFAULT 0,
  salary_info TEXT DEFAULT '',
  publication_date TEXT DEFAULT '',
  application_url TEXT DEFAULT '',
  raw_data TEXT DEFAULT '{}',
  fingerprint TEXT NOT NULL,
  status TEXT DEFAULT 'active',
  owner_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  discovered_at TEXT DEFAULT '',
  source_updated_at TEXT DEFAULT '',
  last_verified_at TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_stable_id ON jobs(stable_id);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_user_id);

CREATE TABLE IF NOT EXISTS match_evaluations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  resume_version_id INTEGER REFERENCES resume_versions(id),
  eligibility_status TEXT NOT NULL,
  overall_score REAL NOT NULL,
  required_skills_score REAL NOT NULL,
  responsibilities_score REAL NOT NULL,
  target_role_score REAL NOT NULL,
  experience_edu_score REAL NOT NULL,
  preferred_skills_score REAL NOT NULL,
  matched_requirements TEXT DEFAULT '[]',
  missing_requirements TEXT DEFAULT '[]',
  evidence_references TEXT DEFAULT '[]',
  mandatory_failures TEXT DEFAULT '[]',
  explanation TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_match_eval_user_job ON match_evaluations(user_id, job_id);

CREATE TABLE IF NOT EXISTS application_packs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  resume_version_id INTEGER REFERENCES resume_versions(id),
  match_evaluation_id INTEGER REFERENCES match_evaluations(id),
  tailored_resume_summary TEXT DEFAULT '',
  tailored_experiences TEXT DEFAULT '[]',
  cover_letter TEXT DEFAULT '',
  question_drafts TEXT DEFAULT '[]',
  missing_info_checklist TEXT DEFAULT '[]',
  job_match_explanation TEXT DEFAULT '',
  user_approved INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_application_packs_user_job ON application_packs(user_id, job_id);

CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  job_title TEXT NOT NULL,
  company TEXT NOT NULL,
  location TEXT DEFAULT '',
  apply_type TEXT NOT NULL,
  match_score REAL DEFAULT 0.0,
  status TEXT NOT NULL,
  url TEXT DEFAULT '',
  applied_at TEXT NOT NULL,
  notes TEXT DEFAULT '',
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  proof_screenshot TEXT DEFAULT '',
  failure_reason TEXT DEFAULT '',
  UNIQUE(user_id, job_id)
);
CREATE INDEX IF NOT EXISTS idx_applications_user_id ON applications(user_id);

CREATE TABLE IF NOT EXISTS application_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
  pack_id INTEGER REFERENCES application_packs(id),
  event_type TEXT NOT NULL,
  status TEXT NOT NULL,
  user_confirmed INTEGER DEFAULT 0,
  proof_notes TEXT DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_events_user ON application_events(user_id, job_id);

CREATE TABLE IF NOT EXISTS learned_qa_rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  question_pattern TEXT NOT NULL,
  normalized_question TEXT NOT NULL,
  field_type TEXT DEFAULT 'text',
  options_json TEXT DEFAULT '[]',
  user_answer TEXT NOT NULL,
  instruction_note TEXT DEFAULT '',
  source_job_id TEXT DEFAULT '',
  source_company TEXT DEFAULT '',
  hit_count INTEGER DEFAULT 0,
  is_active INTEGER DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(user_id, normalized_question)
);

CREATE TABLE IF NOT EXISTS pending_form_questions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_id TEXT NOT NULL,
  job_title TEXT DEFAULT '',
  company TEXT DEFAULT '',
  question_text TEXT NOT NULL,
  normalized_question TEXT NOT NULL,
  field_type TEXT DEFAULT 'text',
  options_json TEXT DEFAULT '[]',
  reason TEXT DEFAULT '',
  proof_screenshot TEXT DEFAULT '',
  status TEXT DEFAULT 'pending',
  resolved_answer TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  resolved_at TEXT DEFAULT '',
  UNIQUE(user_id, job_id, normalized_question)
);

CREATE TABLE IF NOT EXISTS job_alerts (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL DEFAULT '',
  keywords TEXT NOT NULL DEFAULT '',
  country TEXT NOT NULL DEFAULT '',
  ats_provider TEXT NOT NULL DEFAULT '',
  visa_sponsorship TEXT NOT NULL DEFAULT '',
  international_eligible TEXT NOT NULL DEFAULT '',
  workplace_type TEXT NOT NULL DEFAULT '',
  max_age_hours INTEGER NOT NULL DEFAULT 168,
  active INTEGER NOT NULL DEFAULT 1,
  last_checked_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_key TEXT NOT NULL,
  title TEXT NOT NULL,
  company TEXT NOT NULL,
  apply_url TEXT DEFAULT '',
  platform TEXT DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  answers_json TEXT DEFAULT '{}',
  receipt_id TEXT DEFAULT '',
  message TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(user_id, job_key)
);

CREATE TABLE IF NOT EXISTS audit_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  action TEXT NOT NULL,
  details TEXT DEFAULT '',
  created_at TEXT NOT NULL
);

INSERT OR IGNORE INTO job_sources (name, source_type, board_token_or_slug, base_url, is_active, refresh_interval, status, created_at) VALUES
  ('Cloudflare', 'greenhouse', 'cloudflare', 'https://boards.greenhouse.io/cloudflare', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Figma', 'greenhouse', 'figma', 'https://boards.greenhouse.io/figma', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Datadog', 'greenhouse', 'datadog', 'https://boards.greenhouse.io/datadog', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Discord', 'greenhouse', 'discord', 'https://boards.greenhouse.io/discord', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Ramp', 'ashby', 'ramp', 'https://jobs.ashbyhq.com/ramp', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Notion', 'ashby', 'notion', 'https://jobs.ashbyhq.com/notion', 1, 3600, 'active', '2026-12-29T00:00:00Z'),
  ('Lever Demo', 'lever', 'leverdemo', 'https://jobs.lever.co/leverdemo', 1, 3600, 'active', '2026-12-29T00:00:00Z');
