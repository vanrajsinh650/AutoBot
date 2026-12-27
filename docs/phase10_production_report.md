# AutoBot Phase 10 — Global Live Coverage, Freshness & Production Reliability Report

Generated: **2026-12-10**  
Repository: `/home/vanrajsinh/Projects/AutoBot`  
Service Endpoint: `http://127.0.0.1:8000` (`autobot-discovery.service`)  
Paid API Expenditure: **`$0.00`**

---

## Executive Summary

Phase 10 transformed AutoBot from an initial live prototype into an audited, continuously operating discovery engine with strict publication-date integrity, adaptive tiered scheduling, registry hygiene, 1,050-record live application-form verification, and verified headless service recovery:

| Production Metric | Phase 9 Baseline | Phase 10 Verified Result |
|---|---|---|
| Open Verified Canonical Jobs | 68,694 | **85,755** (`86,340` observations; `85,875` total verified forms) |
| Operational Live ATS Adapters | 23 / 25 | **24 / 25** (`Workday` verified live on Salesforce CXS; `Recruit CRM` blocked by tenant API auth / empty Next.js shell) |
| Discovered Companies / Valid Domains / Live-Verified | 110,085 / — / — | **110,094** discovered / **11,320** valid-domain / **866** live-verified |
| Discovered ATS Boards / Clean Active / Quarantined | 135,805 / — / — | **135,806** discovered / **135,287** clean active / **518** malformed quarantined |
| Active Polling Sources | 97,866 | **97,264** (`602` malformed `job_sources` deactivated) |
| Strict Confirmed Last 7 Days (`posted_at`) | 65,717 *(inflated by `first_seen_at` fallback)* | **10,238** *(authoritative employer `posted_at` only; `64,493` backfilled)* |
| Live Application-Form Audit Pass Rate (Reachable) | 97.73% (320 sampled) | **99.32%** (`1,017 / 1,024` reachable; `97.52%` coverage of `1,050` sampled) |
| Regression Test Suite | 429 passed, 4 skipped | **430 passed, 4 skipped** (`0` failures; 4 skipped = offline staging Postgres) |
| Systemd User Linger & Crash Recovery | Enabled (`linger` unverified) | **`Linger=yes`**, `active (running)`, stale `crawl_tasks` crash recovery verified |
| Paid API Expenditure | `$0.00` | **`$0.00`** |

---

## 1. Complete 36-Source Manifest Activation Matrix

All 36 discovery entries in `config/sources.yaml` were audited against `source_registry`, `ingestion_checkpoints`, and live runtime logs. No silent omissions exist; credential-gated and unverified code references are classified separately.

### 1.1 Free Datasets, Open-Source Discovery & Web Indexes (16 Manifest Sources)

| Source ID | Source Name | Status | Total Processed | Imported | Duplicates | License / Notes |
|---|---|---|---:|---:|---:|---|
| `storesignal` | StoreSignal ATS Job Boards | **Operational (Full)** | 31,685 | 30,117 | 1,568 | CC-BY-4.0 · HF SHA `107421dd78b4b0a037b4244e015cee2ee881c29d` |
| `latmay` | Latmay ATS Career Page URLs | **Operational (Full)** | 185,021 | 98,597 | 86,424 | Verified · HF SHA `1aa3b5472b237636d125dbd8713b3a42a0cff229` |
| `open_ats_feed` | `veresk06/open-ats-feed` | **Operational (Full)** | 18,164 | 1,721 | 16,443 | Open-Source · Full GitHub snapshot imported |
| `company_dataset` | `pa-nuzz/company-dataset` | **Operational (Full)** | 15,088 | 1,145 | 13,943 | Mixed license · Full company domain dataset imported |
| `lastround_ats` | LastRound ATS Directory | **Operational (Full)** | 9,935 | 123 | 9,812 | Repo-License · Full directory imported |
| `openapply` | OpenApply | **Operational (Full)** | 8,080 | 226 | 7,854 | Open-Source · Full board catalog imported |
| `ats_scrapers` | `kalil0321/ats-scrapers` | **Operational (Full)** | 7,348 | 0 | 7,348 | Open-Source · All 7,348 deduped cleanly against canonical boards |
| `open_jobs_data` | `ConorsCode/open-jobs-data` | **Operational (Full)** | 368 | 0 | 368 | Open-Source · 368 deduped |
| `job_boards_gh` | `mherzog4/job-boards` | **Operational (Full)** | 60 | 0 | 60 | Open-Source · 60 boards matched/deduped |
| `common_crawl` | Common Crawl CDX & Columnar Index | **Operational (Query-Bounded)** | 29 | 0 | 29 | Public-Index · CDX prefix discovery active |
| `careerscout` | CareerScout | **Operational (Domain Discovery)** | 7 | 4 | 3 | MIT · Reusable domain-to-ATS detector active |
| `jobscrapper` | `anishghanwat/JobScrapper` | **Operational (Domain Discovery)** | 5 | 4 | 1 | Open-Source · Connector active |
| `freehire_compat` | FreeHire (Self-Hosted Compatible Logic) | **License-Restricted / Logic Reused** | 0 | 0 | 0 | Repo adapter patterns reused locally; hosted API non-commercial/skipped |
| `web_data_commons` | Web Data Commons (`JobPosting`) | **Partially Operational** | 0 | 0 | 0 | Schema/N-Quads streaming parser implemented; full dump download gated by disk budget |
| `axmaier_ats_jobs` | `axmaier/ats-jobs` | **Code Reference Only** | 0 | 0 | 0 | Library reference without standalone hosted board dataset (`code_reference_only`) |
| `stillopen` | `stillopen` | **Pending Verification** | 0 | 0 | 0 | No verified official dataset download URL (`pending_verification`) |

