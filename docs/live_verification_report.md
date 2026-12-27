# AutoBot Phase 8 — Live Verification & Production Readiness Report

**Verified Date:** 2026-12-09  
**Dashboard URL:** `http://127.0.0.1:8000` (running continuously with background `DiscoveryScheduler`)  
**Total Paid API Spend:** `$0.00` (`allow_paid_requests: false`, `monthly_paid_limit_usd: 0.0`)

---

## 1. Live Database & Scheduler Snapshot (Observed on `http://127.0.0.1:8000`)

| Metric | Observed Value |
| :--- | :--- |
| **Unique companies** | **3,444** |
| **Unique ATS boards** | **3,355** |
| **Verified active jobs (strict ATS mode)** | **46,726** |
| **Verified application forms** | **46,727** |
| **Total cross-source observations** | **46,925** |
| **Cross-source job duplicates prevented** | **132** (134 cross-source sightings tested) |
| **Duplicate boards skipped across datasets** | **1,027+** |
| **Unresolved / non-strict destinations** | **67** |
| **Closed / expired vacancies detected** | **1** |
| **Scheduler cycles completed** | **26** (`147` queued board syncs completed, `3,200` queued) |
| **Benchmark run peak memory / time** | `555.32 MB` RSS / `609.91s` (Stage 3 benchmark script) |

---

## 2. Dataset & Discovery Source Audit (Every Source Accounted For)

| Source | Status | Live Observed Result | Notes / Attribution |
| :--- | :--- | :--- | :--- |
| `storesignal` | **Live-tested** | 500 raw boards -> 500 created | HuggingFace `storesignalhq/ats-job-boards` (`ats`, `slug`, `company_name`, `board_url`, `api_url`), CC-BY-4.0 |
| `latmay` | **Live-tested** | 500 raw URLs -> 498 boards created | HuggingFace `latmay/ats-career-page-urls` (`canonical_url`, `ats_platform`) |
| `lastround_ats` | **Live-tested** | 500 raw CSV rows -> 500 boards created | GitHub `lastroundai-ats-company-directory-2026-08.csv` (`ats_vendor`, `company_name`, `board_slug`) |
| `job_boards_gh` | **Live-tested** | 60 seed boards -> 41 new (19 deduped) | GitHub `mherzog4/job-boards/boards.seed.json` (MIT) |
| `openapply` | **Live-tested** | 500 slugs -> 474 new (26 deduped) | GitHub `edwarddgao/openapply/slugs/cc_*_FINAL.txt` |
| `open_jobs_data` | **Live-tested** | 368 companies -> 261 new (107 deduped) | GitHub `ConorsCode/open-jobs-data/companies.json` (MIT) |
| `ats_scrapers` | **Live-tested** | 1,150 CSV rows -> 998 new (152 deduped) | GitHub `kalil0321/ats-scrapers/ats-companies/*.csv` (MIT, 23 ATS files mapped) |
| `open_ats_feed` | **Live-tested** | 500 rows -> 77 new (423 deduped) | GitHub `veresk06/open-ats-feed/docs/data/all.csv` (MIT) |
| `careerscout` | **Live-tested** | 3 domains -> 2 boards discovered | Live domain discovery on `figma.com`, `notion.so`, `linear.app` |
| `hacker_news` | **Implemented & live-checked** | Dynamic `whoishiring` thread lookup | Latest `submitted[0]` thread `50716606` had 0 child comments at check time; parser verified in fixture tests |
| `common_crawl` | **Implemented & live-checked** | Polite CDX query timed out / 0 rows | Rate-limited public CDX endpoint; CDX parser verified in fixture tests |
| `company_dataset` | **Implemented, fixture-tested** | — | Repo uses pipeline Python scripts (`pa-nuzz/company-dataset`) rather than a single static CSV |
| `freehire_compat` | **Implemented, license-gated** | Self-hosted catalog only | Hosted `freehire.me` API disabled for commercial aggregation per license rule |
| `jobscrapper` | **Implemented, fixture-tested** | — | Shares `CareerScoutConnector` HTML career-link detector |
| `web_data_commons` | **Implemented, fixture-tested** | — | `schema.org/JobPosting` N-Quads/JSON index parser |
| `axmaier_ats_jobs`, `stillopen` | **Pending verification** | Explicit `pending_verification` | Kept disabled in `config/sources.yaml`; not installed without upstream repo verification |
| `headcount_labs`, `theirstack`, `fantastic_jobs`, `predictleads`, `coresignal`, `brave_search`, `tavily`, `firecrawl`, `apify`, `career_sites_for_jobspy`, `usajobs` | **Credential-gated (`$0` default)** | Paused safely (`skipped_credentials`) | Requires API key env var (`HEADCOUNT_LABS_API_KEY`, `THEIRSTACK_API_KEY`, `USAJOBS_API_KEY`, etc.) |
| `ycombinator`, `github_hiring`, `reddit_hiring`, `ncs_india`, `university_portals`, `vc_portfolios`, `company_blogs`, `portal_links` | **Implemented, fixture-tested** | — | Hiring signals queued in `crawl_tasks` rather than published unverified |

