# AutoBot v2 — Local Staging Environment (Pilot Backend)

This document describes the opt-in local staging setup for the 1,000–2,000-user
pilot: a Postgres-backed staging backend plus one tested end-to-end workflow
(**candidate verified facts → match synthetic job → durable draft queue → read
draft back**).

**Safety model (non-negotiable, enforced in code and tests):**

- The hosted workflow stays **find → rank → draft → candidate review →
  candidate submits manually**. Nothing auto-submits.
- Legacy auto-apply routes (`/api/portals/apply`, `/api/portals/apply-direct`,
  `/api/application/direct-apply`, `/api/run`, `/api/application/submit-external`)
  return **409 REVIEW_ONLY** and are covered by regression tests.
- The staging worker is **offline**: it never contacts employers, opens
  browsers, or calls LLM providers. It produces clearly-labelled synthetic
  drafts (`generated_by: "staging-synthetic-worker"`).
- Unknown candidate facts stay **blank** in every draft.
- SQLite remains the default backend. The existing `data/` SQLite database is
  never touched by staging mode.
- Staging Postgres is **loopback-bound only** (`127.0.0.1:55432`) with
  synthetic credentials. No real resumes, browser profiles, cookies, tokens,
  or application logs are read or transmitted.

---

## 1. Prerequisites

| Requirement | Notes |
|---|---|
| Docker + Docker Compose v2 | For the staging Postgres container |
| Python venv | `.venv/` with project dependencies |
| `psycopg[binary]` | Postgres driver, only needed for live staging: `pip install "psycopg[binary]"` |

> **Note:** In environments without Docker/Postgres, the staging code and its
> offline test suite still run (the tests simulate Postgres with the isolated
> SQLite test DB). Only the *live* Postgres integration check requires Docker.

## 2. Environment variables

Copy `.env.example` and adjust. Staging is **opt-in** — a stray `AUTOBOT_PG_DSN`
alone never redirects writes off SQLite; `AUTOBOT_STORAGE_BACKEND=postgres`
(or the `--staging` flag) is required.

```bash
AUTOBOT_STORAGE_BACKEND=postgres        # required to enable staging
AUTOBOT_STRICT_AUTH=1                   # server-derived auth context (no local-admin fallback)
AUTOBOT_PG_HOST=127.0.0.1
AUTOBOT_PG_PORT=55432
AUTOBOT_PG_DB=autobot_staging
AUTOBOT_PG_USER=autobot_staging
AUTOBOT_PG_PASSWORD=staging_local_only # synthetic; override in .env, never commit real secrets
# AUTOBOT_PG_DSN=postgresql://autobot_staging:staging_local_only@127.0.0.1:55432/autobot_staging
```

## 3. Start / migrate / run / stop

All commands run from the repository root.

### 3.1 Start the staging Postgres (loopback only)

```bash
docker compose --profile staging up -d
docker compose --profile staging ps          # wait for "healthy"
```

### 3.2 Apply versioned staging migrations (idempotent)

```bash
.venv/bin/python main.py --staging --staging-migrate
```

Applies the 5 versioned migrations (`staging_candidate_facts`,
`staging_job_matches`, `draft_requests`, `draft_queue`, `draft_results`) and
exits. Safe to re-run — migrations are tracked in `staging_schema_migrations`.

### 3.3 Run the durable draft worker (offline, review-only)

```bash
.venv/bin/python main.py --staging --staging-worker
```

Leases queued draft requests, generates synthetic drafts, and completes them.
Restart-safe: a crashed worker's leased items are reclaimed after the lease
expires (60 s default). Bounded retries (3 attempts) then a clear `failed`
state — retries never duplicate a draft or reset review.

### 3.4 Run the staging dashboard server

```bash
.venv/bin/python main.py --staging                 # 127.0.0.1:8000
.venv/bin/python main.py --staging --port 8080     # custom port
```

On startup the server validates staging connectivity, applies migrations, and
registers the staging routes (only when `AUTOBOT_STORAGE_BACKEND=postgres`).

### 3.5 Stop (data is preserved)

```bash
# Stop the worker/server with Ctrl+C, then:
docker compose --profile staging down
```

> ⚠ **Never run `docker compose down -v`** — that deletes the `staging_pg_data`
> volume and the staging database. Plain `down` keeps all data.

## 4. Staging API (server-derived auth context)

User context comes from the validated session token (server-derived), **never**
from the request body. Under `AUTOBOT_STRICT_AUTH=1`, requests without a valid
Bearer token get **401**.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/staging/drafts` | Enqueue a draft request (idempotent) |
| GET | `/api/staging/drafts` | List the caller's queue |
| GET | `/api/staging/drafts/{queue_id}` | Read one draft (owner only; 404 otherwise) |

Enqueue body:

```json
{
  "job_stable_id": "job-123",
  "draft_type": "cover_letter",
  "profile_version": "1",
  "payload": {"title": "Data Engineer", "company": "Synthetic Corp", "location": "Remote"}
}
```

Idempotency key = `sha256(user_id | job_stable_id | profile_version |
draft_type)`. Re-enqueueing the same request returns the existing row
(`status: "duplicate"`, same `queue_id`) — no duplicate work.

## 5. Tests

```bash
# Staging vertical slice (offline; simulates Postgres with the isolated test DB)
.venv/bin/python -m pytest tests/test_staging_workflow.py -q

