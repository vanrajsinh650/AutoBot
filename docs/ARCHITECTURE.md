# AutoBot v2 — Project Architecture & Separated API Structure

> **OpenCore Captcha Hold:** Automated browser submission remains paused (`REVIEW_ONLY`) while OpenCore resolves anti-bot / CAPTCHA challenges. Meanwhile, the codebase is structured cleanly into **3 separated Job-Source APIs** plus **Core Platform APIs**, ready for end-to-end orchestration once automation is re-enabled.

---

## 1. Directory Layout

```text
AutoBot/
├── main.py                         # CLI & dashboard entrypoint (--ui, --staging, --search-live)
├── config.yaml                     # Runtime search, matching, and browser configuration
├── docker-compose.yml              # Optional Qdrant vector DB & local Postgres staging
├── .env.example                    # Environment configuration guide (zero-key local defaults)
├── config/
│   ├── ats_providers.yaml          # 60 canonical ATS provider specs + auth_required flags
│   ├── discovery_policy.yaml       # Zero-spend budget & rate-limit policy
│   └── sources.yaml                # 93 dataset, API, fast-feed, and hiring-signal manifests
├── src/
│   ├── api/                        # Modular HTTP / REST API Layer
│   │   ├── __init__.py             # Registers v1 + legacy routes & exposes /api/v1/architecture
│   │   ├── shared.py               # Auth context, SSE ExecutionManager, unified resume ingestion
│   │   ├── linkedin/               # API 1: LinkedIn API (isolated from ATS & Paid APIs)
│   │   │   ├── service.py          # One-call resume -> keywords -> LinkedIn scrape -> threshold match
│   │   │   └── routes.py           # /api/v1/linkedin/*
│   │   ├── free_ats/               # API 2: Unified Free ATS API (60+ free ATS boards + free feeds)
│   │   │   ├── service.py          # Provider catalog, bounded batch sync, unified canonical query
│   │   │   └── routes.py           # /api/v1/free-ats/*
│   │   ├── paid_apis/              # API 3: Paid & Key-Gated External APIs (BudgetGuard enforced)
│   │   │   ├── service.py          # Credential catalog (0600 .env.secrets), budget guard, external sync
│   │   │   └── routes.py           # /api/v1/paid-apis/*
│   │   └── platform/               # Core Platform APIs
│   │       ├── auth.py             # /api/v1/auth/* (register, login, logout, session me)
│   │       ├── profile.py          # /api/v1/profile/* (PDF/DOCX/TXT resume upload & preferences)
│   │       ├── matching.py         # /api/v1/matching/* (deterministic scoring & batch threshold filter)
│   │       ├── applications.py     # /api/v1/applications/* (packs, portals, proofs, learned Q&A, tracker)
│   │       ├── mailbox.py          # /api/v1/mailbox (optional per-session Gmail metadata)
│   │       ├── notifications.py    # /api/v1/notifications/* (job alerts, sending disabled)
│   │       └── system.py           # /api/v1/system/* (status, SSE events, config, browser, webhooks)
│   ├── notifications/              # Optional SMTP receipts for verified submissions
│   ├── agent/                      # LangGraph state machine (search -> filter -> evaluate -> apply -> record)
│   ├── application/                # Draft preparation, autofill policy, reviewed queue, staging worker
│   ├── browser/                    # Playwright/Chromium/Obscura backends, URL resolvers, proof audit
│   ├── discovery/                  # 60+ ATS adapters, deduplicator, orchestrator, crawlers, connectors
│   ├── ingestion/                  # PDF/DOCX/DOC/TXT resume parsers, structured extraction, embeddings
│   ├── matching/                   # Deterministic Python scorer, eligibility engine, keyword expansion
│   ├── memory/                     # Qdrant vector store, FormRAG, cover letter generator
│   ├── scraping/                   # Standalone authorized HTTP scraping CLI
│   ├── storage/                    # SQLite + opt-in Postgres staging, auth, migrations, draft queue
│   ├── utils/                      # Config, LLM factory, logger, human behavior, PII redaction
│   └── web/                        # aiohttp app factory, static SPA, compatibility route shim
└── tests/                          # Offline & integration test suites
```

---

## 2. The Three Separated Job-Source APIs

