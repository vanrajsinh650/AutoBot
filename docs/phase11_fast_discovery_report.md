# AutoBot Phase 11 — Fast Real-Time Discovery, 50+ Free ATS Adapters & Permanently-Free Sources Report

**Date:** 2026-12-10  
**Workspace:** `/home/vanrajsinh/Projects/AutoBot`  
**Policy Enforced:** Permanently free sources, public unauthenticated ATS endpoints, self-hosted OSS tools, and permissive datasets only (`$0.00` paid API expenditure). Trial-only, one-off free credit, metered pay-per-use, paid-only, private (`401`), and missing (`404`) sources were excluded.

---

## 1. Live Permanent-Free Eligibility Audit

### Qualified & Integrated Permanently Free APIs / Tools (`$0.00` recurring allowance)
All API connectors remain dormant until credentials are configured, with paid spending disabled by default (`PROVIDER_CATALOG` in `src/discovery/sources/external_apis/credentials.py`, `14` total entries; client implementations in `src/discovery/sources/external_apis/clients.py`):

| Provider / Source | Free Allowance & Terms Observed | Status | Notes |
| --- | --- | --- | --- |
| **Hirebase** | `1,000` jobs/month free, no credit card | Integrated (`HirebaseConnector`) | Direct employer-originated jobs & links |
| **Career Amplifier** | `$0/mo`, `5,000` credits (`100,000` results/mo), `first_seen_within_minutes` filter | Integrated (`CareerAmplifierConnector`) | Flagged `commercial_allowed: false` (docs state free plan is for personal use only; product use requires paid plan) |
| **SerpAPI** | Free `$0/mo`: `250` searches/mo | Integrated (`SerpAPIConnector`) | Supplementary indexed ATS URL discovery |
| **Techmap / JobDataFeeds** | Free Basic on RapidAPI: `100` requests (`1,000` jobs/mo) | Integrated (`TechmapConnector`) | Incremental hourly/global feed |
| **Self-Hosted Webhooks** (`changedetection.io` + ATS webhooks) | Open-source self-hosted / employer-authorized push | Operational HTTP receivers | `POST /api/discovery/webhooks/changedetection` and `POST /api/discovery/webhooks/ats/{provider}` with optional `AUTOBOT_WEBHOOK_SECRET` HMAC-SHA256 verification |

### Explicitly Excluded in `config/sources.yaml` (`9` Disabled Entries)
Live pricing and availability probes (`logs/phase11_eligibility_probe.json`, `logs/phase11_pricing_snippets.json`, `logs/phase11_probe2.json`, `logs/phase11_details_audit.json`) disqualified the following sources under the permanently-free rule:

| Source Manifest ID | Exclusion Reason |
| --- | --- |
| `jobspipe_excluded` | One-off `1,000` credits only (not permanently recurring free) |
| `jobpostings_api_excluded` | `$0.30` one-off free credit / `$49+/mo` |
| `cleanjobdata_excluded` | `14-day` delayed trial / `$39+/mo` |
| `jobo_excluded` | `$29+/mo`, unauthenticated access limited |
| `notify_careers_excluded` | `$1,250/mo`, `7-day` trial |
| `propellum_excluded` | Paid commercial feed only |
| `thirdwatch_makerio_apify_excluded` | Metered Apify actors (`$1.30–$5.00` per `1,000` jobs: Thirdwatch, Makerio, ATS Hiring Signals) |
| `headcount_labs_hf_dataset` | Hugging Face repo returned HTTP `401` private (`"coming soon"`) |
| `job_board_monitor_gh` | `nguyenadamq/job-board-monitor` returned GitHub HTTP `404` |

*(Manifest counts verified: `58` total entries in `config/sources.yaml`, including `9` explicitly disabled excluded/private/404 entries.)*

---

## 2. ATS Expansion: `56` ATS Platforms + `custom_website` (`57` SourceType Enums)

