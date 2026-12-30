# AutoBot Production Runbook

## 1. Service Topology & Deployment Manifests
AutoBot separates its static edge gateway, stateless Python API, persistent execution worker, discovery scheduler, PostgreSQL database, private S3/R2 object store, managed browser runtime, and Groq LLM client:

| Component | Entrypoint / Artifact | Target Host |
|---|---|---|
| Cloudflare Edge Proxy & Static UI | `cloudflare/src/worker.mjs`, `cloudflare/wrangler.jsonc` | Cloudflare Workers (`ASSETS` + fail-closed `AUTOBOT_BACKEND_URL` HTTPS proxy) |
| API Server (`autobot-api`) | `python -m src.web.server` | Render / OCI (`Dockerfile`, `deploy/render.yaml`, `deploy/oci-container.json`) |
| Application Worker (`autobot-worker`) | `python -m src.application.worker` | Render Background Worker / OCI Container (`AUTOBOT_BROWSER_PROVIDER=cloudflare` or `chromium`) |
| Discovery Scheduler | Embedded in API (`_start_scheduler`) or `deploy/autobot-discovery.service` | Dedicated process or API leader (`AUTOBOT_DISABLE_SCHEDULER=0`) |
| Primary Database | `AUTOBOT_STORAGE_BACKEND=postgres`, `DATABASE_URL` | Managed PostgreSQL 16+ (55 tables, 58+ indexes via `src/storage/pg_compat.py`) |
| Private Object Store | `AUTOBOT_OBJECT_STORE_BACKEND=s3` | Cloudflare R2 / OCI Object Storage / AWS S3 (`resumes/`, `proofs/`) |
| Browser-Assisted Client | `extension/` (MV3) | Candidate Chrome/Chromium browser connecting via Bearer token to API `/api/v1/extension/*` |

## 2. Required Production Environment Variables
Never commit secrets or set `AUTOBOT_STRICT_AUTH=0` in production (`server.py` automatically blocks local zero-login whenever `AUTOBOT_ENV=production`, `AUTOBOT_STORAGE_BACKEND=postgres`, `RENDER`, `FLY_APP_NAME`, or `OCI_RESOURCE_PRINCIPAL_VERSION` is set).

- `AUTOBOT_ENV=production`
- `AUTOBOT_HOST=0.0.0.0`
- `PORT=8000`
- `AUTOBOT_STRICT_AUTH=1`
- `AUTOBOT_STORAGE_BACKEND=postgres`
- `DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DBNAME?sslmode=require`
- `AUTOBOT_PG_POOL_SIZE=20` (optional; default `20`)
- `AUTOBOT_PG_STATEMENT_TIMEOUT_MS=30000` (optional; default `30000`)
- `AUTOBOT_OBJECT_STORE_BACKEND=s3`
- `AUTOBOT_OBJECT_STORE_ENDPOINT=https://<account>.r2.cloudflarestorage.com`
- `AUTOBOT_OBJECT_STORE_BUCKET=<private-bucket>`
- `AUTOBOT_OBJECT_STORE_ACCESS_KEY=...`
- `AUTOBOT_OBJECT_STORE_SECRET_KEY=...`
- `AUTOBOT_OBJECT_STORE_REGION=auto`
- `AUTOBOT_EXTENSION_SECRET=<32+ byte random hex>` (required; fail-closed in production)
- `AUTOBOT_SERVICE_TOKEN=<32+ byte random hex>` (Cloudflare Worker `X-AutoBot-Service-Token`; never grants user impersonation)
- `AUTOBOT_BROWSER_PROVIDER=cloudflare` (or `browserbase` / local `chromium`)
- `CLOUDFLARE_ACCOUNT_ID=...`, `CLOUDFLARE_API_TOKEN=...`
- `GROQ_API_KEY=...`, `GROQ_MODEL=openai/gpt-oss-20b`, `GROQ_FALLBACK_MODEL=openai/gpt-oss-120b`
- `AUTOBOT_REVIEWED_APPLY=1`
- `AUTOBOT_LIVE_SEND=0` (keep `0` until authorized smoke tests pass, then set `1`)

Cloudflare Worker secrets (`wrangler secret put` in `cloudflare/`):
- `AUTOBOT_BACKEND_URL=https://<api-domain>` (HTTPS strictly enforced)
- `AUTOBOT_SERVICE_TOKEN=<same value as API AUTOBOT_SERVICE_TOKEN>`

