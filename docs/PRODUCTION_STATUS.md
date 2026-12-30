# AutoBot Production Status

**Historical baseline SHA:** `8feb8342e8b57c677a2eed451e77fcdde3d29142` (`main`)

---

## Release decision from the independent audit

**NO-GO for public production or an unattended 150/day claim.** GitHub Actions failed on both the historical baseline and the documentation commit `9ce1603`. The latter stopped before pytest ran. The five assisted entries below are candidate-side records. Three have a historical queue/journal attempt-ID discrepancy. The audit observed zero new employer submissions. Keep live sending disabled through the deployment smoke test and preserve the uncertain lock. See [acceptance evidence](ACCEPTANCE_EVIDENCE.md) for the independent checks and their limits.

## Historical handoff

## 1. Executive Summary
AutoBot's application engine, PostgreSQL 16 schema & dialect layer, SQLite-to-PostgreSQL migration pipeline, fail-closed security controls, Chrome MV3 assisted-apply client, and automated CI suite are implemented, regression-tested against both live PostgreSQL 16.16 and Chromium, and pushed to `origin/main`.

The earlier operator reported **5 assisted applications with employer confirmation pages** recorded via AutoBot's Chrome extension (`apply_type='assisted'`) against real `job-boards.greenhouse.io` `/confirmation` receipts (`0` duplicates, `0` fabricated values). Headless end-to-end auto-submission cannot hit 150/day unsupervised across current public India/Remote ATS boards solely because tested `Greenhouse` (`5,224` jobs), `Lever` (`150/150` `/apply` pages), `Ashby` (`1,116`), `Workable` (`331`), and `SmartRecruiters` (`607`) listings enforce interactive or invisible anti-bot verification (`reCAPTCHA Enterprise`, `hCaptcha`, `Turnstile`, `DataDome`).

---

## 2. Implemented & Verified Production Capabilities

| Area | Verification Status | Implementation & Evidence |
|---|---|---|
| **PostgreSQL 16 Schema & Adapter** | Verified on live PostgreSQL 16.16 | Full 55-table / 58-index parity in `src/storage/pg_compat.py` (including `seq_id`, `job_sources`, `scheduler_leases`, `crawl_tasks`, `canonical_jobs`, `user_sessions`), safe immutable SQL helpers (`autobot_try_ts`, `autobot_try_julianday`, `autobot_json_valid`), `_BoundedPgPool` with `statement_timeout`, and `psycopg` `%` literal escaping. |
| **SQLite -> PostgreSQL Migration** | Verified on full production DB | `python -m src.storage.sqlite_to_pg` migrated `logs/autobot.db` (`353,749 canonical_jobs`, `397,272 job_aliases`, `887,713 job_identities`, `352,448 jobs`, `698,565 job_matches`, `5 submitted` applications, `1 uncertain` lock) using native `COPY FROM STDIN` with `0` count mismatches across 54 tables. |
| **Matching & Discovery Queries** | Verified on live PostgreSQL 16.16 & SQLite | Replaced SQLite-only `rowid`, `max(a,b)`, and `bigint = text` (`CAST(j.id AS TEXT)`) across `src/matching/pipeline.py`, `src/api/platform/matching.py`, `src/api/paid_apis/service.py`, `src/discovery/scheduler.py`, and `src/storage/db.py` / `src/storage/auth.py`. |
| **Atomic Daily Limits & Fair Scheduling** | Verified on concurrent PG workers | `pg_advisory_xact_lock(uid)` in `dispatch.reserve()` & `extension.py`; removed global `lane='sender'` cross-user lock in `src/application/reviewed.py` while keeping per-candidate and per-origin safety. Proven with multi-thread race tests at the 1st and 150th slot. |
| **Extension Trust Boundary** | Verified (`400` / `409` / `200` checks) | `src/api/platform/extension.py` enforces centralized `dispatch_attempts` pre-registration at `prepare`, fail-closed signing secrets in strict/production mode, resume hash/version validation, daily capacity checks, confirmation URL/receipt classification (`evidence_level`), and replay blocking. |
| **Security, Erasure & Readiness** | Verified | `cloudflare/src/worker.mjs` fails closed (`503`/`502`). `/api/v1/system/ready` hides host worker details & cross-tenant queue counts from anonymous callers (`src/api/platform/system.py`). `delete_user_account_and_data` (`src/utils/security.py`) purges all tenant DB tables and S3/local object-store files. |
| **CI Pipeline** | Configured & matched locally | `.github/workflows/ci.yml` runs JS checks, live PostgreSQL 16 service container tests, and full `pytest -q`. |

