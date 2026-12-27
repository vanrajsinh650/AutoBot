# AutoBot Phase 9 — Completion, Live Verification & Operations Report

Generated: 2026-12-10  
Repository: `/home/vanrajsinh/Projects/AutoBot`  
Live Continuous Service: `systemd --user` (`autobot-discovery.service`) serving at `http://127.0.0.1:8000`

---

## 1. Executive Summary

Phase 9 transformed AutoBot from a sample-tested discovery prototype into a continuously operating, deduplicated, international job discovery & official ATS application-form verification engine:

| Metric | Phase 8 Baseline | Phase 9 Observed | Notes |
| --- | --- | --- | --- |
| Canonical companies | 3,444 | **110,085** | Backfilled websites, career URLs, ATS providers |
| Unique deduplicated ATS boards | 3,355 | **135,805** | Exceeds 30,000 target (`4.5x`) |
| Active polling ATS sources | 3,347 | **97,866** | Bounded batch scheduler (`batch_limit=8`, `30s` cycle) |
| Verified open canonical jobs | 46,726 | **68,694** (and growing live) | Strict `FORM_VERIFIED` / `FORM_EMBEDDED` only |
| Verified application forms (`application_forms`) | ~46,700 | **68,721** | Direct or embedded official ATS destinations |
| Live operational ATS adapters | 16 / 25 | **23 / 25** returning real live jobs | Workday HTTP 429 WAF challenge; Recruit CRM needs live tenant seed |
| 320-record live application-form audit | 25 sampled | **320 sampled (308 reachable, 301 passed = 97.73%)** | 3 closed/expired + 4 reclassified & fixed in DB |
| Regression & live Playwright UI tests | 423 passed, 5 skipped | **429 passed, 4 skipped, 0 failed** | `test_browser_ui_live.py` PASSED live; 4 Postgres tests skipped (`docker`/`psql` absent) |
| Paid API expenditure | $0.00 | **$0.00** | Zero-spend hard budget enforced |

---

## 2. Operational ATS Adapters (25 Registered Types)

Seven of the nine remaining enterprise/regional ATS adapters were repaired with genuine provider-specific endpoints/parsers and live-verified against active employer boards:

