# AutoBot Acceptance Evidence

**Historical baseline SHA:** `8feb8342e8b57c677a2eed451e77fcdde3d29142`

---

## Independent release audit of `9ce1603`

- The remote CI job exited 127 before collecting tests. [Original GitHub Actions run](https://github.com/vanrajsinh650/AutoBot/actions/runs/52801414993)
- A disposable PostgreSQL 16 cluster reproduced concurrent active claims on a shared origin. Regression coverage holds the first transaction open while attempting the second claim. Separate PostgreSQL reservation races exercise the first slot and the last slot of a 150-attempt day.
- A consistent SQLite backup migrated into a separate PostgreSQL database. All 54 checked tables had equal counts, including 353,749 canonical jobs. All five submitted application identities and the single uncertain job lock matched.
- Chromium registration, profile navigation and tracker navigation ran against the PostgreSQL-backed API with strict authentication and live sending disabled. Desktop and mobile layout widths were 1280/1280 and 390/390, with zero page errors or HTTP 5xx responses during those interactions.
- The candidate tracker contains five distinct assisted Greenhouse posting URLs. All five receipt texts match their stored digests and job-specific confirmation paths. Records 4113, 4114 and 4117 have queue attempt IDs different from their dispatch journal IDs. All five have a submitted journal event. None has a saved proof screenshot, and the historical snapshots omit the newer confirmation URL and evidence-level fields. Preserve the originals and reconcile the three discrepancies against candidate-held employer acknowledgements. No employer inbox or ATS-side record was available for independent comparison.
- The release candidate passed 22 targeted PostgreSQL, concurrency, receipt and architecture tests in 19.20 seconds. The complete local suite passed 580 tests in 301.61 seconds, with 8 warnings and one skip for a dashboard not listening on the default port. That skipped eight-view Chromium dashboard test passed separately against a disposable running instance in 3.72 seconds.
- No new applications were sent. Browser fixtures, reservation races and the 150-item benchmark contribute zero employer submissions. The earlier operator's records do not establish an unattended daily throughput rate.

## Historical results reported by the original operator

## 1. Automated Regression Suite Results (Executed with Live PostgreSQL 16.16)
Executed immediately after the final code & test edits against a freshly initialized disposable PostgreSQL 16.16 server (`DATABASE_URL=postgresql://autobot_staging@127.0.0.1:55432/autobot_staging`):
- **Syntax & Hygiene Checks:**
  - `git diff --check`: clean (`0` errors)
  - `node --check extension/content.js extension/background.js extension/popup.js`: clean
- **Full Pytest Suite (`.venv/bin/pytest -q`):**
  - **`578 passed, 1 skipped, 8 warnings in 337.44s (0:05:37)`**
- **Targeted Live PostgreSQL, Concurrency, Extension & Architecture Suite (`20 passed in 14.59s`):**
  - `tests/test_postgres_production.py` (`4 passed`):
    - SQLite dialect & security fail-closed extension secret enforcement
    - Readiness privacy (hiding worker PIDs & global queue totals from anonymous callers)
    - Full 55-table / column validation + reproducible SQLite->PG migration preserving `uncertain` locks
    - End-to-end PG multi-user registration, session validation, resume upload, `seq_id` batched `process_search`, `ranked_portals`, fair `claim()` while User 1 sits in `waiting_email_code`, multi-thread daily limit (`1` winning, `1` blocked via `pg_advisory_xact_lock`), and complete account deletion (PostgreSQL rows + private object store).
  - `tests/test_staging_live_postgres.py` (`4 passed`): live PostgreSQL `version()` proof, `FOR UPDATE SKIP LOCKED` race exclusivity, and expired lease recovery.
  - `tests/test_extension_and_phase5.py` (`3 passed`): Chrome extension CORS allowlist, weak receipt rejection (`400`), forged unrecorded attempt rejection (`409`), confirmation sync without double-counting automatic submissions, `ats_job_id` lookup beyond `LIMIT 25`, and India screening key variants.
  - `tests/test_final_production_architecture.py` (`9 passed`): Cloudflare fail-closed Worker tests, R2/S3 SigV4 mock transport, `Pass B` destination mismatch check, `150`-application capacity benchmark + blocked `151st` check, and Playwright two-account strict-auth UI isolation + restart persistence.

---

## 2. Production Database SQLite-to-PostgreSQL 16.16 Migration Proof
Command executed on the live `logs/autobot.db` (`~4.75 GB` local catalog):
```bash
.venv/bin/python -m src.storage.sqlite_to_pg --sqlite logs/autobot.db --pg postgresql://autobot_staging@127.0.0.1:55433/autobot_staging --batch-size 5000
```
- **Duration:** `3m 01s` (`exit 0`, native PostgreSQL `COPY FROM STDIN`)
- **Schema Verification:** `ok: true`, `table_count: 55`, `missing_tables: []`, `missing_canonical_columns: []`
- **Row Count Parity (`mismatches: {}` across 54 data tables):**
  - `canonical_jobs`: `353,749` (`OPEN / FORM_VERIFIED`: `329,622`, `CLOSED / EXPIRED`: `18,016`)
  - `canonical_job_sources`: `353,999`
  - `job_aliases`: `397,272`
  - `job_identities`: `887,713`
  - `jobs`: `352,448`
  - `job_matches`: `698,565`
  - `companies`: `145,548` | `ats_boards`: `149,037` | `job_sources`: `118,581`
  - `application_forms`: `354,045` | `verification_history`: `723,875`
  - `uncertain_locks`: `{"sqlite": 1, "postgres": 1}`
  - `submitted_applications`: `{"sqlite": 5, "postgres": 5}`

---

## 3. Real Employer-Confirmed Applications vs. Automatic Attempts

### Confirmed Employer Receipts (`user_id = 31`, Local Visible Chromium + Extension `assisted`)
| App ID | Company | Role | Location | Mode (`apply_type`) | Confirmed At (UTC) | Verified Employer Receipt |
|---:|---|---|---|---|---|---|
| `4113` | Enterpret | `[Backend, Onsite] Software Engineering Intern` | Bengaluru, Onsite | `assisted` | `2026-12-30 12:49:07` | `Thank you for applying · /enterpret/jobs/7847134003/confirmation` |
| `4114` | Enterpret | `Machine Learning Intern` | Bengaluru | `assisted` | `2026-12-30 12:49:24` | `Thank you for applying · /enterpret/jobs/7723230003/confirmation` |
| `4115` | Emergent Labs | `Software Development Engineer in Test (SDET)` | Bengaluru | `assisted` | `2026-12-30 12:49:31` | `Thank you for applying · /emergentlabsinc/jobs/4457197009/confirmation` |
| `4116` | RZR Global Inc. | `Associate Analyst` | Bangalore, Karnataka India | `assisted` | `2026-12-30 12:50:15` | `Thank you for applying · /rzr/jobs/4383242009/confirmation` |
| `4117` | Deliveroo | `Software Engineer- (Market Accelerator)` | Hyderabad, India | `assisted` | `2026-12-30 13:14:24` | `Thank you for applying · /deliveroo/jobs/8456045/confirmation` |

### Live Dashboard Breakdown (`GET /api/v1/applications/reviewed` on `:8002`)
- `automatically_submitted`: `0` (verified `0` double-counting after assisted completions)
- `assisted_submitted`: `5`
- `confirmed`: `5`
- `verification_required`: `3`
- `missing_candidate_info`: `5`
- `employer_blocked`: `0`
- `unsupported_form`: `17`
- `validation_error`: `0`
- `uncertain`: `1` (pre-existing lock on `bottomlinetechnologies/8860069002`, preserved)

### Observed Failure Reasons & ATS Audit (`user_id = 31` Queue + Live Catalog Probe)
- `application_queue` state/reason counts (`60` active/historical rows):
  - `manual` (`""`): `12` | `manual` (`closed`): `6` | `manual` (`eligibility_unknown`): `4` | `manual` (`policy_restriction`): `4` (cross-host `boards.greenhouse.io` JSON POST) | `manual` (`unsupported_widget`): `3` | `manual` (`captcha`): `2`
  - `cancelled` (`ineligible`): `9` | `cancelled` (`skipped_by_user`): `1`
  - `review` (`consent_needed`): `3` | `review` (`missing_answer`): `3`
  - `queued` (`""`): `7` | `submitted` (`confirmed`): `5` | `uncertain` (`""`): `1`
- Live India/Remote ATS CAPTCHA Audit:
  - `Greenhouse`: `5,224` open listings embed Google Invisible `reCAPTCHA Enterprise` (`https://www.recaptcha.net/recaptcha/enterprise.js`, `GOOGLE_RECAPTCHA_INVISIBLE_KEY`).
  - `Lever`: `150/150` India/Remote `/apply` pages scanned (`0` CAPTCHA-free `<form>` pages; gated by `hCaptcha`).
  - `Ashby` (`1,116`), `Workable` (`331`), `SmartRecruiters` (`607`): gated by `reCAPTCHA`, Cloudflare `Turnstile`, or custom SPA/anti-bot controls.
  - `Pinpoint` (`davies`, `42` Pune roles): CAPTCHA-free (`caps=0`), but rejected safely during inspection due to unlabeled personal inputs (`address1`, `postcode`, `date_of_birth`) and unverified required fields.

---

## 4. Manual Browser Verification Evidence
- **Live Dashboard Visual & Functional Inspection (`http://127.0.0.1:8002/#review-queue`):**
  - Verified desktop (`1280x800`) and mobile (`390x844`) viewports in Chromium: `scrollWidth <= innerWidth` (`overflow=False`), `0` page console errors, `0` failed asset/API requests, displaying accurate live counts (`4 of 150 verified today`, updated to `5` after Deliveroo confirmation).
- **Two-Account Strict-Auth Chromium UI Journey:**
  - Verified in automated Playwright test `test_two_account_strict_auth_isolation_and_restart_persistence_ui` (passes with strict auth enabled across fresh app restarts with zero cross-tenant leakage).
- **Visible Chromium + MV3 Extension End-to-End Execution (`DISPLAY=:0`):**
  - Verified real S3 resume upload (`Vanraj.pdf`), React-Select dropdown selection (`Country*`, `Location (City)*`), phone dial-code Pass B readback verification (`0` mismatches), and automatic `/confirmation` DOM & URL receipt sync for all `5` confirmed applications above.