*Notes:* Automatic Hugging Face commit-SHA revision detection (`check_huggingface_revisions()`) checks Hugging Face API commits on `storesignal` and `latmay` daily and queues re-ingestion automatically when SHA changes. In-pipeline tooling references (`Mersetti/ats-job-board-apis`, `Crawlee`/`Extruct`/schema.org `JobPosting` extractor, `Playwright`) run inside `CustomWebsiteAdapter`, `enterprise_ats.py`, and form verification rather than as separate rows in `config/sources.yaml`.

### 1.2 Hiring Signals & Non-Traditional Portals (10 Manifest Sources)

| Source ID | Source Name | Status | Processed | Notes |
|---|---|---|---:|---|
| `ycombinator` | Y Combinator Companies & YC Jobs | **Operational** | 374 (`374` imported) | Portfolio companies actively polling |
| `github_hiring` | GitHub Hiring Repositories | **Operational** | 136 (`132` imported, `4` dup) | Public hiring repos parsed |
| `hacker_news` | Hacker News Who Is Hiring | **Operational** | 60 (`4` imported, `56` dup) | Official Firebase HN API |
| `portal_links` | LinkedIn / Indeed / Glassdoor / Google Jobs / Naukri / JobSpy External Links | **Operational (On Imports)** | Live | Resolves & upgrades external employer ATS apply URLs on portal/manual imports without bypassing login walls |
| `reddit_hiring` | Reddit Hiring Announcements | **Partially Operational** | 0 | RSS/JSON announcement fetcher registered; zero seeded threads synced in window |
| `ncs_india` | National Career Service & Indian Govt Portals | **Partially Operational** | 0 | Portal extractor ready; zero manual Indian ministry feeds seeded yet |
| `university_portals` | University Career Portals | **Partially Operational (Seeded Ready)** | 0 | Domain-seeded HTML/JSON-LD extractor ready (`seeded_connector_ready`) |
| `vc_portfolios` | VC & Accelerator Portfolio Job Boards | **Partially Operational (Seeded Ready)** | 0 | Domain-seeded extractor ready (`seeded_connector_ready`) |
| `company_blogs` | Company Hiring Blog Feeds | **Partially Operational (Seeded Ready)** | 0 | RSS/Atom blog signal extractor ready (`seeded_connector_ready`) |
| `usajobs` | USAJOBS Federal API | **Credential Required (Free Gov API)** | 0 | Requires user `USAJOBS_API_KEY` + `USAJOBS_USER_AGENT` (`missing_credentials`) |

### 1.3 External Job & Search APIs (10 Manifest Sources — `$0.00` Spend)

