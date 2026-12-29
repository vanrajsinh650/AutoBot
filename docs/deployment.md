# AutoBot Production Deployment Guide

## Architecture
- **Frontend**: Cloudflare Workers + Assets (`cloudflare/src/worker.mjs`, `cloudflare/public/`).
- **Execution Backend**: Python (`Dockerfile`, `src/web/server.py`, `src/application/worker.py`) hosted on Render (`deploy/render.yaml`) or Oracle OCI Container Instances (`deploy/oci-container.json`).
- **Durable Storage**: PostgreSQL (`AUTOBOT_STORAGE_BACKEND=postgres`, `DATABASE_URL`) — never rely on Render's ephemeral disk for resumes, proofs, or queue state.
- **Managed Browser**: Cloudflare Browser Run (`AUTOBOT_BROWSER_PROVIDER=cloudflare`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`), with local Playwright (`chromium`) for development/testing and Browserbase (`browserbase`) adapter ready.
- **AI Extraction & Question Interpretation**: Groq (`GROQ_API_KEY`, primary `openai/gpt-oss-20b`, fallback `openai/gpt-oss-120b`).

## Required Environment Secrets
- `AUTOBOT_SERVICE_TOKEN`: Shared secret between Cloudflare proxy and Python backend (`X-AutoBot-Service-Token` header on proxy requests, paired with the end user's authenticated session cookie/bearer token; never grants user-ID impersonation).
- `DATABASE_URL`: Managed PostgreSQL connection string.
- `GROQ_API_KEY`: Groq API key.
- `CLOUDFLARE_ACCOUNT_ID` & `CLOUDFLARE_API_TOKEN`: For Browser Run CDP sessions.
- `AUTOBOT_LIVE_SEND`: Keep `0` during dry-run/review verification; set `1` only when explicitly enabling real authorized sends.

## Deploying Cloudflare Frontend
```bash
cd cloudflare
npx wrangler deploy
```

## Deploying Python Backend (Render or OCI)
1. Build and push the Docker image from `Dockerfile` (or point Render at `deploy/render.yaml`).
2. Configure all secret environment variables in the Render / OCI dashboard (never commit secrets).
3. Run PostgreSQL migrations on startup (`AUTOBOT_STORAGE_BACKEND=postgres` automatically applies `src/storage/staging_migrations.py` v1–v6).
4. Start the worker lane (`python -m src.application.worker`) alongside the API process (`python -m src.web.server`).