| Provider (`SourceType`) | Status | Live Endpoint / Extraction Mechanism | Live Verification Count (Sample Probe) |
| --- | --- | --- | --- |
| Greenhouse | Operational | `boards-api.greenhouse.io/v1/boards/{slug}/jobs` | Live (67,893 obs) |
| Ashby | Operational | `api.ashbyhq.com/posting-api/job-board/{slug}` | Live (348 obs) |
| Lever | Operational | `api.lever.co/v0/postings/{slug}?mode=json` | Live (15 obs) |
| Workable | Operational | `apply.workable.com/api/v3/accounts/{slug}/jobs` | Live (45 obs) |
| SmartRecruiters | Operational | `api.smartrecruiters.com/v1/companies/{slug}/postings` | Live (44 obs) |
| Recruitee | Operational | `{slug}.recruitee.com/api/offers/` | Live (48 obs) |
| Pinpoint | Operational | `{slug}.pinpointhq.com/postings.json` | Live (17 obs) |
| Personio | Operational | `{slug}.jobs.personio.{com,de}/xml` | Live (10 obs) |
| Teamtailor | Operational | `{slug}.teamtailor.com/jobs.rss` | Live (59 obs) |
| BambooHR | Operational | `{slug}.bamboohr.com/careers/list` | Live (17 obs) |
| Breezy HR | Operational | `{slug}.breezy.hr/json` | Live (76 obs) |
| Rippling | Operational | `ats.rippling.com/{slug}/jobs` HTML/JSON-LD | Live (19 obs) |
| iCIMS | Operational | `careers-{slug}.icims.com/jobs/search` | Live (49 obs) |
| Jobvite | Operational | `jobs.jobvite.com/{slug}/jobs` | Live (17 obs) |
| JazzHR | Operational | `{slug}.applytojob.com/apply` | Live (22 obs) |
| Custom Employer Websites | Operational | Schema.org `JobPosting` JSON-LD / Microdata + `<form>` detection | Live (1 obs) |
| **Oracle Recruiting** *(Phase 9 fixed)* | **Operational (Live)** | `/hcmRestApi/resources/latest/recruitingCEJobRequisitions?...expand=requisitionList.secondaryLocations&finder=findReqs;siteNumber=...` | **6–103 live jobs** (98 obs, `PostedDate` + country parsed) |
| **ADP Recruiting** *(Phase 9 fixed)* | **Operational (Live)** | `/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions?cid=...&ccId=...&$top=50` | **11–16 live jobs** (16 obs, `postDate` + `clientRequisitionID`) |
| **UKG (`ultipro.com`)** *(Phase 9 fixed)* | **Operational (Live)** | `POST /{company}/JobBoard/{boardId}/JobBoardView/LoadSearchResults` | **10–113 live jobs** (107 obs, `PostedDate` + `RequisitionNumber`) |
| **Zoho Recruit** *(Phase 9 fixed)* | **Operational (Live)** | Native XML RSS `/jobs/Careers/rss` (`pubDate`, `/Careers/{id}`) | **4–7 live jobs** (7 obs) |
| **SAP SuccessFactors** *(Phase 9 fixed)* | **Operational (Live)** | `*.jobs2web.com/sitemap.xml` (`/job/.../{id}/`) + Schema.org HTML | **60 live jobs** on `ace1950.jobs2web.com` |
| **Taleo** *(Phase 9 fixed)* | **Operational (Live)** | `viewRequisition` title paired by `rid=` with direct `applyRequisition` link | **10 live jobs** on `lde.tbe.taleo.net` |
| **Dayforce** *(Phase 9 fixed)* | **Operational (Live)** | Static `__NEXT_DATA__` / Schema.org + read-only Chromium fallback for public `CANDIDATEPORTAL` cards (`/jobs/{id}`) | **16–52 live jobs** (47 obs) |
| **Workday** | Fixture + WAF-limited | `wday/cxs/{tenant}/{site}/jobs` + relative `postedOn` parser (`Posted Today` / `Posted N Days Ago`, never inventing `30+ Days Ago`) | Live probes from host IP returned HTTP 429 `"Security Check Enable JavaScript and cookies to continue"` (respected backoff; not bypassed) |
| **Recruit CRM** | Fixture / Pattern-ready | `{slug}.recruitcrm.io/jobs` & `app.recruitcrm.io/jobs/{slug}` Schema.org/DOM | No verified active public slug in StoreSignal/Latmay datasets |

---

## 3. Full Checkpointed Dataset & Free Source Imports

Executed via `src/discovery/sources/bulk_importer.py` and `scripts/import_all_datasets.py` using O(1) streaming CSV/JSON reads, 5,000-row batched transactions, board-level deduplication before crawl scheduling, and `ingestion_checkpoints`:

| Source ID | Total Processed | New Boards Imported | Companies Created | Duplicates Prevented | Rejected | Status |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `storesignal` (HuggingFace CSV) | 31,685 | 30,117 | 29,781 | 1,568 | 0 | `ok` (Full dataset exhausted) |
| `latmay` (HuggingFace CSV) | 185,021 | 98,597 | 66,200 | 86,424 | 0 | `ok` (Full dataset exhausted) |
| `open_ats_feed` (GitHub) | 18,164 | 1,721 | 3,059 | 16,443 | 0 | `ok` (Full dataset exhausted) |
| `company_dataset` (`pa-nuzz` CSV) | 15,088 | 1,145 | 4,460 | 13,943 | 0 | `ok` (Full dataset exhausted) |
| `lastround_ats` (GitHub) | 9,935 | 123 | 1,978 | 9,812 | 0 | `ok` (Full dataset exhausted) |
| `openapply` (GitHub) | 8,080 | 226 | 372 | 7,854 | 0 | `ok` (Full dataset exhausted) |
| `ats_scrapers` (GitHub CSVs) | 7,348 | 0 | 309 | 7,348 | 0 | `ok` (All valid boards deduplicated) |
| `ycombinator` (`api.ycombinator.com`) | 374 | 374 | 322 | 0 | 0 | `ok` (Hiring companies imported) |
| `open_jobs_data` (GitHub) | 368 | 0 | 0 | 368 | 0 | `ok` (All covered) |
| `github_hiring` (GitHub raw) | 136 | 132 | 128 | 4 | 0 | `ok` |
| `job_boards_gh` (`mherzog4`) | 60 | 0 | 0 | 60 | 0 | `ok` |
| `hacker_news` (`whoishiring.json`, HTML-unescaped) | 60 | 4 | 4 | 56 | 0 | `ok` |
| `common_crawl` (`CC-MAIN-2026-47-index`) | 29 | 0 | 0 | 29 | 0 | `ok` (Live sample verified) |
| `careerscout` (seeded domains) | 7 | 4 | 3 | 3 | 0 | `ok` |
| `jobscrapper` (seeded domains) | 5 | 4 | 3 | 1 | 0 | `ok` |
| `freehire_compat` | 0 | 0 | 0 | 0 | 0 | Code-reference/harvest YAML only (no free commercial API) |
| `web_data_commons` | 0 | 0 | 0 | 0 | 0 | Upstream `webdatacommons.org:443` refused TCP (`Errno 111`) |
| `reddit_hiring` | 0 | 0 | 0 | 0 | 0 | Upstream Reddit anonymous endpoints returned HTTP 403/429 |
| `ncs_india` | 0 | 0 | 0 | 0 | 0 | Requires interactive portal JS/session |

