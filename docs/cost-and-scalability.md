# AutoBot Cost & Scalability Model (Measured Baseline)

## 1. Measured Unit Workloads

| Component | Measured Observation | Notes |
|---|---|---|
| Canonical ATS DB footprint | `4,745.43 MB` (~4.75 GB on SQLite incl. 269,039 open verified jobs + WAL) | Shared centrally across all users (never duplicated per user). Exceeds free/starter 250 MB–1 GB managed PostgreSQL tiers immediately. |
| Groq LLM inference (`openai/gpt-oss-20b`) | `292` prompt + `348` completion tokens, `1.54 s` latency, `\$0.000305` / uncached call | Layers 1–3 resolve deterministic profile/resume/saved answers at `\$0`; response caching avoids repeat calls per employer wording. |
| Queue & state machine throughput | `150` authorized mock applications queued/reserved/confirmed in `4.99 s` (`33.3 ms/app`) | Measured against SQLite in `tests/test_final_production_architecture.py`. |
| Browser automation session (Chromium) | `9.30 s` cold browser+dashboard nav (`69 ms` form fill; `0.4 s` worker post-fill submit in Playwright test) | Cold remote ATS form inspection + fill + upload + receipt wait averages `~10–15 s` active browser time per attempt. |
| Real employer confirmations to date | `0` confirmed (`AUTOBOT_LIVE_SEND=0`) | **Measured cost per real employer-confirmed application: `N/A`** (must remain `N/A` until `> 0` real confirmations exist). |

> **Why a \$5 starter plan does not provide unlimited browser capacity:** Starter PaaS/Edge plans typically bundle ~256–512 MB RAM and 250 MB–1 GB DB storage and **zero** Chromium capacity or strict wall-clock limits (10 min browser/month on free tiers; `\$0.09/browser-hr` beyond free quota on Cloudflare Browser Rendering). At 150 active browser runs/day (`~12.5–18.75` browser-hours/month for a max-quota user), one heavy user alone exhausts starter free browser quotas in < 2 days.

---

## 2. Workload Assumptions for Monthly Active Users (MAU)

To avoid under-sizing or hand-waving capacity:
- **Catalog storage (shared):** ~5 GB base (270k jobs + indexes) + ~20 MB/month net growth with expiry pruning.
- **Per-user storage:** ~1.5 MB resume/facts/queue rows + ~3 MB proof screenshots/resumes in private S3/R2 object storage per active user (`~4.5 MB/user/mo`).
- **Two utilization bands modeled per MAU:**
  - **Realistic active usage:** average `15` applications/day across active days (`~300` applications/MAU/month -> `~1.04` browser-hours/MAU/month at `12.5 s/attempt`).
  - **Max-quota ceiling (150/day):** `4,500` applications/MAU/month -> `~15.6` browser-hours/MAU/month.

---

## 3. Lowest-Cost Reliable Architecture by Scale

### Starting Point (1–100 MAU — Pilot / Launch)
- **Frontend Edge:** Cloudflare Workers Static Assets (`\$5/mo` Workers Paid, fail-closed proxy).
- **API + Worker Compute:** 1× Oracle OCI `E4.Flex` / ARM A1 VM or Render Starter API (`\$7/mo`) + dedicated worker container (4 GB RAM / 2 vCPU VPS e.g. Hetzner/OCI `\$12–20/mo` running **self-hosted Playwright Chromium workers** to avoid `\$0.09/hr` cloud browser markup when volume grows, OR Cloudflare Browser Run for spiky low volume).
- **Database:** Managed PostgreSQL with `>= 10–15 GB` disk (e.g., Supabase Pro / Render Postgres Basic 16 GB / self-managed PG on NVMe VPS: `\$15–25/mo` — starter `\$5` DB cannot fit the 4.75 GB job catalog!).
- **Object Storage:** Cloudflare R2 (`\$0.015/GB-mo`, zero egress): `< \$1/mo`.
- **Groq API (`gpt-oss-20b`):** Assuming ~1 uncached LLM fallback per 3 new forms (`100` calls/MAU/mo at `\$0.000305`): `~ \$3/mo` at 100 MAU (realistic) or `~ \$15–45/mo` at max-quota ceiling.

| Scale Tier | Monthly Apps (Realistic / Max Ceiling) | Recommended Lowest-Cost Reliable Architecture | Estimated Monthly Infra + Browser + LLM Cost |
|---|---|---|---|
| **100 MAU** | `30k` / `450k` | Cloudflare Edge (`\$5`) + API (`\$7`) + 1–2 dedicated Chromium Worker nodes (`\$20`, `2–4 vCPU`, `4–8 GB RAM`) + PG 20 GB (`\$25`) + R2 (`\$1`) + Groq (`\$3–\$45`) | **~\$61/mo** realistic (or **~\$103/mo** at 100% 150/day quota via self-hosted Chromium; **~\$155/mo** if Cloudflare Browser Run `@ \$0.09/hr` instead of self-hosted Chromium) |
| **1,000 MAU** | `300k` / `4.5M` | Cloudflare Edge + 2× Autoscale API (`\$30`) + Chromium Worker pool (`\$120`–`\$250`, 4–12 workers @ 2 vCPU/4 GB) + Managed PG 4 vCPU / 16 GB RAM / 50 GB (`\$95`) + R2 (`\$3`) + Groq (`\$30–\$300`) | **~\$280/mo** realistic (self-hosted workers) / **~\$1,800+/mo** at full 150/day ceiling if all browser hours run on cloud Browser-as-a-Service (`~15,600` hrs × `\$0.09`) |
| **10,000 MAU** | `3M` / `45M` | Load-balanced API cluster (`\$150`) + Spot/Preemptible Chromium Autoscaling Pool (30–200 workers, `\$900–\$2,500`) + Managed PG Primary + Read Replica + PgBouncer (`\$450`) + R2 (`\$15`) + Groq (`\$250–\$1,500` with cross-user wording cache) | **~\$1,765/mo** realistic / **~\$18k+/mo** with third-party cloud CDP vs **~\$4.5k/mo** on preemptible VM worker pools |
| **100,000 MAU** | `30M` / `450M` | Multi-region stateless API (`\$1,200`) + Dedicated Kubernetes/Spot Chromium Pool (300–1,500 nodes, `\$8k–\$25k`) + Partitioned PostgreSQL cluster (PgBouncer, separate catalog read replicas, queue sharding by `user_id` mod N, `\$3,500`) + R2 (`\$120`) + Groq Enterprise (`\$1,500–\$8,000`) | **~\$14,320/mo** realistic (`~\$0.14/MAU`) with self-hosted Chromium + cross-user answer normalization; third-party CDP cloud browser at `1.04–15.6 hrs/user` would exceed `\$100k+/mo` at max ceiling |

## 4. Key Architectural Cost Controls Implemented
1. **Lazy Remote Browser Acquisition (`RemoteReviewedBrowser`)**: Remote CDP sessions are opened strictly for active claimed tasks and closed immediately in `finally:`, preventing idle polling charges.
2. **Global Deterministic Layer 1–3 Before Groq**: Profile facts, verified resume provenance, and `review_memory` deduplicate common screening fields before any Groq call runs; response caching further cuts per-app token spend.
3. **Central Shared Catalog + Separate Private Object Store**: Keeps PostgreSQL row bloat bounded by offloading PNG proof screenshots and PDF/DOCX binaries to low-cost S3/R2 storage.
