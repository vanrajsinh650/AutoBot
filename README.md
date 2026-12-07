# AutoBot — Job Discovery and Application Review

AutoBot finds and ranks jobs, prepares application drafts, and records applications you confirm. Review your details and submit manually on the employer's site. The dashboard does not automate form submission or authorize consent. Unknown screening answers are left blank. No account-safety or answer-accuracy guarantee is made.

Run the local dashboard with `python main.py --ui --port 8000`. Use the discovery view or import an employer job, prepare a draft, and review it before opening the employer’s page. The legacy one-click application and agent run routes are disabled in this release. Ordinary job discovery, matching, drafts, and manual tracking remain separate.

Run `python -m pytest tests/test_review_only_launch.py` for the offline safety regression checks. Candidate material stays local by default; do not enable optional external draft generation until provider handling has been reviewed.

## Authorized discovery

### Authorized HTML and job-feed fetching

Use this standalone Python CLI on exact HTTPS origins you own or have permission to fetch. Check the site's terms and permitted paths before adding its origin. The default allowlist is empty. For sites with bot protection, use an operator-approved feed or an endpoint configured to allow this client.

```bash
.venv/bin/python -m pip install -r src/scraping/requirements.txt
# Set SCRAPING_ORIGINS in .env to your approved origin, e.g. https://jobs.example.org
.venv/bin/python -m src.scraping https://jobs.example.org/openings
# Or use the optional Compose profile
docker compose --profile tools run --build --rm scraper https://jobs.example.org/openings
```

The CLI loads the current directory's `.env` and prints one JSON object with `html`, `cookies`, `status`, `strategyUsed` and `error`. Exit code 0 indicates success, 1 a fetch failure and 2 invalid CLI configuration. Status 0 indicates a local decision or transport failure. Output can contain private page content and session values. Diagnostic JSON goes to stderr.

```mermaid
flowchart LR
    CLI --> Allowlist --> Limits --> Robots
    Robots --> HTML
    HTML -->|406 or JSON representation| Feed[JSON job feed]
    Robots -->|Denied or challenged| Stop
    HTML -->|Denied or challenged| Stop
    Feed -->|Denied or challenged| Stop
```

`CAPTCHA_STRATEGY` accepts `auto`, `html`, or `job_feed`. Set `SCRAPING_ORDER` to change representation order for the same URL. The job-feed adapter escapes a JSON object or array into HTML. AutoBot's existing Lever, Greenhouse and Ashby discovery adapters handle board-specific normalization. This CLI uses HTTPX and Protego and reports interactive challenges as terminal errors. It does not execute JavaScript or solve CAPTCHAs.

The defaults space requests ten seconds apart per origin, allow one retry on network errors or HTTP 502/503/504, and open the origin's circuit after three transient failures. HTTP 429 and Retry-After set a shared cooldown. Robots checks and retries count toward the rate limit. Redirects stop at the first response. Identity-encoded responses up to 2 MiB are supported. Detection uses headers and common page markers and can miss custom challenges or flag pages describing those widgets.

- For `busy`, allow the active request to finish. Each origin has one file lock, and each client has a configurable concurrency cap across origins.
- For `rate_wait`, the required spacing exceeds the configured wait budget. Honor the site's crawl delay. For `circuit_open`, wait for cooldown expiry.
- For `robots_denied`, `forbidden`, or a challenge result, check the site's permitted feed or ask its operator for access. Only missing robots files (404/410) allow a fetch without parsed rules.
- For `invalid_local_state`, check that `COOKIE_STORE_PATH` is a private, writable directory (mode 0700). The POSIX store uses per-origin locks and atomic file replacement. Keep it on a local filesystem. Multiple machines with separate stores have independent limits.
- Cookie persistence is opt-in through `SCRAPING_SESSION_COOKIES`, a comma-separated list of ordinary session cookie names. Only host-only cookies qualify. Files contain plaintext session values and require private storage. Remove the store after the authorized session ends.

Run the offline tests and focused smoke check from the repository root.

```bash
.venv/bin/python -m pytest -q tests/test_authorized_scraping.py
.venv/bin/python -m pytest -q tests/test_authorized_scraping.py::test_local_smoke
```

### Opening a LinkedIn result without signing in

In the dashboard, **Apply Form** opens the public employer destination saved for that posting. **Find public form** checks the employer's public board for a matching vacancy. The separate **LinkedIn** link opens the source post. Easy Apply stays labeled as a LinkedIn application.

Board lookup checks the full job title and compares the location when both listings provide it. Multiple matching requisitions on a board leave the result unresolved. A public ATS may expose a job detail page with its own Apply button. Source-only postings can remain unresolved when the employer has closed the job, uses a different board name, or only accepts LinkedIn applications.