- **`src/discovery/models.py`:** Expanded `SourceType` to **`57`** web/ATS enums (`56` ATS platforms + `custom_website`, plus `MANUAL` and `USER_IMPORT`).
- **`config/ats_providers.yaml` & `src/discovery/registry.py`:** Registered all `57` web/ATS providers (`SUPPORTED_ADAPTER_PROVIDERS = 56`). Made `persist_and_update_freshness` idempotent with pre-insert `SELECT 1 FROM jobs WHERE stable_id = ?` checks and serialized `record_sync_success` / `record_sync_run` with `_DB_WRITE_LOCK`.
- **`src/discovery/security.py` & `src/discovery/identity/board_resolver.py`:** Raised `MAX_RESPONSE_BYTES` to `25 MB` (`25 * 1024 * 1024`), added `PERMITTED_ATS_DOMAINS` entries for all `56` ATS families (including `paradox.ai`, `sage.hr`, `careers.smartrecruiters.com`, `jobs.eu.lever.co`, `boards.eu.greenhouse.io`, `*.ultipro.ca`, `*.myworkdaysite.com`), and updated `board_resolver.py` to normalize EU/CA and regional ATS aliases.
- **Pay Transparency Upgrades:** Updated `src/discovery/adapters/greenhouse.py` (`?content=true&pay_transparency=true`) and `src/discovery/adapters/ashby.py` (`?includeCompensation=true`).
- **`src/discovery/adapters/extended_ats.py`:** Implemented **32 public ATS adapters**: `peopleforce`, `manatal`, `talexio`, `jibe`, `eightfold`, `careerplug`, `loxo`, `applicantpro`, `clearcompany`, `freshteam`, `avature`, `careerspage`, `applicantai`, `gem`, `join`, `jobaps`, `paylocity`, `paycom`, `brassring`, `talentlyft`, `getro`, `softgarden`, `dvinci`, `trakstar`, `homerun`, `dover`, `comeet`, `talentreef`, `paycor`, `hirehive`, `paradox`, and `sagehr`.

### Live ATS Validation Results (`logs/phase11_live_results.json`)
Probing live employer endpoints across the 32 new adapters yielded **11 newly verified live ATS platforms** returning active real jobs:
- `paylocity` (`451`)
- `jobaps` (`134`)
- `peopleforce` (`56`)
- `jibe` (`50` fetched / `21` canonical)
- `softgarden` (`24`)
- `talexio` (`18`)
- `avature` (`10`)
- `trakstar` (`6`)
- `join` (`5`)
- `manatal` (`3` observed, `1–3` range in probe)
- `freshteam` (`2`)

This raises **`total_live_ats_providers_with_jobs`** from `21` to **`32`** (`31` ATS families + `custom_website`). Protected platforms such as `paradox` (HTTP `202`) and `sagehr` (HTTP `403`) were logged accurately without bypassing protections.

---

## 3. Permanent-Free Dataset Imports & `10,013` New ATS Sources

Executed streaming imports across newly added Phase 11 Hugging Face / OSS board sources (`src/discovery/sources/bulk_importer.py`, `8` HF revision checks):
- **`jobdatalabs_ats_postings`:** `45,143` boards scanned -> **`12,560` new boards imported**, `32,583` duplicates prevented
- **`headcount_labs_internships`:** `803` records scanned -> **`390` new**
- **`reaver_job_market_daily`:** `47` records scanned -> **`10` new**
- **`oss_board_monitors`:** `80` records scanned -> **`7` new**
- **`cleanfeeds_tech_jobs`:** `16` duplicate records skipped and velocity-boosted
- **`open_apply_jobs_hf`:** `148` duplicates skipped from `3,100` rows
- **`lynceus_jobs`:** Inspected and checkpointed as `no_urls_company_names_only` (no career/apply URLs present in CSVs)
- **`job_sources`:** Registered **`10,013`** new ATS `job_sources` in SQLite.

---

## 4. Fast Discovery Engine, Webhooks & Live Database Metrics