---

## 4. Application-Form Accuracy Audit (320 Random Samples)

Audited via `scripts/audit_verified_forms.py` (`logs/phase9_form_audit_300.json`) across 16 active providers without submitting any form or entering candidate data:

- **Total sampled:** `320`
- **Reachable & evaluated:** `308` (12 transient Oracle connection timeouts preserved safely without false expiration)
- **Passed live verification (`verified_pass`):** `301 / 308` (**97.73%** initial reachable pass rate)
- **Defects detected and repaired in DB:**
  - `3` expired/closed postings (`ashby`, `jazzhr`, `recruitee`) -> marked `job_status = 'CLOSED'`, `application_status = 'EXPIRED'`, `closed_at` recorded.
  - `3` unresolved pages lacking verifiable form (`zoho_recruit`: 2, `greenhouse`: 1) -> reclassified to `JOB_PAGE_ONLY`.
  - `1` invalid URL (`greenhouse`) -> reclassified to `UNVERIFIED`.
- **100% pass rates observed in provider samples:** Workable (20/20), SmartRecruiters (20/20), Breezy (20/20), Teamtailor (20/20), Rippling (19/19), Jobvite (17/17), BambooHR (17/17), Lever (15/15), Personio (10/10), Custom Website (1/1).

---

## 5. Freshness, International Discovery, Credentials & Alerts

1. **Real-Time Freshness Engine (`src/discovery/verification/freshness_intl.py` + `migrations.py`):**
   - Stores `posted_at`, `first_seen_at`, `last_seen_at`, `last_verified_at`, `expires_at`, and `closed_at` independently on `canonical_jobs`.
   - Unknown publication dates stay `""` (rendered as `"Posting date unknown"` in the UI); existing `posted_at` and `first_seen_at` are never overwritten on re-sync.
   - `query_canonical_jobs` defaults to **7 days (`168h`)**, hides vacancies confirmed older than **30 days** unless `Archive`/`include_older_than_30d=1` is selected, and supports `1h`, `6h`, `24h`, `3d`, `7d`, `14d`, `30d`, and `All`.
   - Live freshness metrics observed on `http://127.0.0.1:8000`: `posted_1h: 5`, `posted_24h: 299`, `posted_7d: 65,717`.
2. **Global & International Coverage:**
   - Top verified countries in live DB: United States (`38,781`), United Kingdom (`4,392`), India (`1,615`), Germany (`1,315`), Brazil (`1,088`), Canada (`896`), Singapore (`857`), South Korea (`719`), Netherlands (`607`), Japan (`588`), Australia (`516`), plus Unspecified (`14,368`).
   - Strict eligibility guard: remote work alone keeps `visa_sponsorship` and `international_eligible` as `unknown`; explicit evidence snippets are required and stored in `eligibility_evidence`.
