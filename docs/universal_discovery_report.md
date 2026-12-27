# AutoBot Universal ATS Discovery & Direct Application Engine — Integration & Verification Report

## 1. Architecture Summary

AutoBot now runs an ATS-first discovery and direct application-form resolution pipeline (`src/discovery/`) alongside all existing matching, application-pack, LinkedIn, and Mission Control dashboard features:

- **Unified Connector Pipeline (`src/discovery/sources/`, `src/discovery/orchestrator.py`)**: All datasets, open-source discovery tools, external APIs, and hiring signals emit `BoardCandidate` / `DiscoveryCandidate` objects routed through `DiscoveryOrchestrator`. No connector writes directly to `canonical_jobs`.
- **5-Level Identity & Deduplication Engine (`src/discovery/identity/`)**: Resolves companies (`companies`, `company_aliases`), ATS boards (`ats_boards`, `board_aliases`), URL normalization (`url_normalizer.py` strips `utm_*`/tracking params while preserving `gh_jid`/`jobId`/`requisitionId`), native ATS + requisition IDs (`job_identities`, `job_aliases`), and reversible merges (`job_merge_history`). Never auto-merges jobs with distinct requisition IDs or identical titles lacking authoritative equivalence.
- **Direct Application-Form Resolver (`src/discovery/applications/`, `src/discovery/verification/`)**: Resolves redirects with per-hop SSRF checks, distinguishes all 10 verification states (`FORM_VERIFIED`, `FORM_EMBEDDED`, `AUTH_REQUIRED`, `SESSION_REQUIRED`, `JOB_PAGE_ONLY`, `BOARD_ONLY`, `EXPIRED`, `BLOCKED`, `UNVERIFIED`, `EMAIL_ONLY`), rejects generic `/careers` homepages (`BOARD_ONLY`), rejects third-party aggregators (`allow_aggregator_apply: false`), rejects mismatched job IDs, and never submits applications during verification.

---

## 2. Database Migration Report (`src/storage/migrations.py`)

All 18 existing SQLite tables and user records are preserved. Added 15 canonical discovery tables idempotently:

| Table | Purpose | Database Constraints |
| :--- | :--- | :--- |
| `companies` | Canonical employer records | `UNIQUE(normalized_name, primary_domain)` |
| `company_aliases` | Normalized employer name/domain aliases | `UNIQUE(alias_name, alias_domain)` |
| `ats_boards` | Unique verified ATS boards | `UNIQUE(provider, tenant_key, career_site_key)` |
| `board_aliases` | Alternate board URLs | `UNIQUE(alias_url)` |
| `canonical_jobs` | Canonical vacancy & verified form state | Indexed on `(application_status, job_status)` and `(company_id, title)` |
| `job_identities` | Native ATS & requisition IDs | `UNIQUE(identity_namespace, identity_value)` |
| `job_aliases` | Normalized posting & apply URLs | `UNIQUE(normalized_url)` |
| `application_forms` | Verified official application targets | `UNIQUE(job_id, normalized_form_url)` |
| `canonical_job_sources` | Cross-source vacancy observations | `UNIQUE(source_id, source_record_id)` |
| `discovery_candidates` | Incoming unverified candidates & signals | `UNIQUE(source_id, source_record_id)` |
| `verification_history` | Audit trail of status transitions | — |
| `crawl_tasks` | Persistent discovery/crawl queue | `UNIQUE(task_type, target_key)` |
| `source_registry` | Synced manifest of all discovery sources | `PRIMARY KEY(source_id)` |
| `source_usage` | Monthly API credit & spend tracking | `UNIQUE(source_id, period_ym)` |
| `job_merge_history` | Fuzzy candidate quarantine & reversible merges | — |

---

## 3. ATS Support Matrix (25 Providers: 24 ATS + Custom Websites)