### API 1 — LinkedIn API (`src/api/linkedin/`)
Dedicated solely to LinkedIn job scraping, keyword resolution, and LinkedIn tracking:
- `POST /api/v1/linkedin/scrape-with-resume` — **One-call endpoint**: accepts an uploaded resume (`PDF`, `DOCX`, `DOC`, `TXT`) or uses the stored resume/profile, extracts skills & keywords, scrapes LinkedIn independently (without mixing ATS boards), evaluates against `min_score`, and returns matched LinkedIn jobs.
- `GET /api/v1/linkedin/jobs` — List LinkedIn-sourced jobs filtered by `min_score`, `apply_type` (`easy_apply` | `external`), and search query.
- `GET /api/v1/linkedin/status` — Current LinkedIn scraper execution status.
- `POST /api/v1/linkedin/stop` — Stop active LinkedIn scrape.
- `POST /api/v1/linkedin/confirm-submission` — Record manual LinkedIn submission confirmation.

### API 2 — Unified Free ATS API (`src/api/free_ats/`)
Unifies all **60+ permanently free ATS platforms** (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Personio, Pinpoint, BambooHR, Teamtailor, Breezy, Recruitee, Rippling, etc.), keyless fast feeds, and national open-data job streams behind **one API**:
- `GET /api/v1/free-ats/providers` — List all ATS providers with active board counts, verified job counts, and `auth_required` flags.
- `GET /api/v1/free-ats/jobs` — Unified query across free ATS jobs with `provider`, `min_score` (resume fit threshold), `freshness`, `country`, `visa`, `intl`, `workplace`, and `exclude_auth_required` filters.
- `POST /api/v1/free-ats/sync` — **Bounded** batch sync (fast feeds + CC0 national streams + bounded batch of active ATS boards, preventing 100k+ concurrent socket floods).
- `GET /api/v1/free-ats/boards` / `POST /api/v1/free-ats/boards` — List or register ATS boards.
- `GET /api/v1/free-ats/health` — ATS board health and sync runs.
- `POST /api/v1/free-ats/resolve-form` — Resolve direct public ATS application URL.

### API 3 — Paid & Key-Gated External APIs (`src/api/paid_apis/`)
Isolates all **API-key-gated / paid / metered external job & search APIs** (Headcount Labs, TheirStack, Fantastic.jobs, PredictLeads, Coresignal, Brave Search, Tavily, Firecrawl, Apify, SerpAPI, Hirebase, Career Amplifier, Jobvetta, Active Vacancies, API.SH, Techmap, USAJOBS, Norway NAV):
- `GET /api/v1/paid-apis/providers` — List providers, free allowances, budget limits, and configured status.
- `POST /api/v1/paid-apis/credentials` — Save API key into mode-`0600` `.env.secrets` (never exposed in responses or logs).
- `POST /api/v1/paid-apis/credentials/{provider_id}/test` — Live read-only key verification.
- `POST /api/v1/paid-apis/sync` — Run discovery on configured paid/external APIs with `BudgetGuard` enforcement.
- `GET /api/v1/paid-apis/jobs` — Query jobs sourced from paid/external APIs.
- `GET /api/v1/paid-apis/usage` — Monthly usage & spend report.

---