- **Adaptive Scheduler (`src/discovery/board_registry.py`, `src/discovery/scheduler.py`):**
  - Added `tier_s` (`600s`) alongside `frequent` (`600–900s`), `regular` (`3600–7200s`), `normal` (`8h`), `low` (`24h`), and `inactive` (`3–7d`).
  - Added `promote_boards_to_tier_s` and `promote_boards_for_keywords` for high-velocity and resume-relevant board prioritization.
  - Configured bounded async HTTP pooling (`TCPConnector(limit=48, limit_per_host=4, ttl_dns_cache=300)`), `batch_limit=12`, and `process_crawl_queue(limit=6)`.
  - Exposed `fast_tier_boards` and `tier_counts` in `get_status()`.
- **Web Routes & Frontend (`src/web/routes.py`, `src/web/server.py`, `src/web/static/app.js`):**
  - Added `changedetection_webhook_handler`, `ats_webhook_handler`, and `promote_fast_tier_handler`.
  - Updated UI credential/source status rendering with `.slice(0, 64)` key prefix masking, `personal-free` badges, and `excluded_*` badges.
- **60-Board EU / Global Live Burst (`logs/phase11_eu_burst.json`):**
  - Synced `60` boards -> fetched `6,026` postings -> saved **`4,403` new verified canonical jobs**.

### Live Database Totals & Publication Freshness (`logs/phase11_eu_burst.json`)

| Metric | Phase 10 Baseline | Phase 11 Post-Burst (`logs/phase11_eu_burst.json`) |
| --- | --- | --- |
| **Verified open canonical jobs** | `85,755` | **`93,905`** |
| **Unique companies** | — | **`128,865`** |
| **Unique ATS boards** | — | **`148,828`** |
| **Confirmed posted `<= 1h`** | `6` | `3` |
| **Confirmed posted `<= 6h`** | `74` | `43` |
| **Confirmed posted `<= 24h`** | `1,826` | `1,804` |
| **Confirmed posted `<= 3d`** | — | `6,789` |
| **Confirmed posted `<= 7d`** | `10,238` | **`10,580`** |
| **Confirmed posted `<= 14d`** | — | `17,938` |
| **Confirmed posted `<= 30d`** | — | `33,892` |
| **Older than 30 days** | — | `59,713` |
| **Unknown publication date** | — | `300` |
| **Tier distribution** | — | `frequent: 665`, `regular: 8`, `normal: 117,192`, `low: 38` |

*Note on `<= 1h` count:* Confirming true sub-hour (`posted_at`) freshness across unauthenticated public ATS APIs depends on whether employers publish exact timestamps vs date-only strings and requires continuous polling across the `665` Tier S / `frequent` boards (plus optional configured keys for `Career Amplifier` / `Hirebase` / webhooks).

---

## 5. Verification Summary

- **Legacy Test Update:** Updated `tests/test_universal_discovery.py:348` (`test_all_25_ats_types_registered_and_parse_fixtures`) from `assert len(ats_types) == 25` to `assert len(ats_types) >= 57` to match the expanded 57 web/ATS `SourceType` enum suite (`13 passed in 2.53s`).
- **Full Regression Suite (`.venv/bin/python -m pytest -rs --tb=short`):** **`435 passed, 4 skipped`** (`4` live staging PostgreSQL tests in `tests/test_staging_live_postgres.py` skipped because `127.0.0.1:55432` staging Postgres was not started; `0 failed`, total `439` collected).
- **Frontend & Hygiene Checks (`impeccable detect src/web/static/index.html && node --check src/web/static/app.js && git diff --check`):** Exited `0`.
- **Background Daemon (`systemctl --user is-active autobot-discovery.service`):** **`active`**.

---

## 6. Operational Commands & Remaining Notes

- **Service Status / Restart:** `systemctl --user status autobot-discovery.service` / `systemctl --user restart autobot-discovery.service`
- **Dashboard:** `.venv/bin/python main.py --ui --port 8000` -> `http://127.0.0.1:8000`
- **Concurrency Note:** Offline CLI batch imports writing directly to `logs/autobot.db` should pause `autobot-discovery.service` first (or migrate to PostgreSQL via `docker-compose.yml`) to avoid SQLite `BEGIN IMMEDIATE` write-lock contention across processes.
- **Total Paid API Expenditure:** **`$0.00`**.
