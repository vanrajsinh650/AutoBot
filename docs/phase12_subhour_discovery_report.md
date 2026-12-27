# AutoBot Phase 12 — Sub-Hour Discovery, Conditional HTTP, Free Fast Feeds & Dec 11 ATS Expansion

**Date:** 2026-12-11  
**Workspace:** `/home/vanrajsinh/Projects/AutoBot`  
**Policy Enforced:** Permanently free public ATS endpoints, keyless feeds, recurring permanently-free API allowances, and permissive OSS (`MIT` / `CC BY 4.0` / `CC BY-SA 4.0`) only (**`$0.00` paid API spend**).

---

## 1. Root Causes Fixed for Sub-Hour Discovery

1. **UTC Timestamp Normalization (`src/discovery/verification/freshness_intl.py`, `lever.py`, `greenhouse.py`, `ashby.py`, `deduplicator.py`, `registry.py`):**
   - Added `utc_now_iso()` (`datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")`).
   - Fixed `LeverAdapter` (`src/discovery/adapters/lever.py`) epoch-millisecond conversion to decode with `tz=timezone.utc`, eliminating the `+05:30` local timezone shift.
   - Standardized `first_seen_at`, `discovered_at`, `last_seen_at`, and `last_verified_at` in UTC-naive ISO-8601, matching `parse_iso_timestamp` and `app.js`.
2. **Just Posted vs. Just Appeared Separation (`src/discovery/orchestrator.py`, `src/web/routes.py`, `src/web/static/index.html`, `src/web/static/app.js`):**
   - Kept authoritative `posted_at` strictly separate (`posted_1h`, `posted_6h`, `posted_24h`, `posted_7d`).
   - Added `appeared_1h`, `appeared_6h`, and `appeared_24h` metrics (`first_seen_at` bounded by `<= now_utc_iso` to exclude legacy local-time skewed rows) plus UI filter chips (`1h Posted`, `1h Appeared`, `24h Appeared`) and `freshness=appeared_1h|appeared_24h` API support.
3. **Conditional HTTP (`ETag` / `If-Modified-Since` -> `HTTP 304 Not Modified`) & Scheduler Throughput (`base.py`, `greenhouse.py`, `ashby.py`, `lever.py`, `custom_site.py`, `pinpoint.py`, `recruitee.py`, `registry.py`, `scheduler.py`, `board_registry.py`):**
   - Wired `If-None-Match` / `If-Modified-Since` and `Accept-Encoding: gzip, deflate` into adapters (`Mapping` type guard on headers to avoid mock warnings) and saved response `ETag` / `Last-Modified` headers in `job_sources` on complete syncs (`may_use_etags` invariant).
   - Handled `HTTP 304 Not Modified` in `DiscoveryScheduler.sync_board` by advancing `next_sync_at` without re-writing or falsely expiring jobs.
   - Added bulk unchanged-row `last_verified_at` / `last_seen_at` updates in `JobDiscoveryEngine.persist_and_update_freshness`, replaced event-loop `BeautifulSoup` parsing in `strip_html` with compiled regexes (`src/discovery/adapters/base.py`), offloaded `get_due_boards_batch` to `asyncio.to_thread`, tuned `TCPConnector(limit=64, limit_per_host=6, ttl_dns_cache=300)`, bumped `get_semaphore` for fast JSON ATS providers to `6`, raised adapter HTTP `connect=10` timeout (`total=25`), and updated `DiscoveryScheduler._worker_loop` to run `batch_limit=16` cycles with a `1.0s` yield while active.
4. **Dashboard `/api/apply-portals` Production Scaling Fix (`src/storage/db.py`):**
   - Bounded full-table scans when `jobs > 5,000` (`LIMIT 1500` on unsearched `limit=0` portal loads) and avoided unnecessary `json.loads(raw_data)` when `raw_data` does not contain LinkedIn/Easy Apply hints, reducing `/api/apply-portals?limit=0` latency on the 113k+ row database from >50s (timeout) to **`3.77s`**.

---

## 2. Permanently-Free Keyless Fast Feeds & MIT Fast-Lane Seeds

