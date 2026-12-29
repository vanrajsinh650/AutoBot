# Dashboard protection and daily capacity

## Reaching 150 verified applications

The dashboard counts only the signed-in candidate’s reviewed queue entries with a submitted state, receipt and post-submission screenshot. It counts the entire local calendar day, including entries beyond the 100 most recent or actionable rows shown. The day follows the server clock. The target grants no permission and imposes no hard stop.

For an eight-hour day, 28,800 seconds divided by 150 leaves **192 seconds per verified submission**. This includes time spent on forms that ultimately need manual work. If a fraction *p* of authorized jobs produces receipts, plan for at least *ceil(150 / p)* authorized jobs. These are scenarios, not measurements of employer acceptance.

| Verified fraction | Authorized jobs needed | Batches of up to 25 | Average seconds available per authorized job |
| --- | ---: | ---: | ---: |
| 100% | 150 | 6 | 192 |
| 75% | 200 | 8 | 144 |
| 60% | 250 | 10 | 115.2 |

Choose eligible roles you actually want. Open **Apply Portals**, select the highest-ranked available roles on the page, remove unwanted entries, then check each employer and the contact preview. Additional fields still need individual review. Use the queue to track verification and receipts. Check uncertain results on the employer site before taking any further action.

Keep one worker on the private desktop. Headless mode pairs at most two inspections on different hosts. It runs submissions serially and prioritizes approved forms. A separate [Playwright browser context](https://playwright.dev/python/docs/browser-contexts) isolates each phase. The worker waits for form controls or verification prompts instead of [network idle](https://playwright.dev/python/docs/api/class-page#page-wait-for-load-state). It checks the form again, verifies the attachment and outgoing fields, and blocks redirects on the reviewed transport. Use the visible browser if interactive verification is frequent. Employer challenges, extra questions and missing confirmations can reduce throughput substantially.

Run the full offline acceptance test with the following command.

```sh
AUTOBOT_TEST_FULL_DAY=1 .venv/bin/python -m pytest -q tests/test_application_volume.py
```

The test uses a temporary database, a synthetic résumé, intercepted Chromium requests and disabled email delivery. Six authorized batches exercise 150 simple forms. It checks that each synthetic job receives exactly one POST and one verified record. It cannot predict real employer throughput, acceptance, or interview rates.

## Dashboard security

The supported deployment is a single process on loopback. Use the combined launcher in the README. Sign in again after the database upgrade. It retires plaintext session tokens and stores only digests for new sessions. The dashboard uses an HttpOnly SameSite=Strict cookie. API clients should omit the browser flag and send the token in an Authorization bearer header. URL tokens are rejected. Sessions are checked against the active user on every request. Old password hashes upgrade on successful login using [OWASP password storage guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html).

Keep `AUTOBOT_STRICT_AUTH=1`. An explicit value of 0 enables an administrator demo only for direct loopback requests with a local Host. Never proxy that mode. Remote sign-up requires an explicit `AUTOBOT_REMOTE_REGISTRATION=1`. Only enable that if you intend to allow new users. Webhook handlers require the configured secret in addition to dashboard access.

The browser always has access to the HTML, JavaScript and responses it receives. [Chrome DevTools](https://developer.chrome.com/docs/devtools/open) runs under the visitor’s control. Keyboard traps cannot protect data. The dashboard enforces access on the server, omits raw discovery payloads, and sends a script policy that allows local files and the exact inline import map. Private responses are outside browser caches. Static vendor and model files can be cached for an hour. Headers also cover HTTP errors and [streaming responses](https://docs.aiohttp.org/en/stable/web_advanced.html#signals).

### Request limits

The app uses bounded, in-memory token buckets. A bucket of capacity *C* over *T* seconds refills by *C / T* tokens each second, capped at *C*. Rejected requests return HTTP 429 and a Retry-After delay. Legacy and versioned catalog routes share the account budget. A 200-row jobs page costs four catalog tokens. Normal queue polling does not consume catalog tokens.

| Scope | Burst capacity | Time to refill an empty bucket |
| --- | ---: | ---: |
| Direct peer, all requests | 240 | 1 minute |
| Login and registration per peer | 10 | 15 minutes |
| Login and registration globally | 30 | 1 minute |
| Signed-in account | 120 | 1 minute |
| Catalog per account | 30 page units | 1 minute |

Job pages accept at most 200 records. The legacy apply-portals query with limit zero now selects the 50-record default. Use offset pagination. Some endpoints have smaller caps. Each account can keep four telemetry streams open.

### Deployment choices and remaining risks

- **Private desktop** is the simplest option. Keep the bind address on loopback and restrict worker egress to authorized public destinations. Do not expose the SQLite database, screenshots or résumé files through a static server.
- **Private network access** can use an authenticated gateway with TLS. Preserve the browser origin and validate proxy configuration before using this setup. The application counts direct peers and ignores forwarded client IPs. A reverse proxy can therefore pool clients into one budget. Use a shared limiter before scaling to multiple processes. An [NGINX request limiter](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html) can protect the origin from bursts.
- **Public traffic** needs separate operational review. Consider [Cloudflare WAF rate limiting](https://developers.cloudflare.com/waf/rate-limiting-rules/) with a locked-down origin and a shared account quota. Neither service is configured by this change. Slow copying by an authorized user and distributed scraping remain possible. See [OWASP bot management](https://cheatsheetseries.owasp.org/cheatsheets/Bot_Management_and_Anti-Automation_Cheat_Sheet.html) and [API resource consumption](https://owasp.org/API-Security/editions/2023/en/0xa4-unrestricted-resource-consumption/).

The installed-environment audit on 2026-12-28 reported four distinct orjson 3.13.0 advisories (PYSEC-2026-4403 through PYSEC-2026-4406) and one Pillow 13.0.0 advisory (CVE-2026-137940). The audit listed no fixed versions. These are transitive dependencies of SDKs and document tooling. The dashboard uses the standard JSON library and has no direct ImageMath calls. Indirect exposure has not been ruled out. Recheck the advisory feed before deployment and by 2027-01-04. Review and test patched versions as they become available.