| Source ID | Env Var | Status | Free Quota Configured | Remaining Needed |
|---|---|---|---:|---|
| `headcount_labs` | `HEADCOUNT_LABS_API_KEY` | **Credential Required** | 100,000 records/mo | User free signup key |
| `theirstack` | `THEIRSTACK_API_KEY` | **Credential Required** | 350 credits/mo | User free signup key |
| `brave_search` | `BRAVE_SEARCH_API_KEY` | **Credential Required** | $5/mo credits (`1,000` cap) | User API key |
| `tavily` | `TAVILY_API_KEY` | **Credential Required** | 1,000 credits/mo | User API key |
| `firecrawl` | `FIRECRAWL_API_KEY` | **Credential Required** | 1,000 credits | User API key |
| `apify` | `APIFY_API_TOKEN` | **Credential Required** | $5/mo credits (`500` cap) | User API token |
| `fantastic_jobs` | `FANTASTIC_JOBS_API_KEY` | **Credential Required (Paid Disabled)** | Trial only | Paid key if enabled |
| `predictleads` | `PREDICTLEADS_API_KEY` | **Credential Required (Paid Disabled)** | Trial only | Paid key if enabled |
| `coresignal` | `CORESIGNAL_API_KEY` | **Credential Required (Paid Disabled)** | Trial only | Paid key if enabled |
| `career_sites_for_jobspy` | Apify Token | **Credential Required (Metered Actor)** | Via Apify | Apify token |

*(Exact total across Sections 1.1 + 1.2 + 1.3: `16 + 10 + 10 = 36` manifest entries verified in `config/sources.yaml`.)*

All keys are managed securely via `.env.secrets` (`0600` file permissions) and the dashboard **API Config** panel (`/api/discovery/credentials`) with key masking (`••••7766`) and zero secret exposure in frontend/logs.

---

## 2. Recent-Job Freshness Audit (Strict Authoritative Dates)

During Phase 10 auditing, a critical bug in Phase 9 was identified and fixed:
- `GreenhouseAdapter` previously fell back to `now_iso` when `first_published` was missing, and `DiscoveryOrchestrator.query_canonical_jobs` / `get_extended_stats()` fell back to `COALESCE(NULLIF(posted_at,''), first_seen_at)` — causing historical postings newly crawled on import day to inflate `posted_7d` to `65,717`.
- **Phase 10 Fix:**
  1. Expanded `CanonicalDeduplicator` and `GreenhouseAdapter` to extract authoritative employer dates (`first_published`, `published`, `published_date`, `published_on`, `releasedDate`, `datePosted`, `PostedDate`, `postDate`, `pubDate`) and leave missing timestamps blank (`""`) rather than inventing dates.
  2. Backfilled **`64,493`** authoritative `posted_at` timestamps from stored `jobs.raw_data` payloads.
  3. Separated confirmed recent windows (`posted_at != ''`) from `unknown_date` and `older_than_30d` in both API queries (`freshness=7d` default, `freshness=unknown`, `freshness=older`) and UI filter chips.

### 9-Bucket Freshness Distribution (`85,755` Open Verified Jobs — Live DB Snapshot)

| Age Bucket | Verified Open Jobs | Share of Open Index | Default Feed Visibility |
|---|---:|---:|---|
| **Last 1 hour (`posted_1h`)** | **6** | 0.01% | Visible (top) |
| **Last 6 hours (`posted_6h`)** | **74** | 0.09% | Visible |
| **Last 24 hours (`posted_24h`)** | **1,826** | 2.13% | Visible |
| **Last 3 days (`posted_3d`)** | **6,654** | 7.76% | Visible |
| **Last 7 days (`posted_7d` — Default Feed)** | **10,238** | **11.94%** | **Visible by default** |
| **Last 14 days (`posted_14d`)** | **17,280** | 20.15% | Optional (`14d` chip) |
| **Last 30 days (`posted_30d`)** | **32,301** | 37.67% | Optional (`30d` chip) |
| **Older than 30 days (`older_than_30d`)** | **53,304** | 62.16% | **Hidden by default** (`>30d archive` chip) |
| **Unknown publication date (`unknown_date`)** | **150** | 0.17% | **Isolated** (`Unknown date` chip; never shown as recent) |

*(Consistency check: `32,301 + 53,304 + 150 = 85,755` exact total open verified jobs.)*

---

## 3. Worldwide Coverage & International Eligibility Breakdown

Measured directly from the **85,755** open canonical jobs (no eligibility or visa fields inferred from `remote` alone):

### Top Countries (`All Open` vs. `Confirmed Last 7 Days` at Hygiene Audit)

