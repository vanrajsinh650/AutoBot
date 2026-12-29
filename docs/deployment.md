# AutoBot Production Deployment Guide

## Architecture
- **Frontend Gateway**: Cloudflare Workers + Static Assets (`cloudflare/src/worker.mjs`, `cloudflare/public/`). Fails closed (`503` / `502`) when `AUTOBOT_BACKEND_URL` is absent or unreachable; no anonymous or shared admin workspace runs on the Edge.
- **API Service (`autobot-api`)**: `python -m src.web.server` binding to `AUTOBOT_HOST` (`0.0.0.0` in production) and `PORT` (default `8000`). Health / readiness check at `GET /api/v1/system/ready` (plus `/readyz`, `/healthz`).
- **Worker Service (`autobot-worker`)**: Separate process `python -m src.application.worker` running sender, inspector, heartbeat (`worker_heartbeats`), and continuous automatic queue replenishment lanes.
- **Database**: Managed PostgreSQL (`AUTOBOT_STORAGE_BACKEND=postgres`, `DATABASE_URL`) running the complete production schema via `src/storage/pg_compat.py` with `FOR UPDATE SKIP LOCKED` multi-worker concurrency.
- **Private Object Storage**: S3-compatible private bucket (`AUTOBOT_OBJECT_STORE_BACKEND=s3`, Cloudflare R2 / OCI Object Storage / AWS S3) storing resumes and screenshot proofs (`resumes/...`, `proofs/...`).
- **Managed Browser**: Cloudflare Browser Run (`AUTOBOT_BROWSER_PROVIDER=cloudflare`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`) or Browserbase (`AUTOBOT_BROWSER_PROVIDER=browserbase`), acquiring isolated per-task sessions and closing them immediately on completion so idle sessions never incur billing.
- **AI Extraction & Question Interpretation**: Groq (`GROQ_API_KEY`, primary `openai/gpt-oss-20b`, fallback `openai/gpt-oss-120b`).

## Required Environment Secrets
- `AUTOBOT_SERVICE_TOKEN`: Shared secret between Cloudflare proxy and Python API (`X-AutoBot-Service-Token`, paired with a verified candidate session cookie/bearer token; never grants user-ID impersonation).
- `DATABASE_URL`: Managed PostgreSQL connection string.
- `AUTOBOT_OBJECT_STORE_ENDPOINT`, `AUTOBOT_OBJECT_STORE_BUCKET`, `AUTOBOT_OBJECT_STORE_ACCESS_KEY`, `AUTOBOT_OBJECT_STORE_SECRET_KEY`: Private S3/R2 bucket credentials.
- `GROQ_API_KEY`: Groq API key.
- `CLOUDFLARE_ACCOUNT_ID` & `CLOUDFLARE_API_TOKEN`: For Browser Run CDP sessions.
- `AUTOBOT_LIVE_SEND`: Keep `0` during dry-run/review verification; set `1` only when explicitly enabling real authorized sends.

## Deploying Separate Services (Render / OCI)
1. Deploy both `autobot-api` and `autobot-worker` from `Dockerfile` using `deploy/render.yaml` or `deploy/oci-container.json`.
2. Configure secrets in Render / OCI (never commit secrets).
3. Set `AUTOBOT_BACKEND_URL=https://<your-api-host>` and `AUTOBOT_SERVICE_TOKEN` in Cloudflare Workers, then run `npx wrangler deploy` from `cloudflare/`.