| Provider | Adapter Class | Endpoint / Strategy | Auth Note | Verification Mode |
| :--- | :--- | :--- | :--- | :--- |
| Greenhouse | `GreenhouseAdapter` | `boards-api.greenhouse.io` JSON API | None | Fixture + existing suite |
| Lever | `LeverAdapter` | `api.lever.co/v0/postings` JSON API | None | Fixture + existing suite |
| Ashby | `AshbyAdapter` | `api.ashbyhq.com/posting-api/job-board` | None | Fixture + existing suite |
| SmartRecruiters | `SmartRecruitersAdapter` | `api.smartrecruiters.com/v1/companies/{slug}/postings` | None | Fixture verified |
| Pinpoint | `PinpointAdapter` | `https://{slug}.pinpointhq.com/postings.json` | None | Fixture verified |
| Personio | `PersonioAdapter` | `https://{slug}.jobs.personio.de/xml?language=en` | None | Fixture verified |
| Teamtailor | `TeamtailorAdapter` | `https://{slug}.teamtailor.com/jobs.rss` | None | Fixture verified |
| BambooHR | `BambooHRAdapter` | `https://{slug}.bamboohr.com/careers/list` | None | Fixture verified |
| Workday | `WorkdayAdapter` | `wday/cxs/{tenant}/{site}/jobs` | `AUTH_REQUIRED` labelled | Fixture verified |
| Workable | `WorkableAdapter` | `apply.workable.com/api/v1/widget/accounts/{slug}` | None | Fixture verified |
| Recruitee | `RecruiteeAdapter` | `https://{slug}.recruitee.com/api/offers/` | None | Fixture verified |
| Rippling | `RipplingAdapter` | `ats.rippling.com/{slug}/jobs` (JSON-LD / `__NEXT_DATA__` / links) | None | Fixture verified |
| Breezy HR | `BreezyAdapter` | `https://{slug}.breezy.hr/json` | None | Fixture verified |
| iCIMS | `ICIMSAdapter` | Portal HTML + `schema.org/JobPosting` | `AUTH_REQUIRED` labelled | Registry + parser wired |
| Oracle Recruiting | `OracleRecruitingAdapter` | `recruitingCEJobRequisitions` JSON / HTML | `AUTH_REQUIRED` labelled | Fixture verified |
| SAP SuccessFactors | `SAPSuccessFactorsAdapter` | Portal HTML + `schema.org/JobPosting` | `AUTH_REQUIRED` labelled | Registry + parser wired |
| Taleo | `TaleoAdapter` | Career section HTML + `schema.org/JobPosting` | `AUTH_REQUIRED` labelled | Registry + parser wired |
| Jobvite | `JobviteAdapter` | `jobs.jobvite.com/{slug}/jobs` | None | Registry + parser wired |
| JazzHR | `JazzHRAdapter` | `https://{slug}.applytojob.com/apply` | None | Registry + parser wired |
| UKG | `UKGAdapter` | `recruiting.ultipro.com/{slug}` | `AUTH_REQUIRED` labelled | Registry + parser wired |
| Dayforce | `DayforceAdapter` | `jobs.dayforcehcm.com/en-US/{slug}` | `AUTH_REQUIRED` labelled | Registry + parser wired |
| ADP Recruiting | `ADPRecruitingAdapter` | `job-requisitions` JSON / HTML | `AUTH_REQUIRED` labelled | Fixture verified |
| Zoho Recruit | `ZohoRecruitAdapter` | `https://{slug}.zohorecruit.com/jobs/Careers` | None | Registry + parser wired |
| Recruit CRM | `RecruitCRMAdapter` | `https://app.recruitcrm.io/jobs/{slug}` | None | Registry + parser wired |
| Custom Employer Site | `CustomSiteAdapter` | `schema.org/JobPosting` JSON-LD, Microdata, career anchors | None | Fixture verified |

---

## 4. Source-by-Source Manifest Status (`config/sources.yaml`)

- **Open Datasets & Discovery (`src/discovery/sources/datasets/`)**:
  - `storesignal` (CC-BY-4.0), `latmay`, `lastround_ats`, `job_boards_gh`, `openapply`, `company_dataset`, `open_jobs_data`, `careerscout` (MIT), `ats_scrapers`, `jobscrapper`, `common_crawl`, `open_ats_feed`, `web_data_commons`: Implemented & manifest-synced; verified with offline fixtures.
  - `freehire_compat`: Uses self-hosted compatible catalog logic only; hosted `freehire.me` API disabled for commercial aggregation.
  - `axmaier_ats_jobs`, `stillopen`: Explicitly recorded in `config/sources.yaml` as `availability: pending_verification` (handled by `PendingVerificationConnector` rather than installing unverified repositories).