### Keyless Fast Feeds (`src/discovery/sources/fast_feeds.py` + `POST /api/discovery/fast-feeds/sync` + `scheduler.py` 15-min background loop)
Enforces strict boundary: direct employer ATS links (`YubHub` `x-apply-url`) enter `FormResolver` + `CanonicalDeduplicator`; aggregator listing URLs (`PickedJobs`, `Dev Remotely`, `Jobs Every Hour`, `Arbeitnow`, `Startup Jobs`, `Himalayas`, `Jobicy`) keep `apply_url_hint=""` and `signal_kind="hiring_announcement"` so `FORM_VERIFIED` Apply buttons remain pure employer ATS destinations.

Live `FastFeedsConnector().discover()` (`logs/phase12_live_benchmark.json`, `45.82s`, `10/10` feeds `HTTP 200 ok`):
- `yubhub_engineering`: `100` jobs (`27` ATS boards)
- `yubhub_data_science`: `99` jobs (`45` ATS boards)
- `yubhub_it`: `100` jobs (`43` ATS boards)
- `arbeitnow`: `300` jobs
- `dev_remotely`: `50` jobs
- `startup_jobs`: `50` jobs
- `jobicy`: `50` jobs
- `pickedjobs`: `30` jobs
- `jobs_every_hour`: `30` jobs
- `himalayas`: `20` jobs
- **Ingestion Result:** First run created `483` new jobs (`447` `FORM_VERIFIED` via YubHub direct links, `22` new ATS boards); repeat run yielded `499` deduplicated (`0` duplicate jobs created).

### MIT Fast-Lane Seeds (`src/discovery/sources/bulk_importer.py` -> `import_mit_fast_lane_seeds`)
- Imported MIT-licensed fast-lane ATS slugs from `mherzog4/job-boards` (`boards.seed.json`) and `Lavanic/crier` (`config.yaml`): `158` total processed (`158` duplicates safely skipped against existing registry), **`43` boards promoted to `tier_s` (`600s` polling)**.
- Unlicensed repositories (`nipunsomani/job-forager`, `AadithyaNayakV/Kismat`, `gleanery-works/ats-job-apis`, `Smeerdev/Job-finder-agent`) were checked via GitHub API (`license: NONE`) and documented as `excluded_no_license` in `config/sources.yaml`.

### Recurring Permanently-Free API Connectors (Credential-Gated, `$0.00` Default Spend)
Added in `src/discovery/sources/external_apis/clients.py` & `credentials.py` (`config/sources.yaml`):
- **`JobvettaConnector`** (`JOBVETTA_API_KEY`): Free forever `25 requests/UTC day`, direct `apply_url`.
- **`ActiveVacanciesConnector`** (`ACTIVE_VACANCIES_API_KEY`): Free forever `50 requests/day` (up to `50` career-site jobs/request).
- **`ApiShConnector`** (`APISH_API_KEY`): Verified HTTP 200 docs advertising `1,000 free credits every month` (`GET https://api.sh/jobs/v1/ats`).
- **`HeadcountLabsConnector`** upgraded to support `/v1/jobs/changes` and `posted_since`.
- **France Travail Rejected (`france_travail_excluded`):** Disabled in `config/sources.yaml` (`availability: excluded_suspended`) per official `data.gouv.fr` notice suspending public distribution.

---

## 3. December 11 ATS Upgrades & Live Endpoint Verification

Expanded `SourceType` to **`60` web/ATS enums** (`59` ATS platforms + `custom_website`, plus `MANUAL` & `USER_IMPORT`) in `src/discovery/models.py`, updated `src/discovery/identity/board_resolver.py`, `src/discovery/security.py`, `config/ats_providers.yaml`, `src/discovery/adapters/pinpoint.py`, `src/discovery/adapters/recruitee.py`, and `src/discovery/adapters/extended_ats.py`.

Live verification results against real employer boards (`logs/phase12_dec11_live_ats.json`):