## 3. SQLite-to-PostgreSQL Migration & Rollback
### Initial / Reproducible Migration

Stop all writers before the cutover and use an empty destination. Keep the original SQLite database and its WAL together. Make a consistent snapshot using the SQLite backup API and use that same file for migration and verification.
```bash
# Back up local SQLite database first
umask 077
mkdir -p "$HOME/.local/share/autobot/backups"
snapshot_dir=$(mktemp -d "$HOME/.local/share/autobot/backups/cutover-XXXXXXXX")
sqlite3 logs/autobot.db ".backup '$snapshot_dir/source.db'"

# Migrate schema, catalog (~353k canonical jobs), users, resumes, queue & uncertain locks cleanly
.venv/bin/python -m src.storage.sqlite_to_pg \
  --sqlite "$snapshot_dir/source.db" \
  --pg "$DATABASE_URL" \
  --batch-size 5000

# Verify row counts, schema parity (55 tables), uncertain locks, and submitted applications
.venv/bin/python -m src.storage.sqlite_to_pg \
  --sqlite "$snapshot_dir/source.db" \
  --pg "$DATABASE_URL" \
  --verify-only
```

Check that verification reports equal table counts and identity parity for both submitted applications and uncertain locks. Supply the candidate files to the private object store and verify a resume download and proof retrieval through the authenticated API. A database copy transfers metadata only.

### Safe Rollback Procedure
1. Pause live sending immediately (`AUTOBOT_LIVE_SEND=0` or per-user `paused = 1` via `/api/v1/applications/reviewed`).
2. Stop `autobot-worker` so no new attempts or claims are initiated.
3. Revert Cloudflare `AUTOBOT_BACKEND_URL` or roll back `autobot-api` container tag in Render/OCI.
4. Preserve PostgreSQL `dispatch_attempts`, `application_queue` (`uncertain` locks), and `applications` snapshots before any repair—never delete or retry `uncertain` rows until reconciled with the employer portal.

## 4. Health & Readiness Verification
- **Public probe (`GET /api/v1/system/ready`, `/readyz`, `/healthz`)**: Checks live PostgreSQL `SELECT 1`, private object store roundtrip (`health_check`), browser provider configuration, and worker heartbeat freshness (`90s` window). Returns `200` when ready or `503` when degraded. Does **not** expose internal worker host list or cross-tenant queue metrics to anonymous callers.
- **Ops probe**: Use an admin session or send a separate `X-AutoBot-Ops-Token: $AUTOBOT_OPS_TOKEN` directly to the backend to receive `checks.worker.workers` and `checks.queue` (`queued`, `review`, `uncertain`, `stale_leases`).
- Set `AUTOBOT_REQUIRE_WORKER_HEARTBEAT=1` on orchestrators where API readiness must gate on an active background worker heartbeat.

Before enabling live sending, deploy the same tested image to the API and worker. For OCI, replace the sample image URL and supply tenancy-specific placement, networking and secrets. Exercise registration, resume retrieval, queue access and the worker heartbeat on the deployed service. Record the deployed image digest and the smoke-test result.

## 5. Chrome Extension Operations
1. Configure the Worker variable `AUTOBOT_EXTENSION_ORIGIN` to the installed client’s exact `chrome-extension://<32-character-id>` origin. Load `extension/` unpacked (or distributed CRX) in Chrome/Chromium.
2. In production, configure the API URL + sign in via AutoBot email/password (`POST /api/v1/auth/login`)—never enable `AUTOBOT_STRICT_AUTH=0` on public hosts.
3. Open a verified employer ATS form -> click **Inspect & Fill** -> verify Pass B shows `0` mismatches -> complete any employer-required `reCAPTCHA` / verification check and click Submit -> confirmation receipt syncs once via central `dispatch_attempts` verification (`apply_type='assisted'`).

## 6. Local Single-User Mode (Loopback Development Only)
```bash
PYTHONPATH=. AUTOBOT_STRICT_AUTH=0 AUTOBOT_LOCAL_REVIEWED=1 AUTOBOT_LOCAL_USER_ID=31 \
AUTOBOT_LIVE_SEND=0 AUTOBOT_REVIEWED_APPLY=1 EMAIL_ENABLED=0 \
.venv/bin/python -u -m src.application.local --port 8002
```