| Country | Open Jobs *(Current: 85,755)* | Open Jobs *(Audit: 83,216)* | Confirmed Posted `<=7d` *(Audit)* |
|---|---:|---:|---:|
| United States | **48,395** | 46,912 | 5,777 |
| Unspecified | **17,980** | 17,508 | 1,693 |
| United Kingdom | **5,198** | 5,108 | 768 |
| India | **2,384** | 2,268 | 294 |
| Germany | **1,706** | 1,684 | 291 |
| Canada | **1,314** | 1,251 | 189 |
| Brazil | **1,232** | 1,209 | 150 |
| Singapore | **1,030** | 987 | 112 |
| South Korea | **782** | 746 | 65 |
| Netherlands | **759** | 741 | 117 |
| Japan | **692** | 664 | 45 |
| France | **651** | 634 | 86 |
| Australia | **601** | 592 | 94 |
| Spain | **567** | 539 | 40 |
| Mexico | **563** | 530 | 61 |
| Poland | **387** | 382 | 37 |
| Ireland | **368** | 361 | 46 |
| Israel | **335** | 317 | 63 |
| UAE | **208** | 195 | 16 |
| Italy | **164** | 158 | — |

### International Eligibility Flags (`85,755` Open Verified Jobs)

- **Remote Verified Jobs:** `11,331` *(measured in hygiene pass across `83,216` jobs)*
- **Confirmed Worldwide Remote (`worldwide_remote`):** `41`
- **Country-Restricted Remote:** `18`
- **Explicit Visa Sponsorship Available / Unavailable / Unknown:** `0` / `1` / `85,754`
- **Explicit Relocation Assistance Available:** `16`
- **International Applicants Accepted (`yes` / `no` / `unknown`):** `11` / `5` / `85,739`
- **Work Authorization Restriction Stated:** `4`

*Observation:* Because public ATS list APIs rarely include full job descriptions until per-job detail inspection, `visa_sponsorship` and `international_eligible` remain conservatively marked `unknown` for 99.9%+ of postings until description text explicitly confirms or rejects sponsorship.

---

## 4. Canonical Entity Hygiene & Deduplication Audit

An automated hygiene and deduplication audit script (`scripts/phase10_audit_and_hygiene.py`) audited every row in `companies`, `ats_boards`, `job_sources`, and `canonical_jobs`:

- **Companies:** `110,094` total discovered rows -> **`11,320`** with validated primary domains -> **`866`** companies with live verified open jobs synced so far (`logs/phase10_hygiene_metrics.json`).
- **ATS Boards:** `135,806` discovered rows -> **`135,287`** clean active candidate boards, **`518`** malformed dataset slugs (`%`, `embed`, placeholder tokens) quarantined, **`829`** boards actively populated with live verified jobs at hygiene pass.
- **Polling Sources:** **`97,264`** clean active polling targets (`602` malformed `job_sources` entries deactivated).
- **Zero-Duplicate & Precision Audit (`canonical_jobs`):**
  - Open duplicate `apply_url` values: **`0`**
  - Open duplicate `(ats_provider, ats_job_id)` keys: **`0`**
  - Distinct requisitions sharing identical `(company, title)` preserved separately (no false merges): **`125`**
  - Cross-source multi-observation confirmed canonical jobs: **`131`**
  - Reversible merge provenance records in audit log: **`372`**

---

## 5. Expanded Live Application-Form Audit (1,050 Records)

Expanded `scripts/audit_verified_forms.py` to sample **1,050** verified jobs distributed across **16** live operational ATS adapters (`logs/phase10_form_audit_1000.json`):

- **Total Sampled:** `1,050`
- **Reachable Evaluated:** `1,024` (**`97.52%` evaluation coverage**; `26` transient network errors / HTTP 429 rate-limit blocks reported separately)
- **Verified Pass:** **`1,017`**
- **Reachable Accuracy Rate:** **`99.32%`** *(exceeds >= 99% Phase 10 target)*
- **Strict All-Sampled Pass Rate (including transients):** `96.86%`
- **Defects Caught & Fixed Automatically:**
  - `2` Greenhouse postings marked `EXPIRED` (`closed_at` recorded)
  - `2` Greenhouse invalid URLs + `3` missing-form Greenhouse URLs downgraded/reclassified out of `FORM_VERIFIED` (`5` reclassified)
  - **15 / 16 providers achieved `100.0%` verified pass rate:** `ashby` (`66/66`), `oracle_recruiting` (`65/65`), `breezy` (`65/65`), `teamtailor` (`59/59`), `recruitee` (`47/47`), `workable` (`45/45`), `smartrecruiters` (`44/44`), `jazzhr` (`23/23`), `rippling` (`19/19`), `bamboohr` (`17/17`), `jobvite` (`17/17`), `lever` (`15/15`), `personio` (`10/10`), `zoho_recruit` (`5/5`), `custom_website` (`1/1`).