| Provider & Board | Mechanism Verified Live | Jobs Fetched | With UTC `posted_at` | `is_complete` |
| --- | --- | --- | --- | --- |
| **Pinpoint** (`10kbi`) | `postings.json` joined with `jobs.rss` by `job.id` | `304` | `304` | `True` |
| **Gem** (`11x-ai`) | Official JSON API (`api.gem.com/job_board/v0/{board}/job_posts/`) | `10` | `10` | `True` |
| **Homerun** (`jobs`) | Atom XML feed (`feed.homerun.co/{board}`) | `5` | `5` | `True` |
| **Trakstar / Recruiterbox** (`1lattice`) | Public JSON API (`jsapi.recruiterbox.com/v1/openings`) | `29` | `0` (source omits date) | `True` |
| **PyjamaHR** (`viraaj-hr-solutions`) | Public JSON API (`api.pyjamahr.com/api/career/jobs/`) | `7` | `0` (source omits date) | `True` |
| **GoHire** (`iproov-fzoa1liw`) | Public career board (`jobs.gohire.io/{board}/`) | `10` | `0` | `True` |
| **AcquireTM** (`amphenol-icc`) | Public Career Center (`{board}.acquiretm.com/`, redirect-safe) | `10` | `0` | `True` |
| **Recruitee** (`recruitee.py`) | Pre-Feb-2027 JSON + HTML/Schema.org fallback verified on HTTP 401 fixture | — | — | Tested |

*(Candidates not added as fake adapters: `Hirebridge` returned `HTTP 500` on `cid=5535`; `Polymer` and `Recruiterflow` lacked verified unauthenticated bulk endpoints in public probes.)*

---

## 4. Live Burst Benchmark & Final Database Metrics (`logs/phase12_live_benchmark.json`)

| Metric | Before Burst | After 48-Board Burst |
| --- | --- | --- |
| **Verified open canonical jobs** | `113,755` | **`116,131`** (`+2,376`) |
| **Just Appeared `<= 1h` (UTC)** | `1,255` | **`3,631`** (`+2,376`) |
| **Just Appeared `<= 6h` (UTC)** | `4,180` | **`6,556`** |
| **Just Appeared `<= 24h` (UTC)** | `30,912` | **`32,135`** |
| **Posted `<= 1h` (employer `posted_at`)** | `3` | **`4`** |
| **Posted `<= 6h`** | `152` | **`173`** |
| **Posted `<= 24h`** | `889` | **`948`** |
| **Posted `<= 7d`** | `11,150` | **`11,511`** |
| **Unique companies** | `128,934` | **`128,934`** |
| **Unique ATS boards** | `148,884` | **`148,884`** |
| **HTTP 304 Not Modified hits** | — | **`9 / 48`** (`18.75%` zero-delta skipped cleanly across Ashby & Greenhouse) |
| **Paid API expenditure** | `$0.00` | **`$0.00`** |

---

## 5. Dec 11 National Open Feeds, Startup Portfolios & Responsiveness Hardening

- **CC0 & Official National Job Streams (`src/discovery/sources/national_feeds.py`):**
  - `JobTechSwedenConnector` (`jobtech_se_stream` — `https://jobstream.api.jobtechdev.se/v2/stream`, CC0, keyless): wired into the 15-minute scheduler loop and `/api/discovery/fast-feeds/sync`. Parses epoch-ms UTC timestamps, promotes direct employer `application_details.url` links to ATS `BoardCandidate`/`DiscoveryCandidate`, and closes `removed: true` vacancies in `canonical_jobs`. Live ingestion fetched `197` ads (`232` scanned, `84` `FORM_VERIFIED`, `4` ATS boards detected, `2` newly created; `188` active `jobtech_se` rows in `canonical_jobs`).
  - `JobAdLinksConnector` (`jobadlinks_se` — `https://links.api.jobtechdev.se/joblinks`, CC0): live query fetched `25` Swedish postings while retaining source attribution/links without elevating aggregator URLs to `FORM_VERIFIED`.
  - `NavNorwayConnector` (`nav_norway` — `https://pam-stilling-feed.ekstern.dev.nav.no/api/v1/feed`): free `NAV_API_TOKEN` connector with `ETag` (`If-None-Match`) and `Last-Modified` (`If-Modified-Since`) short-circuiting (`HTTP 304 Not Modified` verified in unit tests).