---

## 3. Live ATS Adapter Test Results (25 Registered Types)

| ATS Platform | Stage 3 Script + Scheduler Live Result | Sample Verified Form Status (Live HTTP 200) |
| :--- | :--- | :--- |
| **Greenhouse** | **46,046 observations** (3/5 Stage 3 boards + continuous scheduler) | `FORM_EMBEDDED` (`job-boards.greenhouse.io/netlify/jobs/8861222002`, `circleci.com/careers/jobs/.../?gh_jid=...`) |
| **Ashby** | **348 observations** (3/5 Stage 3 boards + scheduler) | `FORM_VERIFIED` (`jobs.ashbyhq.com/astrocade/...`) |
| **Breezy HR** | **76 jobs** (5/5 boards) | Active public JSON feed (`3brasseurs.breezy.hr`) |
| **Teamtailor** | **59 jobs** (5/5 boards) | `FORM_VERIFIED` / `FORM_EMBEDDED` (`2lcollection.teamtailor.com/jobs/...`) |
| **iCIMS** | **49 jobs** (3/5 boards) | Portal URLs extracted (`jobs-alpa.icims.com/jobs/1785/...`) |
| **Recruitee** | **48 jobs** (5/5 boards) | Active `/o/.../c/new` apply forms (`abriogmbh.recruitee.com`) |
| **SmartRecruiters** | **33 jobs** (4/5 boards) | `FORM_VERIFIED` (`jobs.smartrecruiters.com/adkerrecruit/...`) |
| **JazzHR** | **22 jobs** (5/5 boards) | Embedded `/apply/{id}` forms (`abeamconsultingsingapore.applytojob.com`) |
| **Rippling** | **19 jobs** (3/5 boards) | Active `/jobs/{uuid}` postings (`ats.rippling.com/albert-invent-corp/jobs/...`) |
| **BambooHR** | **17 jobs** (4/5 boards) | `FORM_VERIFIED` (`3cat.bamboohr.com/careers/25`) |
| **Jobvite** | **17 jobs** (4/5 boards) | Active `/job/{id}` postings (`jobs.jobvite.com/alivecor/job/...`) |
| **Pinpoint** | **17 jobs** (5/5 boards) | `FORM_VERIFIED` (`adaptix.pinpointhq.com/en/postings/.../applications/new`) |
| **Lever** | **15 observations** (2/5 Stage 3 boards + scheduler) | `FORM_VERIFIED` (`jobs.lever.co/acord/.../apply`) |
| **Workable** | **14 jobs** (via v3 POST API `/api/v3/accounts/{slug}/jobs`) | Active JSON postings |
| **Personio** | **10 jobs** (2/5 boards) | `FORM_VERIFIED` (`55birchstreet.jobs.personio.de/job/1639658/apply`) |
| **Custom Website** | **1+ job** (`recrutement.numbr.co` in Stage 2: 9 jobs; `custom_website` Stage 3: 1 job) | `schema.org/JobPosting` & anchor extraction |
| **Workday** | `0` live jobs in Stage 3 (HTTP 429 rate-limit / 400 from host IP) | Endpoint + `{tenant}/{site}` + `AUTH_REQUIRED` verified via fixtures |
| **Oracle Recruiting, Taleo, UKG, Dayforce, ADP Recruiting, Zoho Recruit** | `0` live jobs in Stage 3 (302/404/SPA or timeout on sampled boards) | Oracle & ADP JSON parsers verified via fixtures |
| **SAP SuccessFactors, Recruit CRM** | `0` boards sampled (`no_discovered_boards` in 500-row slice) | Registered + HTML/`JobPosting` parser wired |

---

