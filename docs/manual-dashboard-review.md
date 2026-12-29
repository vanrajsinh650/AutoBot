# AutoBot manual dashboard review

27 December 2026 · Chromium 158 · Local SQLite · Strict sign-in

The main run used four independent browser sessions on the same server. Two additional accounts verified startup with an empty database. I operated the dashboard through the browser, checked downloads, and inspected browser events and server logs. I did not run pytest or add automated test cases.

## Candidates and outcomes

| Input | What the browser showed |
| --- | --- |
| Project résumé at `data/resume/resume.pdf` | Six chunks, correct name and technical skills. A Python backend role scored 77.4. |
| [Texas A&M–Corpus Christi computer science sample](https://www.tamucc.edu/institutional-advancement/career-center/students/assets/documents/masters-comp-sci-resume.pdf) | Four chunks. A data engineering role scored 65.7 before changing the target roles and 80.7 afterward. |
| [San José State software engineering sample](https://cdn.uconnectlabs.com/wp-content/uploads/sites/255/2024/01/Resume_SoftwareEng-MS.pdf) | Four chunks. After the parser fix, the name and San Jose location came from the contact header. A QA role scored 92.4. Mobile edits survived navigation. |
| Manually entered graduate profile | The dashboard showed no résumé. A Kotlin and Java role scored 67.4. The downloaded pack and prepared Tracker entry belonged to this account. |

These scores are observations for synthetic postings. They do not measure hiring likelihood or establish work authorization. Both university samples describe education in India and the US.

## Browser findings and retests

| Area | Result |
| --- | --- |
| Sign-in and overview | Created accounts, signed out, signed back in and reopened saved settings in a new browser session. Checked the walkthrough, dashboard shortcuts, activity filters, scrolling toggle and log clearing. |
| Profile and settings | Rejected a CSV. Fixed the false ingestion badge, sample header parsing and filename display. Candidate settings now save through personal preferences. Global configuration remains administrator-only. Unspecified work authorization and sponsorship stayed blank. |
| Discover | The final board refresh reported 1,447 indexed jobs. Checked text search, remote and score filters, verified-opening date windows, country and sponsorship filters, pagination, reset and source health. Fixed remote imports, duplicate evaluations and the mismatch between percentage and fractional cutoffs. |
| Live search | One browser searched public listings in the United States and returned 17 matches. Tracker showed 17 discovered records after refresh. A second search stopped on request. The other session did not see the stop control. The server still runs one live search at a time. |
| Alerts and learned answers | Initially, another account could see alerts. After the fix, one account saw six matches and a second account saw none after rechecking. Re-evaluation produced zero duplicate notifications. Added, refreshed and deleted a learned answer. It stayed private. |
| Import and Evaluate | A private posting initially appeared under another account. After migration, each account could find its own posting but not the other's. Two accounts imported the same synthetic job independently and scored 68.7 and 73.4. A fourth account could not find it. |
| Prepare | Verified candidate names in separate text downloads. Approved edits survived download, further edits cleared approval and an unapproved edited draft also downloaded correctly. No employer received these materials. |
| Opportunities | Checked grid, grouping, platform filters, details, pagination, cutoff persistence, selection and clearing. Corrected false LinkedIn links and a platform badge that hid its own result. A posting without a destination produced a clear unavailable message. The US-only shortlist excluded the known Dubai role after rescoring. Ambiguous locations showed a warning. |
| Review queue | Enabled review in the isolated server with no submission worker. A non-reviewable selection was blocked. Opened the automatic preview, verified authorization was unchecked and cancelled. Queued a review, checked isolation in another account and removed it. Both temporary queues ended empty. |
| Tracker | Prepared packs now appear without manual confirmation. Checked search, status filtering and transitions. On the shared synthetic job one account moved to offer while the other remained submitted. Confirmation kept its evaluated score instead of assigning 85%. All submission statuses here were local records. |
| Clean startup | A new database accepted two registrations and an upload. A Java role scored 77.4, produced a downloadable pack and appeared in Tracker. The second account could not find that import. Settings survived a new login. |

## Verification boundaries

- Exercised an upgrade from schema 11 and a fresh schema 12 database. Both passed SQLite quick and foreign-key checks. Legacy imports without an identifiable owner are hidden. Older alerts previously stored under the default account cannot be reliably attributed to individual candidates.
- Python compilation, JavaScript syntax, targeted Ruff error checks and Git whitespace checks passed. The full Ruff scan reported 411 findings across touched Python files, matching the baseline by file, rule and message. Browser observations included expected 401 responses before sign-in and a Chromium WebGL performance warning on the overview. No server traceback appeared in either run.
- The browser sizes included 1440 × 940, 1024 × 820 and 390 × 844. Concurrency and performance benchmarking remain unverified.
- The production service and original database were untouched. No external submission, employer sign-in, verification code, Gmail or SMTP delivery, paid provider, background scheduler, administrator configuration, production load or recovery exercise was performed. The run used PDF and manual profile inputs. Word and plain-text uploads were outside the observed results.
