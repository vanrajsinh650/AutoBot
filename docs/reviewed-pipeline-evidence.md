# AutoBot reviewed application pipeline
Local engineering report · 29 December 2026 · Asia/Kolkata

**Zero real submissions.** No candidate data, files, codes or credentials were sent to employers. No live approval, account creation, email, deployment, push, new service purchase or migration of the working account occurred. All counts called confirmed below are **local simulator** results unless explicitly labelled historical.

## 1. Changes and reproduced defects

The working branch was `main` at `edaea2693a55e13de2c7451a42dd1dc3073187b8`. The initial status had 53 entries including tracked edits and untracked work, with no staged diff. The reference commit alone does not represent the starting system. I used the existing local code and preserved the incoming SQLite lock handling in the worker lanes. The local dashboard, SQLite path and configuration were identified without printing secrets. The original queue in `logs/autobot.db` was queried read-only. No second live sender ran.

The existing search worker scores the current résumé into generation-specific matches. The ranked portal resolves a canonical job on a trusted board. The reviewed API verifies scope, fit cutoff, job status, destination and history. A separate inspector creates a read-only form snapshot. The candidate checks each application. The sender opens a new context, compares the form and file, checks actual multipart bytes and reserves the attempt at the first permitted POST. A matching new confirmation commits the tracker entry and receipt together. Optional proof capture and notification follow. The old review-only routes remain separate.

| Files relative to the checkout | Change and evidence |
|---|---|
| `src/application/{reviewed,dispatch,local}.py`, `src/storage/migrations.py` | Fixed stale worker updates, expired targets, wrong tenant, alias requeue, page truncation and pause gaps. Added SQLite v15, journal, per-user reservations, daily limits, 1-hour approval bound to a content digest, lease fencing, independent inspection and send claims. Default cap 0 and live transport off. Two headless inspection lanes, one sender, one inspection lane when headful. |
| `src/application/{worker,providers}.py` | Fixed lost receipts after profile edits or optional screenshot failure, stale success banners, explicit rejection, changed disclosures, ARIA labels, nested selects and repeated checkbox names. Added exact choice readback, a bounded rescan, reviewed local school search and stricter request checks. Fixed Teamtailor, Breezy and JazzHR identity parsing. Only the worker can release requests. |
| `src/application/{questions,capacity}.py`, `src/api/platform/applications.py`, `src/web/static/{app.js,index.html,review.css,app.css}` | Reused the existing 24 screening templates, scoped drafts and opt-in private memory. Exact learned suggestions remain review-only. Added grouped roles, acknowledgement prompts, change indicators, arrow navigation, revocation, pause, keyset pages, proof deletion, locked reconciliation guidance and measured counters. Invalid answer submissions now retain input. Fixed a fractional viewport overflow at 1366×768 by removing the mission page entry translation. |
| `src/discovery/adapters/{base,greenhouse,ashby,lever,extended_ats,throttle}.py`, `src/discovery/{board_registry,scheduler,orchestrator}.py`, `src/discovery/identity/{deduplicator,job_identity,url_normalizer}.py`, `src/discovery/verification/freshness_intl.py`, `src/matching/pipeline.py` | Preserved long query keys and regional IDs. Removed refresh-time fallbacks. Qualified authoritative publication instants separately from dates and observations. Lever creation remains in the legacy UTC field and is excluded as a canonical publication. Added durable Retry-After, origin limits, jitter, new-board sampling, measured fetch and persistence time, and fit-tier, freshness and readiness ranking. |
| `tests/{conftest,test_web,test_multistep_form_filling,test_self_learning_and_completeness,test_dispatch_contract,test_review_replay}.py` | Removed four dependencies on a personal résumé using a synthetic PDF. Added red-to-green cases for failure boundaries, approval safety, aliases, memory, crash fences, rollover, migration and parser defects. |
| `scripts/{capacity,verify_capacity,visible_review,review_ui_smoke,review_feed_guard}.py`, `scripts/{isolated_review,review_pg}.sh` | Reproducible isolated transport, manual browser console, simulator, independent ledger verification and regression runners. |