- **External Paid/Metered APIs (`src/discovery/sources/external_apis/`)**:
  - `headcount_labs` (100k free/mo, ODbL attribution), `theirstack` (350 free/mo), `fantastic_jobs`, `predictleads`, `coresignal`, `brave_search`, `tavily`, `firecrawl`, `apify`, `career_sites_for_jobspy` (metered Apify actor): All gated by `BudgetGuard` with `monthly_paid_limit_usd: 0.0` and `allow_paid_requests: false` in `config/discovery_policy.yaml`. Pause safely (`skipped_credentials` / `skipped_budget`) when credentials are unset or free allowance is exhausted.
- **Hiring Signals & Public Portals (`src/discovery/sources/hiring_signals/`)**:
  - `hacker_news`, `ycombinator`, `github_hiring`, `reddit_hiring`, `ncs_india`, `university_portals`, `vc_portfolios`, `company_blogs`, `portal_links` (LinkedIn/Indeed/Glassdoor/Google Jobs/Naukri/JobSpy external links), `usajobs` (credential-gated). General hiring announcements (`signal_kind="hiring_announcement"`) are queued in `crawl_tasks` rather than published directly as verified vacancies.

---

## 5. Verification Results & Known Limitations

- **Full AutoBot `pytest` Suite (`python -m pytest -rs --tb=short`)**: **423 passed, 4 skipped** in 187.96s (with live dashboard running at `http://127.0.0.1:8000`, so `tests/test_browser_ui_live.py` executed and passed).
  - The 4 skips are in `tests/test_staging_live_postgres.py` requiring Docker staging Postgres at `127.0.0.1:55432` (`docker` and `psql` are not installed on this host).
- **Live Integration & Verification Report**: See [live_verification_report.md](file:///home/vanrajsinh/Projects/AutoBot/docs/live_verification_report.md) for observed live dataset counts (`3,444` unique companies, `3,355` unique ATS boards, `46,726` verified jobs, `46,727` verified forms, `132` cross-source job duplicates prevented, `\$0.00` spend), per-ATS live test results across 16 active live providers, and fixes applied from live HTTP checks.
- **Universal Discovery Acceptance Suite (`tests/test_universal_discovery.py`)**: **13/13 passed** covering all 16 acceptance criteria (10-source canonical job merge, 100× board dedup, concurrent ingestion, URL normalization, requisition separation, mismatched job ID rejection, expired-job hiding, generic homepage `BOARD_ONLY` rejection, LinkedIn redirect extraction, embedded form detection, Workday `AUTH_REQUIRED` labeling, API credit pause without spend, transient HTTP 429/403/503 safety, SSRF blocking, dataset re-import idempotency, zero `POST` submissions during verification, all 25 ATS types, reversible merges, and new dashboard API routes).
- **Frontend Checks**: `impeccable detect src/web/static/index.html` passed with **0 anti-patterns, 0 advisories**; `node --check src/web/static/app.js` and `git diff --check` passed.
- **Known Limitations**:
  - Credential-gated external APIs (`Headcount Labs`, `TheirStack`, `USAJOBS`, `Fantastic.jobs`, `PredictLeads`, `Coresignal`, `Brave Search`, `Tavily`, `Firecrawl`, `Apify`) remain paused (`skipped_credentials`) until API keys are configured in `.env`.
  - Workday (`myworkdayjobs.com`) returned HTTP 429 rate-limits from this host IP during live probing; `SAP SuccessFactors` and `Recruit CRM` had no discovered boards in the 500-row sample slice.
  - `rapidfuzz`, `extruct`, and `selectolax` are not installed in `.venv`; deterministic similarity uses stdlib `difflib.SequenceMatcher` + token Jaccard (`text_shingle_similarity`) and structured data extraction uses `BeautifulSoup` + `json` (`extract_schema_org_job_postings`).

---

## 6. Running AutoBot

```bash
# 1. Start local Mission Control dashboard (SQLite mode, zero paid API spend by default)
.venv/bin/python main.py --ui --port 8000

# 2. Optional: configure external API keys in .env and adjust budget in config/discovery_policy.yaml
# 3. Run acceptance & regression tests
.venv/bin/python -m pytest -q tests/test_universal_discovery.py tests/test_new_ats_adapters.py
```