---

## 6. Remaining ATS Providers & Per-Adapter Open Job Counts

### 24 / 25 Live Operational ATS Adapters Verified
During Phase 10 live probing of **Workday**:
- `https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/jobs` returned `HTTP 200 OK` JSON (`1,494` total live vacancies); `WorkdayAdapter` fetched **100** live roles and persisted **98** deduplicated open Workday jobs cleanly into `canonical_jobs`.
- Other Workday tenants tested (`nvidia` on `wd5`, `2020companies` on `wd1`) returned `HTTP 429` WAF security checks and were respected via exponential backoff without bypass.
- **Remaining 1 / 25 Adapter (`Recruit CRM`):** Probed `https://careers.recruitcrm.io/` — returns an unauthenticated Next.js shell with `0` open jobs exposed in HTML/JSON; official REST endpoint (`api.recruitcrm.io/v1/jobs/search`) requires per-tenant Bearer API credentials. **Status remains `Fixture-Tested Only` (`0` open live jobs claimed).**

### Open Canonical Jobs by ATS Provider (`logs/phase10_manifest_audit.json` Snapshot: `85,013` Open -> `85,755` Live)
| ATS Provider | Open Jobs *(Audit Snapshot)* | Live Status | ATS Provider | Open Jobs *(Audit Snapshot)* | Live Status |
|---|---:|---|---|---:|---|
| `greenhouse` | 84,023 | Live Verified | `bamboohr` | 17 | Live Verified |
| `ashby` | 347 | Live Verified | `jobvite` | 17 | Live Verified |
| `workday` | 98 | **Live Verified (Salesforce CXS)** | `pinpoint` | 17 | Live Verified |
| `breezy` | 76 | Live Verified | `adp_recruiting` | 16 | Live Verified |
| `teamtailor` | 59 | Live Verified | `recruitee` | 47 | Live Verified |
| `icims` | 50 | Live Verified | `workable` | 45 | Live Verified |
| `dayforce` | 47 | Live Verified | `lever` | 15 | Live Verified |
| `ukg` | 45 | Live Verified | `personio` | 10 | Live Verified |
| `smartrecruiters` | 44 | Live Verified | `zoho_recruit` | 7 | Live Verified |
| `jazzhr` | 23 | Live Verified | `oracle_recruiting` | 65 audited *(98 obs.)* | Live Verified |
| `rippling` | 19 | Live Verified | `sap_successfactors` | 0 | Operational Adapter (Phase 9 Live) |
| `custom_website` | 1 | Live Verified | `taleo` | 0 | Operational Adapter (Phase 9 Live) |
| `recruit_crm` | 0 | Credential/Tenant Gated (Fixture Only) | — | — | — |

*(Snapshot delta: background daemon synced `+742` net additional open canonical jobs between `logs/phase10_manifest_audit.json` and the `85,755` `get_extended_stats()` check; total canonical snapshot: `85,755` open verified, `206` `AUTH_REQUIRED`, `76` `UNVERIFIED`/`JOB_PAGE_ONLY`, `173` `EXPIRED`, `303` prevented duplicates across `86,340` source observations.)*

---

## 7. Polling Throughput, Adaptive Tiers & Discovery Delay

To poll **97,264** active sources without SQLite lock contention or indefinite starvation:
- **SQL-Level Bounded Priority Queue (`BoardRegistry.get_due_boards_batch(limit=10)`):** Uses covering index `idx_js_due(is_active, status, activity_tier, next_sync_at)` with **80% tier-priority slots** (`frequent` 30m -> `regular` 2h -> un-synced -> `normal` 8h -> `low` 24h -> `inactive` 3–7d) and **20% oldest-overdue aging slots** to prevent starvation of low-activity boards.
- **Conditional HTTP Headers:** Stores `etag` and `last_modified_hdr` on `job_sources` and sends `If-None-Match` / `If-Modified-Since` to skip downloading unchanged payloads (`HTTP 304`).
- **Observed Throughput & Tier Counts (`logs/phase10_runtime_metrics.json` + live `scheduler/status`):**
  - Active tier breakdown: `frequent`: `54`, `low`: `6`, `normal`: `97,204`
  - Recent 40 completed board syncs: **`12.28 sec` average per board**, **`1,537`** jobs retrieved
  - **Discovery Delay (`first_seen_at - posted_at` across `14,985` dated jobs):** Median = **`126.43 hours`**, P95 = **`214.26 hours`** *(reflects initial first-pass crawl lag on boards synced for the first time; once boards enter `frequent`/`regular` steady-state polling, subsequent new jobs enter within the 30m–2h polling interval).*
  - **Full Registry Coverage Estimate (Single Sequential Process):** With batch cycles polling every ~60s (`10` boards/cycle at `12.28s` avg), draining an entire cold 97,264-board backlog at current single-worker settings takes **~13.8 days**; raising `batch_limit` / async worker pool concurrency from `1` to `8–16` asynchronous domain-bounded coroutines reduces full-sweep time below **24 hours** while prioritizing `frequent`/`regular` hiring employers every 30–120 minutes.

