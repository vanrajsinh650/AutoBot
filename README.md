# AutoBot — Job Discovery and Application Review

AutoBot ranks open roles against a resume and prepares drafts. The default dashboard lets candidates complete applications on employer sites. An optional worker can submit individually confirmed forms that pass its validation checks. The old direct-submit routes remain disabled. SMTP receipts are optional and off by default.

Run the local dashboard with `.venv/bin/python main.py --ui --port 8000`. Matching uses local text extraction and SQLite. It needs no paid API key or vector service. Uploading a resume starts a bounded refresh of public boards and scores existing listings. A scored job is a recommendation, and the candidate should review eligibility and answers.

Sign-in is required by default. On upgrade, sign in again because older sessions expire. Registration is restricted to the local desktop by default. See [dashboard protection and daily capacity](docs/dashboard-protection.md) for deployment constraints, request limits and the offline test.

## Automatic applications on a private desktop

After installing the dependencies below, run these commands from the project directory. The first checks Chromium, legacy Word support and mail configuration without opening the queue or contacting any mail service. The second starts the signed-in dashboard and a worker on the same machine. It can process previously authorized applications.

```bash
.venv/bin/python -m src.application.local --check
.venv/bin/python -m src.application.local --headful
```

1. Open [the local dashboard](http://127.0.0.1:8000) and sign in or register. Each account has separate files and preferences. Use the same address as your Google account if you want Gmail arrival checks.
2. Upload a résumé in **Profile**, verify your contact details and choose the minimum fit. **Apply Portals** shows matching progress.
3. Select up to 25 eligible roles. **Select top matches** chooses up to 25 available roles on the current page by fit score. You can uncheck any role before authorizing. **Auto-apply selected** shows the employers, links, résumé and contact details. Authorizing this batch lets the worker submit simple forms that only ask for those exact details. It cannot apply to other jobs. Check the job description and eligibility before authorizing.
4. In **Settings → Common application questions**, save private preferences or select **Ask me** to clear one. Office schedules are specific to a city and work arrangement. Shared templates contain no applicant answers. Choose **Review form** or **Review selected forms** for a preview. Check every answer and consent box. **Remember for matching questions** saves a recognized Yes or No answer to your account when you approve the form, even if the employer later rejects the submission. Confirm each application and select **Submit confirmed applications**. Remove pending entries to cancel before the worker claims them.
5. Watch **Application queue**. The daily goal is 150 verified submissions per account, resetting at server midnight. This is a progress indicator. It neither authorizes applications nor stops already authorized work. Keep the app running. For a supported Greenhouse application prompt, enter the eight-character code in the queue within three minutes. Never enter a sign-in or password reset code. Other verification steps may require the visible employer window. Sign-in, complex verification and CAPTCHA can require manual completion on the official employer site.
6. **Submitted** requires a successful request, new confirmation text, and a receipt identifier or confirmation path. **Uncertain** means a request may already have gone through. Check the employer portal before doing anything else. The worker never retries a possible submission automatically. A verification email alone cannot prove submission.

For faster form inspection, omit `--headful`. Headless mode can inspect two jobs on different hosts at once. A visible browser handles one task at a time. Both modes send one application at a time per worker. The combined launcher supports dashboard code entry in either mode. Other interactive verification requests after sending end as **Uncertain** in headless mode. For separate processes, set `AUTOBOT_STRICT_AUTH=1` and `AUTOBOT_REVIEWED_APPLY=1` in both environments. Run `.venv/bin/python main.py --ui` and `.venv/bin/python -m src.application.worker` from the same directory. Set `AUTOBOT_HEADFUL=1` for a visible worker. Run only one worker per private desktop. Separate processes cannot share the in-memory dashboard code prompt.

**Supported links and limits.** The worker recognizes selected provider-hosted links for Greenhouse, Lever, Ashby, SmartRecruiters, Personio, Workable, Teamtailor, Breezy, Recruitee, BambooHR and JazzHR. Eligibility for inspection does not establish that a particular form can be submitted. For some employer links with a matching Greenhouse job ID, it constructs a provider-hosted embed URL from a verified board belonging to the same company and tenant. The worker checks a single form, native fields or unambiguous single-choice lists, and an approved same-origin destination. Before releasing a multipart submission it compares the outgoing field values and attachment hash against the reviewed answers. Unrecognized payload formats are blocked. Redirects to custom employer domains, other API endpoints, hidden answers, missing documents, custom widgets and multi-page applications can require manual completion. No challenge-solving service is used.

## Application receipts and verification

**Receipt email.** Set `EMAIL_ENABLED=1`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` and `EMAIL_FROM` in the private worker environment. Use STARTTLS on port 587. Enable this only if the candidate agrees to send reviewed answers and a confirmation screenshot through that mail provider. The signed-in account, profile and reviewed application address must match. The worker attempts delivery once after committing a verified receipt. Check the queue for delivery status. Server acceptance does not guarantee inbox delivery. An interrupted or failed email never causes another application.

**Application codes.** Use the combined desktop launcher for manual entry. The dashboard calls `POST /api/v1/applications/email-code` with a session cookie or bearer token and JSON containing `key`, `challenge` from the active queue entry and `code`. The prompt is bound to one signed-in user and job. It accepts one code in memory, and expires on use, after three minutes or on restart. A 202 response means the worker received the code. Wait for a verified application receipt before treating the job as submitted.

**Optional Gmail IMAP.** On a private single-user desktop, set `AUTOBOT_IMAP_USER_ID` to your numeric AutoBot account ID (the `user_id` from `GET /api/v1/auth/me` while signed in), `AUTOBOT_IMAP_EMAIL` to the same Gmail address used for the application and account, `AUTOBOT_IMAP_SENDER` to the exact Greenhouse sender you verified independently, and `AUTOBOT_IMAP_APP_PASSWORD` to a dedicated Gmail app password. Keep this credential out of shared deployments. It grants broader mailbox access than the metadata connection below. The worker opens Gmail over TLS in read-only mode during a supported prompt. It checks up to five recent messages from that sender per poll. Only unambiguous plain text with a matching company, title, recipient, time and Gmail authentication result can supply an application code. Manual entry remains available on the combined launcher. Clear the four settings, revoke the app password in Gmail and restart to disconnect.

## Optional Gmail arrival checks

The dashboard’s optional arrival indicator uses Google OAuth. It is separate from the worker’s IMAP settings and cannot read application codes. The dashboard never asks for a mailbox password.

1. As the operator, enable the Gmail API in a Google Cloud project. Configure OAuth consent, add test users while testing and create a **Web application** client. Register the exact redirect URI `http://127.0.0.1:8000/static/mail-callback.html`. Use [Google's web server OAuth guide](https://developers.google.com/identity/protocols/oauth2/web-server).
2. Set `AUTOBOT_GMAIL_ORIGIN=http://127.0.0.1:8000`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in the private environment or local `.env`. Restrict access to this file. Keep credentials out of source control, logs and support messages. Restart the app. If using another port, change the origin and the registered URI together.
3. In **Apply Portals → Verification emails**, choose **Connect Gmail** and consent in Google. Connecting reloads the dashboard, so finish editing any answers first. Google classifies [gmail.metadata](https://developers.google.com/workspace/gmail/api/auth/scopes) as restricted. Complete the applicable Google review before distributing the integration publicly.
4. Choose **Check recent mail** to check the newest eight inbox messages for recognized hiring platform senders from the last 15 minutes. The app requests sender headers and arrival times, plus the mailbox address at connection to verify the signed-in account. It displays only platform names and times. Sender labels are hints and can be spoofed. Open your mailbox directly to check the sender, message and spam folder.
5. **Disconnect** removes the local token and requests revocation from Google. You can also remove access in your Google Account. A connection is bound to one browser login and kept in server memory for under an hour. Logout and server restart clear the local connection. No refresh token, email bodies, subject lines or codes are saved. There is no send or modify scope.

## Deployment limits

This is a private, single-host SQLite workflow. Keep the dashboard on loopback and restrict worker network access to public destinations. Back up and protect the database, uploaded files and proof screenshots. The [Postgres staging queue](docs/STAGING.md) supports drafts. Before a public rollout, verify live employer behavior with authorized test accounts, review data retention and access controls, resolve outstanding package advisories, test recovery under concurrent load and complete the Google approval process where applicable. [Architecture and release notes](docs/ARCHITECTURE.md) describe the boundaries.

Legacy binary Word uploads require the `antiword` executable on PATH or under `.venv/bin` with its character maps under `.venv/share/antiword`. If unavailable, export a DOCX or PDF instead.

## Beta Onboarding Setup Checklist

Follow these steps once on a local machine to launch the review-only dashboard:

1. **Prerequisites**
   - Python **3.11+** (`python3 --version`)
   - *(Optional)* Docker + Docker Compose v2 — only required if you want local Qdrant vector storage or the opt-in Postgres staging backend (`docs/STAGING.md`).

2. **Install dependencies & browser runtime**
   ```bash
   # Automated option (sets up .venv, Playwright Chromium, .env, and optional Qdrant):
   bash setup.sh

   # Or manual setup:
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   playwright install chromium
   ```

3. **Configure environment (`.env`) and search defaults (`config.yaml`)**
   ```bash
   test -f .env || cp .env.example .env
   ```
   - The defaults in `.env.example` work out of the box with **local SQLite**, **local embeddings**, and **no external API keys or LinkedIn login**.
   - Review `config.yaml` to set your default `search.keywords`, `search.location`, and `apply.answers` (or edit them later in the dashboard **Settings** tab).

4. **Start the dashboard**
   ```bash
   .venv/bin/python main.py --ui --port 8000
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

5. **First-run checklist in the UI**
   - **Profile**: Upload a resume (`PDF`, `DOCX`, `DOC`, or `TXT`, up to 15 MB) or fill in your candidate details and technical skills directly.
   - **Discover**: Run discovery, filter **Verified openings**, or import a specific job posting URL/description.
   - **Evaluate & Prepare**: Score a role deterministically from your profile, generate an application pack, review/copy drafts, and check the approval box.
   - **Opportunities & Tracker**: Filter saved portals by platform or fit score, resolve/open public employer application forms, inspect proof screenshots / teach Q&A rules, and track application statuses.

6. **Verify offline checks**
   ```bash
   .venv/bin/python -m pytest -q tests/test_review_only_launch.py tests/test_reviewed_pipeline.py tests/test_mailbox.py tests/test_api_architecture.py tests/test_web.py
   ```

### Known Beta Limitations & Troubleshooting

- **Login-walled portals & human verification**: Portals that require account sign-in (such as Workday) or present anti-bot/"Verify you are human" prompts cannot be completed unattended and must be finished manually in your browser.
- **Single-machine local scope**: Run on a private machine. Multi-host hosting and production load testing remain separate work.
- **Playwright Chromium missing**: If live search or browser tests report Chromium is missing, run `.venv/bin/playwright install chromium`.
- **Qdrant unreachable**: If Docker/Qdrant is not running, resume uploads and the dashboard still work via local SQLite; start Qdrant anytime with `docker compose up -d qdrant`.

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