## 4. Bugs Found & Fixed During Live Testing

1. **Latmay schema mismatch:** Live HF dataset uses `canonical_url` and `ats_platform`, not `url`/`career_url` — updated `LatmayConnector`.
2. **LastRound & Job-Boards & OpenApply & ats-scrapers real schemas:** Updated `catalog.py` to parse `ats_vendor/board_slug`, `dict[provider, list[slug]]`, newline `.txt` slugs, and `name,slug,url` CSVs across 23 ATS files.
3. **Workday `{tenant}/{site}` & Workable v3 POST API:** Updated `WorkdayAdapter` to accept `{tenant}/{site}` slugs and `WorkableAdapter` to use `POST /api/v3/accounts/{board}/jobs` (`results[]`) with v1 widget fallback.
4. **Form verification false-negatives/positives fixed from live HTTP responses:**
   - Ignored CDN `.js` bundles in `form_detector.py` (`c.smartrecruiters.com/sr-jobad/.../jobad.all.nodot.min.js`) and kept `page_url` for `<script>` embed widgets.
   - Allowed Pinpoint `/postings/{uuid}/applications/new` (including custom domains like `careers.afcb.co.uk`) when `ats_job_id` is Pinpoint's numeric ID.
   - Distinguished legitimate `<form>`/ATS-page anti-spam `hCaptcha`/`Turnstile` on HTTP 200 (Lever, Recruitee) from actual Cloudflare interstitial blocks.
   - Allowed `?gh_jid=` custom-domain Greenhouse URLs (`circleci.com/careers/jobs/.../?gh_jid=...`) instead of rejecting `/careers` path as `BOARD_ONLY`.
5. **SQLite WAL, `aiohttp` event-loop unblocking, and 50× matcher speedup:**
   - Enabled `PRAGMA journal_mode = WAL` + `busy_timeout = 15000` in `src/storage/db.py`.
   - Offloaded `persist_and_update_freshness` in `src/discovery/scheduler.py` via `asyncio.to_thread`.
   - Made `GET /api/discovery/manifest` strictly read-only (`routes.py`) to eliminate `database is locked` 500 errors under concurrent background syncing.
   - Precompiled regexes & cached skill-alignment state in `src/matching/evaluator.py`, reducing `get_apply_portals` warm latency from **31.7s to 0.96s**.

---

## 5. Production Test Suite Results

- **Full `pytest` Run (`python -m pytest -rs --tb=short` against live server on `:8000`):**
  - **423 passed, 4 skipped, 7 Qdrant warnings in 187.96s**
  - `tests/test_browser_ui_live.py`: **PASSED** (previously skipped — now verified against live populated `:8000` dashboard!)
  - `tests/test_universal_discovery.py`: **13/13 PASSED**
  - `tests/test_new_ats_adapters.py`: **6/6 PASSED**
  - `tests/test_dashboard_integration.py`: **2/2 PASSED**
  - `tests/test_frontend_browser.py`: **9/9 PASSED**
  - `tests/test_web.py`: **25/25 PASSED**
  - The **4 skipped tests** (`tests/test_staging_live_postgres.py`) require Docker + PostgreSQL (`docker` and `psql` are not installed on this machine).
- **Frontend & Lint Checks:** `impeccable detect src/web/static/index.html` (`0 anti-patterns, 0 advisories`), `node --check src/web/static/app.js`, and `git diff --check` all passed.

---

## 6. Startup & Operations Commands

```bash
# 1. Start the AutoBot Mission Control dashboard + background discovery scheduler
.venv/bin/python main.py --ui --port 8000

# 2. Run a staged live dataset import & ATS verification benchmark
.venv/bin/python -m scripts.run_live_discovery_benchmark --db-path logs/autobot.db --dataset-limit 500 --boards-per-provider 5

# 3. Configure optional external API keys in .env (zero paid spend by default):
#    HEADCOUNT_LABS_API_KEY, THEIRSTACK_API_KEY, USAJOBS_API_KEY, USAJOBS_USER_AGENT,
#    FANTASTIC_JOBS_API_KEY, PREDICTLEADS_API_KEY, CORESIGNAL_API_KEY,
#    BRAVE_SEARCH_API_KEY, TAVILY_API_KEY, FIRECRAWL_API_KEY, APIFY_API_TOKEN

# 4. Run full verification suite
.venv/bin/python -m pytest -rs --tb=short
```