---

## 3. Infrastructure Costs & External Prerequisites
See [cost-and-scalability.md](cost-and-scalability.md) and [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md) for modeled infrastructure tiers.
- **Session expenditure**: `\$0.00` / `₹0` (local Chromium + local SQLite + local disposable PostgreSQL 16.16).
- **Cost per real confirmed application (to date)**: `₹0` local execution (paid cloud browser & managed PG billing have not been enabled).
- **External prerequisites required for public cloud launch**:
  1. Managed PostgreSQL 16+ instance (`>= 15–20 GB` disk to host the ~4.75 GB catalog + indexes; `DATABASE_URL`).
  2. Private Cloudflare R2 / S3-compatible bucket (`AUTOBOT_OBJECT_STORE_*`).
  3. Cloudflare Worker deployment (`AUTOBOT_BACKEND_URL`, `AUTOBOT_SERVICE_TOKEN`, `AUTOBOT_EXTENSION_SECRET`).
  4. Render / Oracle OCI deployment (`deploy/render.yaml`, `deploy/oci-container.json`) running `autobot-api` and `autobot-worker` separately.
  5. Managed browser API credentials (`CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN`) or dedicated Chromium worker VM pool (`AUTOBOT_BROWSER_PROVIDER=chromium`).

---

## 4. Blockers recorded at handoff
1. **Employer anti-bot gates (`reCAPTCHA Enterprise` / `hCaptcha` / `Turnstile` / `DataDome`)**: Live ATS portals in the current catalog embed verification gates that cannot be bypassed automatically. Headless `worker.py` holds them safely (`policy_restriction` / `captcha`); Chrome extension (`apply_type='assisted'`) handles autofill, upload, Pass B verification, and receipt capture cleanly while the user clicks Submit.
2. **External cloud accounts not yet provisioned in this environment**: Live Render/OCI hosts, remote PostgreSQL, Cloudflare R2 credentials, and Cloudflare Browser Rendering tokens have not been connected to a public production host (no infrastructure purchases performed without product owner approval).
3. **1 optional test skip**: Out of 579 tests collected across the full suite under live PostgreSQL, `1` optional non-Postgres dependency check skipped (`578 passed, 1 skipped`).

---

## 5. Smallest Sequence of Actions Required from Product Owner
1. **Continue assisted milestone submissions (optional local target):** Keep `http://127.0.0.1:8002` running, open the pre-verified India roles (`StarTree`, `Karya`, `Energy Exemplar`, `ConnectWise`, `Skild AI`, `epickids`) in Chrome with `extension/` loaded, answer any missing employer-specific questions, and submit directly.
2. **Provision production secrets & PostgreSQL when ready to deploy:** Create a `>= 15 GB` PostgreSQL 16 database + private R2/S3 bucket, set env vars from [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md) in Render (`deploy/render.yaml`) or OCI (`deploy/oci-container.json`), and run `python -m src.storage.sqlite_to_pg --sqlite logs/autobot.db --pg "$DATABASE_URL"`.
3. **Connect Cloudflare Edge:** Set `AUTOBOT_BACKEND_URL` and `AUTOBOT_SERVICE_TOKEN` via `wrangler secret put` in `cloudflare/` and deploy the Worker (`npx wrangler deploy`), keeping `AUTOBOT_LIVE_SEND=0` until first smoke test passes, then enabling `AUTOBOT_LIVE_SEND=1`.