## 3. Core Platform APIs (`src/api/platform/`)
- **Auth (`auth.py`):** `/api/v1/auth/register`, `/login`, `/logout`, `/me`
- **Profile & Resume (`profile.py`):** `/api/v1/profile`, `/api/v1/profile/resume` (PDF/DOCX/DOC/TXT), `/candidate`, `/preferences`
- **Matching (`matching.py`):** `/api/v1/matching/evaluate`, `/batch-evaluate` (filters jobs by user's `min_score` threshold), `/expand-keywords`
- **Applications (`applications.py`):** `/api/v1/applications/portals`, `/packs/prepare`, `/packs/approve`, `/proofs/{filename}`, `/learned-qa`, `/tracker`, `/reviewed`
- **Notifications** use in-app alerts. The status endpoint reports whether SMTP is enabled and configured. The direct diagnostic send endpoint returns 409. After committing the application, the worker can send one receipt to a matching candidate address. Mail failure leaves the submission intact.
- **System (`system.py`):** `/api/v1/architecture`, `/api/v1/system/status`, `/config`, `/events`, `/browser/health`, `/webhooks/*`


## Resume, discovery and review lifecycle

Both profile upload paths use `src/api/shared.py` to validate and store files. `src/matching/pipeline.py` saves a new active version, evidence, profile and durable search request in a single transaction. Unreadable PDFs are inactive. The dashboard requests discovery by default. Use `?discover=0` to score stored jobs only. The dedicated LinkedIn upload remains separate from the public board refresh.

The dashboard worker takes up to 20 due boards per search and fetches at most six at a time. It scores open canonical jobs and active legacy jobs without canonical links in pages of 150. The job index is scoped to a candidate and a profile revision. New profile revisions hide previous results. The saved percentage controls the portal cutoff. The scheduler handles ongoing board refreshes, and the search loop checks for changed postings every 15 minutes.

The application worker consumes `application_queue`. Both `/api/v1/applications/reviewed` and `/api/applications/reviewed` require strict login and explicit feature enablement. GET lists the candidate's tasks. POST accepts `inspect`, `approve`, `cancel`, `preview` and `automatic`. A preview returns the job and contact details and a revision bound to the résumé, generation, role and destination. Automatic approval requires explicit confirmation of that revision. Only complete contact-only forms advance automatically. Screening questions require individual review. Approval requires the review token, the exact ordered answers and a boolean confirmation for each selected posting. The worker reopens the form, checks its controls, verifies the attachment and answers and saves a pre-submission screenshot. It records the sending state before attempting the click. A worker crash during sending leads to an uncertain outcome. Verified submissions and proof references are written together.


### Verification and consent

The desktop launcher starts the website and one worker, forces strict authentication and binds only to loopback. The Chromium backend uses the configured proxy and a new context for every task without a saved session. Navigation and POST redirects are blocked before a browser can replay submitted data. The worker permits only approved provider hosts, narrowly scoped static assets, one multipart submission POST with verified field values and file hash and a separate same-origin verification step. The combined launcher can transition to `waiting_email_code` for a Greenhouse code-only POST to an approved verification path. The application API hands an eight-character code to one live worker through an in-memory future scoped to the candidate, job and single-use challenge. Optional, account-bound Gmail IMAP polling can resolve the same future. Each requires a separate successful verification response before the receipt check. Other email prompts use `waiting_email` for manual completion. Interruptions after a send, missing evidence and verification timeouts produce `uncertain`. The user checks receipts through the authenticated queue.

The mailbox API handles `GET /api/v1/mailbox` and JSON POSTs to `/connect`, `/complete`, `/check` and `/disconnect` under that prefix. Each requires the existing strict browser session for access. The server binds state and PKCE to the session and the configured origin. The static callback clears the query string and completes the exchange using the same-origin session cookie. The server checks exact scope and account ownership. OAuth arrival checks are explicit, rate limited and independent of submission state. The worker never receives this OAuth token. Never log request query strings on the callback path.

### Release check, 25 December 2026

Read-only catalog checks found 117,014 eligible destinations among 135,209 open FORM_VERIFIED records. This includes 8,277 additional Greenhouse embed links. A public Greenhouse form reached review with 14 fields. Another required manual handling of a complex list. Lever required human verification and an Ashby listing was unavailable. No real applications were submitted. The PostgreSQL draft tests ran against a temporary local cluster. SQLite remains the only backend for reviewed applications.

A loopback HTTPS test used synthetic answers and a résumé, verified one multipart POST and one code POST, and checked the permissions on both proof files. A local SMTP receiver accepted a synthetic receipt and matching attachment. Delivery to a real account, external IMAP access and provider-approved test submissions remain unverified.

A fresh pip-audit scan of 119 installed distributions still returned four distinct orjson advisories and one Pillow advisory, with no fixed versions listed.

### Previous release check, 24 December 2026

Read-only catalog testing found 108,737 eligible job URLs among 135,209 open records marked FORM_VERIFIED. Four public page inspections on Greenhouse, Lever and Ashby required manual handling. No employer submissions were attempted. Offline browser fixtures cover successful and ambiguous submissions. A public launch still needs vendor-authorized test submissions and real OAuth consent testing.

The local dependency audit was repeated after upgrading filelock to 4.7.0. It still reported four distinct advisories for orjson 3.13.0 and one for Pillow 13.0.0. The scanner reported no fixed release for them. The application does not call orjson or Pillow ImageMath directly. LangGraph and document-processing libraries depend on them transitively. Keep the release private pending review. Recheck before deployment or by 31 December 2026, whichever is earlier. Run `pip-audit` against the installed environment and rerun the tests after dependency changes.