A 141,439-record local read-only inventory query took approximately 28 seconds including tool overhead. It cannot establish how many current desirable roles exist. The candidate's own cutoffs were left alone. Large counts now run on request outside the four-second queue poll. In five local synthetic samples of the same size, the median catalog query took 182.3 ms and the independent queue refresh 2.5 ms. Those measurements use a compact synthetic catalog and cannot predict production disk speed.

### Implementation provenance

Read source at pinned revisions, adapted the following patterns in Python and local fixtures. No third-party extension was run, bundled or copied in substantial part.

* [Jobify, MIT](https://github.com/Aryan-Sanghi-008/Jobify/tree/a87da760d952d5f295999ca312e9bcadd3fecf05/src/content) — `formStateMachine.ts`, `scanner.ts`, `controls/combobox.ts` informed the control rescan and exact ARIA matching in `worker.py`.
* [job-apply-assistant, MIT](https://github.com/aridawoodi/job-apply-assistant/tree/ac17cdfa2bdf0b72b3b8e58263bc69d36566b1d8) — `content/sites.js`, `content/steps.js`, `lib/guard.js` and `dev-tests/anysite-mocks/ats-aria.html` informed provider separation and synthetic negative scenarios in the new tests. No unknown Next action is automated.
* [apply-pilot, MIT](https://github.com/janewu77/apply-pilot/blob/f023dd491756f23b7c2988ed590112224f2d6266/src/i18n.js) — review-language hints in `questions.py`. Translation never grants consent.
* [Playwright actionability](https://playwright.dev/python/docs/actionability) and [network routing](https://playwright.dev/python/docs/network) informed locator readiness and isolated interception. [Greenhouse Job Board](https://docs.greenhouse.io/job-board.html) and [Lever Postings](https://github.com/lever/postings-api/tree/f61aac5831a193bc66e1183c3ad102739dfd9f56) distinguish public reads from authenticated employer API submission. No private submission API was added.

## 2. The original 18

Found all 18 consecutive records in the same account, assigned aliases in ascending original task order. Historical results were 5 review, 12 manual, 1 uncertain and 0 confirmed. **No real record was changed or recovered to a verified receipt.** Seventeen anonymous, credential-free HTML GETs checked current public availability without redirects, scripts, uploads or data entry. Robots rules and gates were respected. Fifteen responses contained file forms, one showed a gate and one shell had no static form. None was proven expired. A07 was never visited or sent. These were programmatic read-only observations, with zero live interactive application retests.

An operator-driven visible browser run separately exercised 17 synthetic shapes, plus the pre-seeded A07 lock. These shapes reproduce observed blocker classes, not the entire original employer DOM. Three empty-list examples reached draft review using the supported school widget. That does not prove those employers will supply a valid exact local choice. The synthetic end states were eight review, nine manual and one uncertain. Public GET time and local inspection time below are independent. The application POST count in **every** row is zero in both environments. Evidence keys are the alias in the public log and the matching synthetic queue key prefixed with `c:`. GH means Greenhouse.

| ID | Provider | Before | Public check, seconds | Actual blocker and synthetic retest | Local ms | Next candidate action |
|---|---|---|---|---|---:|---|
| A01 | GH | manual | form 0.59 | External POST blocked. Wrong origin handed off | 819 | Check employer destination |
| A02 | GH | review | form 1.22 | Proficiency and privacy. Acknowledgement blank | 798 | Provide ratings and review terms |
| A03 | GH | review | form 0.41 | City grouped. Graduation and pay questions remain | 986 | Supply exact education, bonus and declarations |
| A04 | GH | manual | form 0.65 | Field 9 no choices. Local school draft reached review | 806 | Verify exact institution option |
| A05 | GH | manual | form 0.73 | Missing, hidden or disabled control. Ambiguous fixture held | 717 | Inspect control manually |
| A06 | GH | manual | form 0.40 | Field 9 empty. School variant reached review | 910 | Check actual list and exact option |
| A07 | GH | uncertain | locked | No reliable receipt. Original key and alternate alias denied | — | Check inbox and portal, never resend while unresolved |
| A08 | GH | manual | form 0.62 | Different GH host JSON blocked. Destination fixture held | 776 | Use employer route directly |
| A09 | Ashby | manual | shell 0.26 | No supported controls. Bounded render wait expired | 15380 | Open rendered employer page manually |
| A10 | Lever | manual | gate 1.90 | Sign-in or challenge. Login fixture handed off | 720 | Complete personally |
| A11 | Lever | manual | form 1.35 | Unknown hidden input. Rejected during inspection | 722 | Review on employer site |
| A12 | GH | manual | form 0.63 | No selectable options. Ambiguous variant held | 828 | Choose exact option manually |
| A13 | GH | manual | form 0.40 | No outbound POST. Cancelled submit fixture remained manual after approval | 918 | Check employer validation |
| A14 | GH | manual | form 0.28 | Different GH host POST. Destination fixture held | 664 | Verify actual destination |
| A15 | GH | review | form 0.42 | City grouped. Work authorization remains distinct | 792 | Check work rights for this role |
| A16 | GH | review | form 0.43 | City grouped. Education, ratings and pay need answers | 777 | Supply truthful grades and rankings |
| A17 | GH | review | form 0.44 | City grouped. Country still needs review | 702 | Enter residence privately, check country |
| A18 | GH | manual | form 0.43 | Field 8 empty. School variant reached review | 729 | Check actual list and exact option |

Highest observed leverage was one city answer across four drafts, reducing four repeated entries to one. Four empty-list reports deserve continued widget work. Three cross-host holds require legitimate provider support. No reliable engineering-hours denominator or verified eligible recoveries exists to assign a positive real recovery rate. There were zero verified real recoveries during this assignment.

### Provider coverage

“Native” refers only to the tested single-page control subset. A known URL or a static file input does not prove that the real employer accepts a POST.

| Provider | Discovery | Exact route | Inspect / fill | Local verified send | Live receipt | Manual handoff |
|---|---|---|---|---|---|---|
| Greenhouse | public GET | tested | native plus bounded ARIA | visible and benchmark | unknown | tested |
| Lever | public GET | tested | native | visible and benchmark | unknown | tested |
| Ashby | public GET | tested | native mock, public shell unresolved | visible and benchmark | unknown | tested |
| SmartRecruiters | adapter | tested | native fixture | automated interception | unknown | available |
| Personio | adapter | tested | native fixture | automated interception | unknown | available |
| Workable, BambooHR | adapter | allowlisted | unknown | disabled | unknown | available |
| Teamtailor, Breezy, JazzHR, Recruitee | adapter | identity fixtures | unknown | disabled | unknown | available |

## 3. Verification

### Automated runs

* The pre-edit focused baseline passed 79 tests in 102.17 s. The first new regression set failed 12 of 13 in 35.74 s. Initial focused repairs passed 54 in 74.23 s.
* First complete isolated pass had 507 passed, 8 failed, 7 skipped and 8 warnings in 251.64 s. Four tests depended on local résumé contents, two needed non-root Chromium, one needed the bundled binary, and the public multi-board test needed external reads. The local retry passed 8 tests in 7.79 s including another formerly skipped binary check.
* Later full passes found the Lever UTC contract (521 passed, 1 failed, 5 skipped), a changed progress object (523 passed, 1 failed, 5 skipped) and the fractional viewport overflow (524 passed, 1 failed, 5 skipped). Each excluded the three separately run public tests. A stale snapshot was interrupted after 16 passes to restore the Teamtailor adapter registration after refactoring. The checkbox and handoff negative tests failed before those fixes.
* Final isolated regression run passed 531 in 232.87 s with 8 Qdrant server-version warnings, 5 skips (one dashboard and four PostgreSQL checks with no attached servers) and 3 public checks deliberately separated. All eight outstanding checks passed in dedicated runs. This accounts for all 539 collected tests with zero outstanding failures. After formatting and ISO UTC cleanup, the two new test modules passed again (30 in 22.99 s). The main log is `/tmp/ab-eng-2331/regression.log`.
* Separate runs of the live UI test on a private ephemeral port passed 1 in 5.13 s. The isolated PostgreSQL run passed 4 in 2.21 s and shut down. Restricted anonymous public feed runs passed 3 in 12.77 s on the last run. Only the selected feed tests had network access.
* The local Chromium self-check passed with SMTP, IMAP and optional Gmail disabled. Node syntax, Bash syntax, Ruff on new modules and the reviewed worker path, comparison of lint diagnostics against the starting tree, and diff whitespace checks passed. There were zero added Ruff findings relative to the initial files. Pre-existing lint findings remain outside the new modules.

### Manual checklist and results

The browser was visible Chromium on the local display. I issued Playwright commands interactively against the actual dashboard, including selecting answers and checking individual confirmation boxes. Browser tasks ran in disposable contexts. This was operator-driven, with some commands batched. It was not a timed study with a candidate. The mock HTTP server used only loopback. Network namespaces exposed only the loopback interface. Browser interception mapped the exact synthetic provider URLs to the simulator after the production checks. The fixture enables transport only inside its isolated process, with a separate PDF, SQLite database and proof directory.

| Check | Observed |
|---|---|
| Manual provider successes | First run had three valid receipts, one explicit rejection, one pending response. Five ledger POSTs, three submitted tracker rows. Last visible rerun had three valid ledger POSTs and exactly three submitted tracker rows. |
| Pending and delayed | Second run had two valid requests. One delayed response after 650 ms confirmed once, one pending stayed uncertain. A repeated queue request failed. No outside callback or inbox was used. |
| Changed questions, dependent control, wrong file, wrong destination | Held before transmission. No matching ledger POST. A hidden extra field and login or challenge also stopped. Mandatory acknowledgement appeared blank. |
| Pause, resume, cancel, page two | Pausing stopped claims. Resuming restored them. Removal worked. Page two showed 121 total and the same daily verified count as page one. |
| Five pending shapes | Visible A-series replay showed four city roles and a separate mandatory attestation. Invalid city entry retained the edit. Saved a synthetic city with consent, reopened, edited it, switched to an empty second fixture user, returned and forgot it. No answer was carried to the other user. |
| Uncertain and aliases | A07 lock shown with reconciliation instructions. Repeat and alternate Greenhouse alias denied. Crash/reopened-connection and stale-worker tests separately exercised the durable guard. The original uncertain job was never navigated. |
| Large catalog | On-demand matching count returned 16 fixture roles. The CTA, queue and tracker were exercised after the change. |

Local temporary evidence is intentionally outside the checkout. Under `/tmp/ab-eng-2331` see `public.log`, `visible/attended`, `visible2/attended`, `finalbench/run-*` and `lastcheck/run-full:88`. Additional visible sessions are `/tmp/autobot-review.0Wso8PbW/attended` (replay, including `shared.png`, `reused.png`, `editCity.png`, `locked.png`) and `/tmp/autobot-review.ENbRvuCw/attended` (latest `supply.png`, `selected.png`, `tracker.png`). Temporary files may disappear on reboot. Do not publish these directories.

### Measured capacity

Each full run randomized the order of 240 distinct fixture jobs plus 60 alias rows. Alias rows span all eight outcomes. The simulation starts at matched, catalogued jobs. It does not measure the supply, ranking quality or live availability of 240 jobs. All full runs used goal 200 and explicit cap 170. Two inspector loops, one sender, one browser restart, four safe GET retries per full run. The separate verifier compared ground truth, ledger keys, payload validity, receipt IDs, queue, attempts and tracker. No accelerated timers. CPU is accumulated process and child seconds. RSS is sampled tree memory and may count shared pages more than once. Timings are nearest-rank median / p95 milliseconds. Network includes local HTTP and interception.

| Run | Wall s | CPU s | Peak MiB | Synthetic approval s | Inspect ms | Send attempt ms | HTTP ms | Requests / confirmed |
|---|---:|---:|---:|---:|---|---|---|---|
| Full 71 | 135.71 | 102.97 | 1019.3 | 0.951 | 263 / 563 | 467 / 750 | 17.77 / 28.91 | 170 / 150 |
| Full 97 | 112.34 | 87.99 | 1020.3 | 0.967 | 194 / 281 | 437 / 534 | 17.02 / 25.36 | 170 / 150 |
| Full 157 | 107.63 | 84.86 | 1012.9 | 0.733 | 193 / 279 | 411 / 522 | 16.67 / 24.33 | 170 / 150 |
| Later full 88 | 156.40 | 113.58 | 1011.4 | 1.008 | 239 / 430 | 573 / 1116 | 18.87 / 30.00 | 170 / 150 |
| Goal 91 | 108.07 | 84.10 | 1000.6 | 0.903 | 201 / 271 | 486 / 622 | 17.60 / 25.04 | 150 / 150 |
| Cap 33 | 7.45 | 9.51 | 932.5 | 0.009 | 190 / 764 | 551 / 695 | 17.60 / 23.71 | 7 / 7 |
| Short 59 | 7.27 | 9.15 | 911.4 | 0.009 | 242 / 753 | 426 / 545 | 17.67 / 24.13 | 10 / 5 |

Per full run, 15 closed and 10 prior applications were excluded. Of 215 inspected, 20 waited for answers, 15 needed manual intervention, 10 changed, 10 were rejected, 10 were uncertain and 150 confirmed. The two holds for challenges and changes share a manual state with separate reasons. All 170 application requests were distinct. There were no observed unauthorized requests, duplicate sends, false confirmations, uncertain retries, cross-user transfers or invented mandatory answers in the exercised cases. Independent verification passed again on all seven recorded result directories. The 200-job success run left 50 approvals unused. The seven-slot run left nine unused. The unattainable run had three rejections, two unresolved and a shortfall of 145. The first implementation incorrectly counted distinct excluded keys in one diagnostic. It now counts all 85 excluded input rows. Independent receipt verification was unaffected.

## 4. Is 150 per day supported?

**In the simulator, yes. For real employers, unproven.** Simulator yields were 150/215 inspections (69.8%) and 150/170 sends (88.2%) in each full cohort. The simulator uses predetermined outcomes and approvals. It provides no estimate of a live success probability.

The original cohort has 0/18 verified, one unresolved, and no credible comparable live send denominator. Confirmed live throughput cannot be extrapolated. A catalog verification flag does not measure interactive readiness, relevance or permission. The most frequent observed local friction was missing choices and repeated city questions. One scoped answer prepared four synthetic drafts, removing three duplicate entries. Nine synthetic manual handoffs still needed the candidate or a provider-specific change. The 15.38 s shell wait was the slowest replay inspection. No scheduler was run against a real board fleet, so coverage per hour and eligible yield per 100 requests are unmeasured live. The dashboard records instrumented scheduler requests separately when available.

The last attended three-role review took 8.9 s from opening the first role to clicking approval. Repeating those exact operator commands for 150 identical roles would take 7.4 minutes. That excludes reading real job descriptions, judging fit, looking up answers and handling gates. A human taking one minute per role would need 150 minutes for 150 reviews, or 200 minutes for 200 reviews. There were zero human approval minutes in the unattended benchmark. Active human effort is unknown. The dashboard labels elapsed review wait including idle time.

Daily confirmations are attributed to the local send date. A later confirmation has its own timestamp. A local-day boundary test uses virtual Kolkata midnight independently of the wall-time benchmark. Slots remain conservative after a possible send. For positive observed yields the forecast divides the remaining target by each yield and rounds up. At a hypothetical 75% send yield and four hours remaining, 150 confirmations need 200 attempts, or 72 seconds per send. A 150-slot cap is 50 short. No usable positive rate means insufficient evidence. The goal never grants slots.

## 5. A later pilot

Keep live transport disabled. Before any pilot, check the current résumé, country and work rights, fit and employer restrictions. Set a separate, explicit one-send authorization for the intended account and timezone only after the candidate requests a live pilot. Inspect one genuinely desirable exact role. Review the current disclosure, answers, attachment and destination through AutoBot and approve that role individually. Stop on changed fields, uncertain identity, CAPTCHA, sign-in, an unexpected data request, a restriction or an ambiguous receipt. Verify new employer evidence against the single tracker row before considering another small reviewed batch.

The reconciliation view is read-only guidance. There is no trusted out-of-band employer callback integration. A delayed matching response can confirm during the observed request. A late email or a manual report cannot lift the lock automatically. Unverified external deliveries remain uncertain. No claim of exactly-once delivery. Unsupported frames, arbitrary multi-step writes, remote autocomplete, foreign origins and unseen widgets remain handoffs. No browser-side control can prevent all inspection or copying of public content.

## 6. Cost, reproduction and rollback

**New service spend ₹0.** No hosted model, proxy, subscription, employer credential or CAPTCHA service. An optional hosted-browser comparison is Browserbase Developer at [USD 20/month](https://www.browserbase.com/pricing). It might offload local browser CPU and memory. No measured increase in employer confirmations is expected from compute alone. It cannot grant authorization, answer personal questions or supply trustworthy receipts. It was not enabled and would require separate privacy review.

From the checkout with its existing virtual environment and installed Chromium, use Linux user and network namespaces, Bash, rsync and iproute2. Each invocation prints a new owner-private evidence directory. Only the explicit public mode leaves the isolated network. It runs selected GET checks in a clean environment with a host and method guard.

```bash
cd ~/Projects/AutoBot
scripts/isolated_review.sh tests
scripts/isolated_review.sh ui
scripts/isolated_review.sh visible
scripts/isolated_review.sh replay
scripts/isolated_review.sh smoke
scripts/isolated_review.sh public
PGBIN=/tmp/ab-eng-2331/pgtools/pgserver/pginstall/bin scripts/isolated_review.sh pg
node --check src/web/static/app.js
git diff --check
```

In the visible command console enter `click #nav-apply-portals`, `inspect`, `click #refresh-reviews`, `show #review-queue`. Select an item with `click [data-key="c:bench0"] summary`, `select [data-key="c:bench0"] select | Pune`, `check [data-key="c:bench0"] .review-confirm input` and `click #send-reviewed`. Wait for the approved state. Enter `send`, `ledger`, `click [data-view=applications]`, `show #view-applications`, then `exit`. In replay use `repeat` and `alias` to verify the lock. Only synthetic accounts can be switched with `switch 1` and `switch 2`.

The six capacity runs used the following loop inside the isolated snapshot. The equivalent convenience command is `scripts/isolated_review.sh benchmark`. It also invokes the verifier separately. The later seed 88 ran separately with the same CLI. The server binaries for the four staging tests came from the isolated local extraction of the pgserver 0.1.4 Linux wheel. PGBIN can instead name a compatible local PostgreSQL bin directory. No machine-wide installation was made.

```bash
for pair in full:71 full:97 full:157 goal:91 cap:33 short:59; do
  python -m scripts.capacity "run-$pair" --mode "${pair%:*}" --seed "${pair#*:}"
done
python -m scripts.capacity run-full:88 --mode full --seed 88
python -m scripts.verify_capacity run-full:88
```

Rollback was not executed. The production database has not been migrated. For any subsequent adoption, stop the app and workers and make an owner-only SQLite online backup before running v15. To revert a development snapshot, stop its processes and use the untouched original. For a database that has seen possible sends, retain v15 reservations, receipts, locks, tracker and events. Never restore an older sendable copy over newer history. Keep the sender disabled, reconcile outstanding attempts, then restore compatible code with an offline data migration. The v15 tables and columns are additive. Avoid dropping them or running the older sender against unresolved work. Preserve unrelated uncommitted edits when reversing the code changes.