# Safety regressions (review-only gates, no auto-apply)
.venv/bin/python -m pytest tests/test_review_only_launch.py -q

# Both together
.venv/bin/python -m pytest tests/test_staging_workflow.py tests/test_review_only_launch.py -q

# Live Postgres integration (needs a running Postgres; see section 7)
bash scripts/run_live_pg_test.sh
```

The staging suite covers: route registration only under the staging backend,
auth-required enqueue, end-to-end enqueue → worker → read-back, idempotency,
cross-user isolation (two synthetic candidates, server-derived auth), worker
stop/recovery via lease expiry, bounded retries, a socket guard proving the
worker never contacts employers, legacy auto-apply routes blocked (409), and
the normal SQLite flow remaining unchanged. The live Postgres suite
(`tests/test_staging_live_postgres.py`) additionally proves the
Postgres-specific concurrency paths against a real server — see section 7.

## 6. Load-test recipe (synthetic records, 3–5 req/s burst)

> **Run this only against the local staging Postgres — never production, never
> real employers.** All records are synthetic.

1. **Seed synthetic candidates and jobs** (start with 2 candidates, 20 jobs):

   ```bash
   # Create two synthetic candidates via the auth API (or src.storage.auth.create_user)
   # Seed synthetic job rows into staging_job_matches with stable ids job-load-0001..0020
   ```

2. **Burst enqueue at 3–5 req/s** (example with `hey` or a small script):

   ```bash
   # 3 req/s for 60s against the staging server
   hey -n 180 -q 3 -m POST \
     -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"job_stable_id":"job-load-0001","draft_type":"cover_letter","profile_version":"1"}' \
     http://127.0.0.1:8000/api/staging/drafts
   ```

   Vary `job_stable_id` across the seeded jobs so idempotency keys differ;
   re-run the same burst to verify duplicates return the same `queue_id`
   without creating new rows.

3. **Run the worker** while enqueuing, then verify every item reaches
   `completed` (or `failed` after bounded retries) and that read-back returns
   the synthetic draft.

4. **Measure** enqueue latency (p50/p95), worker throughput (items/min), and
   queue depth over time. Record only results you actually measured.

5. **Scale gradually**: 3–5 req/s → 10 req/s → 25 req/s. Do **not** jump to
   10k/100k stages; those are out of scope for this milestone.

## 7. Live Postgres integration (verified)

The Postgres-specific concurrency paths are now covered by a live integration
test, `tests/test_staging_live_postgres.py`, which runs only against a real
PostgreSQL server and proves what the offline SQLite-simulated suite cannot:

- the connection is genuinely Postgres (`version()`, `pg_type`), not SQLite;
- two workers cannot both claim the same draft — a deterministic
  `FOR UPDATE SKIP LOCKED` lock test plus a real two-thread race;
- a second worker reclaims an expired lease and completes the draft exactly
  once (one queue row, one result, two attempts — no duplicate).

The tests auto-skip when Postgres is unreachable (so the offline suite stays
green) and refuse non-loopback hosts unless `AUTOBOT_PG_LIVE_ALLOW_REMOTE=1`.

Run them against the section 3 container, or any Postgres via `AUTOBOT_PG_*`:

```bash
# Easiest: the helper manages a disposable user-space PostgreSQL
# (no Docker, no sudo) and runs the live tests:
bash scripts/run_live_pg_test.sh

# Or against the docker compose staging Postgres (credentials from .env):
docker compose --profile staging up -d
AUTOBOT_PG_HOST=127.0.0.1 AUTOBOT_PG_PORT=55432 \
AUTOBOT_PG_DB=autobot_staging AUTOBOT_PG_USER=autobot_staging \
AUTOBOT_PG_PASSWORD=<matches the container> \
  .venv/bin/python -m pytest tests/test_staging_live_postgres.py -v
```

Verified passing against PostgreSQL 16.16.

## 8. Next steps (out of scope for this milestone)

- Backups/restore drill for `staging_pg_data` (and the SQLite `data/` dir).
- Monitoring/alerting: queue depth, failed-draft rate, lease-expiry count.
- Higher-load testing (10 req/s → 25 req/s → pilot-scale) with measured results.
- Wire the staging draft queue to the real (review-only) draft generation path
  once the synthetic handler has proven the queue end to end.
- Decide the production backend story (managed Postgres vs. SQLite+replicas)
  before the pilot opens.