3. **Secure External API Credential Dashboard (`src/discovery/sources/external_apis/credentials.py`):**
   - Covers `Headcount Labs` (100k/mo free), `TheirStack` (350/mo free), `USAJOBS`, `Brave Search`, `Tavily`, `Firecrawl`, `Fantastic.jobs`, `PredictLeads`, `Coresignal`, `Apify`.
   - Credentials are written to `.env.secrets` with POSIX permissions `0600` and loaded via `load_secure_env()`; `/api/discovery/credentials` exposes only boolean configured status, `••••XXXX` hints, signup/docs URLs, quotas, and connection test results.
4. **Deduplicated Job Alerts (`src/discovery/alerts.py`):**
   - Evaluates active alerts on verified fresh canonical jobs and enforces `UNIQUE(alert_id, canonical_job_id)` in `alert_notifications` so zero duplicate notifications are emitted.
5. **Resume Match Cache (`resume_match_cache`):**
   - `get_apply_portals` caches alignment decisions & fit scores keyed by `(user_id, job_key, resume_hash, content_hash)` in SQLite, automatically invalidating on resume/preference or job description edits (speeding up 38k–65k portal evaluation from `29.0s` cold to `5.5s` warm).

---

## 6. Live Benchmark, Frontend Checks & Test Results

- **Live API Latency (`http://127.0.0.1:8000`, `110k+` companies, `135k+` boards, `68k+` verified jobs):**
  - `GET /api/status`: `16.6 ms`
  - `GET /api/discovery/alerts`: `2.6 ms`
  - `GET /api/discovery/scheduler/status`: `16.6 ms`
  - `GET /api/discovery/manifest`: `33.7 ms`
  - `GET /api/discovery/jobs`: `5.8 ms`
  - `GET /api/discovery/canonical-jobs?freshness=all&country=Germany&limit=5`: `232.9 ms`
  - `GET /api/discovery/credentials`: `531.3 ms`
  - `GET /api/discovery/canonical-jobs?freshness=7d&limit=5`: `766.1 ms`
  - `GET /api/discovery/sources/health`: `2,645.4 ms` (bounded top-100 index-range scan via `asyncio.to_thread`, eliminating the prior event-loop N+1 freeze)
- **Frontend Audit & Syntax Checks:**
  - `impeccable detect src/web/static/index.html`: exit `0` (`0` anti-patterns)
  - `node --check src/web/static/app.js`: exit `0`
  - `git diff --check`: exit `0`
- **Full Test Suite (`.venv/bin/python -m pytest -rs --tb=short`):**
  - **`429 passed, 4 skipped, 0 failed`** in `202.18s`.
  - Includes `tests/test_phase9_features.py` (6/6 passed), `tests/test_universal_discovery.py` (13/13 passed), and `tests/test_browser_ui_live.py` (1/1 passed against the running `systemd` service).
  - The 4 skipped tests (`tests/test_staging_live_postgres.py`) require Docker/PostgreSQL on `127.0.0.1:55432`, which are not installed on this host (`docker: None`, `psql: None`).

---

## 7. Continuous Operations (`systemd --user`) & Remaining Limitations

AutoBot runs continuously in the background via `~/.config/systemd/user/autobot-discovery.service` (installed from `deploy/autobot-discovery.service`) with stale-task recovery (`recover_stale_tasks()`), distributed leases, per-provider failure circuit breakers, and graceful shutdown.

### Operations Commands

```bash
# Status & live logs
systemctl --user status autobot-discovery.service
journalctl --user -u autobot-discovery.service -f

# Start / stop / restart
systemctl --user start autobot-discovery.service
systemctl --user stop autobot-discovery.service
systemctl --user restart autobot-discovery.service
```

### Remaining Limitations

1. **API keys for external aggregators/search APIs (`Headcount Labs`, `TheirStack`, `USAJOBS`, `Brave Search`, `Tavily`, `Firecrawl`, `Apify`, etc.):** Ready in the secure credentials UI and manifest, awaiting user-supplied free-tier keys in the dashboard (`Job Discovery -> External API credentials`).
2. **Workday & Reddit rate-limiting / WAF:** Workday currently returns HTTP 429 JS/cookie challenges from this host IP; Reddit anonymous feeds return HTTP 403/429. AutoBot logs and backs off without bypassing anti-bot controls.
3. **Host sleep / PostgreSQL staging:** Discovery runs continuously while the Linux host is awake; staging Postgres tests remain skipped until Postgres/Docker is provisioned.