- **Global Accelerator Startup Portfolios (`BulkDatasetImporter.import_startups_portfolios`):**
  - Imported `23,365` accelerator portfolio records (`yigitmeteozcan/startups`, `hiring.json` + `all.json`) strictly as normalized employer domains and minimal metadata for career/ATS discovery (`16,087` companies created, `4,681` duplicates prevented, `2,597` rejected missing/non-HTTP websites, `1,488` `career_discovery` tasks queued; `logs/phase12_dec11_national_startups.json`).
  - Extended `DiscoveryScheduler.process_crawl_queue` to execute `career_discovery` probes (`/careers`, `/jobs`, homepage) using `detect_ats_links_in_html` off the event loop via `asyncio.to_thread`.
- **Additional Permanently-Free Developer RSS & Manifest Safeguards (`src/discovery/sources/fast_feeds.py`, `clients.py`, `config/sources.yaml`):**
  - Added `remote_backend_jobs`, `remote_frontend_jobs`, and `remote_java_jobs` RSS feeds (`50` fetched per feed = `150` live postings; retains listing attribution without promoting to `FORM_VERIFIED`).
  - Enforced a `900`/month hard safety cap in `TechmapConnector` (`MAX_SAFE_RECORDS_PER_MONTH = 900`) and flagged RapidAPI automatic overage risk in `config/sources.yaml` & `credentials.py` (`enabled_by_default: false`).
  - Documented restricted/unverified candidates in `config/sources.yaml` with `enabled_by_default: false` (`jobsuche_de_pending`, `karriere_nrw_pending`, `taiwan_gov_pending`, `aitrainer_work_pending`, `eligibljobs_pending`, `eures_restricted`, `canada_jobbank_restricted`, `ever_jobs_ref`).
- **Event Loop & Dashboard API Latency Hardening (`src/discovery/scheduler.py`, `src/browser/company_careers_resolver.py`, `src/storage/db.py`):**
  - Eliminated hidden synchronous `urllib.request.urlopen` calls inside `resolve_company_direct_apply_url(..., auto_discover=False)` on UI read paths, bounded `get_apply_portals` SQL scans when `jobs > 5,000` (`125,540` rows), serialized `persist_and_update_freshness` with `self._persist_lock`, and offloaded `process_crawl_queue` SQLite calls via `asyncio.to_thread`.
  - Measured during live background scraping: `GET /` `HTTP 200` (`0.00094s`), `GET /api/apply-portals?limit=10` `HTTP 200` (`0.46s`), `GET /api/apply-portals?limit=0` `HTTP 200` (`0.79s`).

---

## 6. Final Verification Results (Post All Code Edits)

- **Live Database Totals (Post-Ingestion):** **`145,094`** canonical companies, **`148,889`** unique ATS boards, **`124,809`** `OPEN` canonical jobs (**`123,218`** `FORM_VERIFIED`, `871` `AUTH_REQUIRED`, `709` `UNVERIFIED`, `6` `JOB_PAGE_ONLY`, `5` `BOARD_ONLY`), and **`957`** `CLOSED` (`EXPIRED`) canonical jobs (`$0.00` paid API spend).
- **Full `pytest` suite (`.venv/bin/python -m pytest -rs --tb=short`):** **`446 passed, 4 skipped`** (`0` failures in `146.16s`; the `4` skipped tests in `tests/test_staging_live_postgres.py` require optional staging PostgreSQL on `127.0.0.1:55432`).
- **Live Browser UI & HTTP Readiness:** `tests/test_browser_ui_live.py` passed inside the full suite; `http://127.0.0.1:8000/` (`HTTP 200`, `0.00094s`) and `/api/apply-portals?limit=10` (`HTTP 200`, `0.46s`) respond cleanly alongside active `autobot-discovery.service`.
- **Frontend & Hygiene Checks:** `node --check src/web/static/app.js` and `git diff --check` exited `0`.
- **Systemd Service (`systemctl --user is-active autobot-discovery.service`):** **`active`**.