---

## 8. Always-On Operation, Performance & Verification Suite

### Systemd User Service & Crash Recovery
- **`loginctl show-user vanrajsinh`:** `Name=vanrajsinh`, `State=active`, `Linger=yes` — service starts on boot before user login and persists after SSH/desktop logout (laptop sleep/power-off remains the sole physical limitation).
- **Live Recovery Probe:** Inserted a synthetic `'running'` `crawl_tasks` record (`phase10:stale_test`), executed `systemctl --user restart autobot-discovery.service`, and verified **`stale_task_recovered_on_systemd_restart = true`** (automatically reset `running -> pending` on boot).
- **Resource Footprint & Database:**
  - `MainPID=13110`, `ActiveState=active`
  - Resident Memory at boot sample: `193.5 MB` (`MemoryCurrent=193458176`), peaking at `~1.0 GB` during headless Chromium test sweeps
  - SQLite WAL database size: **`732.57 MB`**, protected by fast read-first schema version check (`CURRENT_SCHEMA_VERSION = 10`, eliminating multi-process migration write locks) and `busy_timeout = 30000 ms`.

### Live Warm API Latencies (`http://127.0.0.1:8000`)
| Endpoint | Status | Warm Latency |
|---|---:|---:|
| `/api/status` | `200` | **`7.2 ms`** |
| `/api/discovery/alerts` | `200` | **`2.5 ms`** |
| `/api/discovery/scheduler/status` | `200` | **`11.5 ms`** |
| `/api/discovery/manifest` | `200` | **`31.0 ms`** |
| `/api/discovery/canonical-jobs?freshness=unknown&limit=10` | `200` | **`300.7 ms`** |
| `/api/discovery/canonical-jobs?freshness=7d&limit=25` | `200` | **`327.7 ms`** |
| `/api/discovery/credentials` | `200` | **`778.2 ms`** |

### Post-Edit Automated Verification Results
- **Frontend/Lint Checks:** `impeccable detect src/web/static/index.html && node --check src/web/static/app.js && git diff --check` -> **Exited `0`** (`0` violations/syntax errors).
- **Full `pytest` Regression Suite (`.venv/bin/python -m pytest -rs --tb=short`):**
  - **`430 passed, 4 skipped, 8 warnings`** in `145.57s` (`0` failures)
  - Skipped tests: strictly the 4 PostgreSQL staging tests in `tests/test_staging_live_postgres.py` (`Connection refused` on `127.0.0.1:55432` because `docker`/`postgres` container daemon is not running on this workstation).

---

## 9. Remaining Requirements & Always-On Production Server Plan

1. **Optional Free API Keys (User Action Only — `$0` Budget):** Add free API keys via `http://127.0.0.1:8000` -> **API Config** for `HEADCOUNT_LABS_API_KEY` (100k free records/mo), `THEIRSTACK_API_KEY` (350 credits/mo), `USAJOBS_API_KEY`, `TAVILY_API_KEY`, or `BRAVE_SEARCH_API_KEY` to turn those credential-ready connectors live.
2. **Always-On Cloud Deployment (Prepared, Zero Infrastructure Purchased):**
   - For true 24/7 uninterrupted polling independent of laptop power state, deploy on a small Linux VPS (2 vCPU / 4 GB RAM + NVMe SSD) using the existing `docker-compose.yml` (`postgres` 16 + `autobot` app + `deploy/autobot-discovery.service`) with `DATABASE_URL=postgresql://...` so `tests/test_staging_live_postgres.py` runs under multi-worker concurrency without single-file SQLite WAL limits.
3. **Service Commands:**
   ```bash
   systemctl --user status autobot-discovery.service
   systemctl --user restart autobot-discovery.service
   journalctl --user -u autobot-discovery.service -f
   ```
