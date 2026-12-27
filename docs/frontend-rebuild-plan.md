# AutoBot Frontend Rebuild — Plan

## Goal
Rebuild `src/web/static/{index.html,app.css,app.js}` as a human-crafted, honest
review-only mission control. Remove AI-slop tells; keep 100% of real functionality.

## Product truth (from README + routes.py)
- AutoBot discovers/ranks jobs, prepares drafts, records confirmed applications.
- Submission is ALWAYS manual on the employer's site.
- Disabled routes (return 409 REVIEW_ONLY): /api/run, /api/portals/apply,
  /api/portals/apply-direct, /api/application/direct-apply, /api/application/submit-external.
- Live routes: /api/search/live, /api/stop, discovery, matching, packs, tracker,
  profile, config, learned-qa, browser/configure (admin), proofs, open-form.

## Test constraints (must keep)
- index.html: "AutoBot", "LangGraph State Machine Pipeline", data-view="mission",
  data-view="applications", browser-health-pill, browser-engine-text,
  browser-proc-status, browser-fallback-badge, admin-browser-config-card,
  cfg-browser-engine, cfg-experimental-browser-toggle
- app.css: "--primary:", .browser-health-badge, .browser-pulse-dot,
  .badge-fallback-ok, .badge-fallback-triggered
- app.js: "Mission Control", updateBrowserHealthUI, saveBrowserConfiguration,
  "/api/browser/configure"

## Remove (AI slop)
- Hardcoded fake data: "VANRAJ SOLANKI", "64 Senior Purged", "201 DISCOVERED",
  "101" badge, "resume.pdf (6 chunks)", "Priority #1 Python Developer" banner.
- 3D radar/scanner widget, 3D tilt effects, "DYNAMIC UI" badge.
- Emoji icons (⚡🚀💾🧠📸🔄🛡️🚫🌿🟧🔷✨🌐🔴).
- Web Audio synth SFX (decoration, not function).
- Inline styles (hundreds) → real CSS classes.
- Buttons for disabled routes: Start Run, 1-Click Apply, Apply with Bot,
  Dry Run / Watch Bot toggles, Re-Apply.
- Excessive ALL-CAPS micro-labels.

## Keep (real features)
- All 8 views, SSE telemetry + reconnect, terminal filters/copy/clear/autoscroll.
- Portals: filters, tabs, platform pills, grid/group, select+delete, delete all.
- Discovery: run, import, source health, keyword expansion, personalized, filters.
- Matching evaluate, Packs prepare/approve/download/confirm-linkedin.
- Tracker: search/filter/pagination/status-update/proof.
- Profile: upload, ingestion telemetry, sections, candidate details + preferences forms.
- Settings: config form, learned Q&A, admin browser engine.
- Modals: search setup, job details, proof lightbox + teach.
- Toasts, escapeHtml/safeUrl XSS guards, tabular numerals.

## Design system (autobot-frontend skill)
- Operate mode: telemetry density, no card sprawl.
- Palette: bg #080b10, surface #0e131b, border #202b3d; emerald #10b981 (active),
  cyan #06b6d4 (info), violet #8b5cf6 (dry-run), amber #f59e0b (warning),
  crimson #ef4444 (danger). WCAG AA.
- IBM Plex Sans + JetBrains Mono; tabular-nums on all numbers.
- One authored motion moment: pipeline node activation pulse.
- Themed browser surfaces: scrollbar, selection, focus ring, caret.

## Verification
- pytest tests/test_web.py tests/test_v221_mission_control_browser_ui.py
- impeccable detect on changed files
- Serve + screenshot each view.

## Resumed work: verified fixes
- Preserved the existing uncommitted dashboard redesign and separate
  `career-gps-redesign/` application.
- Fixed hidden controls being rendered by component display rules, including
  selection actions and unavailable LinkedIn/proof buttons.
- Connected Mission Control featured-job details and platform filters.
- Restore the previous approval checkbox state when saving fails; disable the
  checkbox during the request to prevent overlapping updates.
- Wrapped the mobile header so the search action stays within a 375px viewport.
- Added `tests/test_frontend_browser.py`: actual Chromium execution of the static
  assets with controlled API responses, without production data or external calls.
  The regressions were observed failing before their fixes.

### Verification evidence
- Full Python suite: 396 passed, 5 skipped, 7 Qdrant compatibility warnings.
- Following the final mobile CSS change, all 4 browser tests passed again.
- All 8 views exercised at 1440px and 375px; screenshots captured under
  `/tmp/autobot-frontend-artifacts/`. Reviewed desktop Mission Control and mobile
  portal/settings captures. Screenshot API data is synthetic test data.
- `node --check src/web/static/app.js`, Ruff on the new test file, and
  `git diff --check` passed.
- Separate Career GPS geometry tests: 2 passed; production build not verified.

### Remaining verification gaps
- The separately running dashboard and 4 staging Postgres checks require their
  services. External job searches/submissions were not run.
- Exhaustive feature parity, accessibility audit, and `impeccable detect` remain
  unverified. This checkpoint is not a claim that the entire rebuild is complete.

## Follow-up: backend integration and dialog accessibility
- Replaced obsolete live smoke assertions with review-only checks. The smoke
  test now supports empty portal lists, checks SSE connectivity and API failures,
  opens/closes job details, visits all views, and blocks external browser requests.
- Added `tests/test_dashboard_integration.py` to run that smoke test against a
  temporary real aiohttp server and isolated SQLite database, both empty and
  populated. No separately running dashboard is needed for these tests.
- The populated scenario saves candidate details through the UI, verifies the
  stored profile, evaluates a job, prepares a pack, verifies persisted approval,
  and downloads the pack. External LLM use and scheduled discovery are disabled.
- Dialogs now contain keyboard focus, make background controls inert, restore
  focus on close, and close nested proof/details dialogs in the correct order.
- Search setup now reads/writes the canonical `years_of_experience` and
  `sponsorship_required` settings. It still reads legacy aliases, preserves blank
  experience, and no longer supplies an invented two-year default.
- Chromium regression tests reproduced escaping dialog focus and ignored saved
  screening answers before the fixes, then passed with the corrected behavior.
- Follow-up full suite: 401 passed, 5 service-dependent skips, 8 Qdrant
  compatibility warnings. This run began before the final screening-field
  correction; the focused verification below covers that final change.
- Final focused run: 29 passed across `test_frontend_browser.py`,
  `test_dashboard_integration.py`, and `test_review_only_launch.py`.
- Final JavaScript syntax, Ruff on all three touched browser test files, and
  whitespace checks passed. Changes remain uncommitted.

## Career GPS visual direction (supersedes the original dark workbench palette)
User clarified that Career GPS is the parent product and visual reference for
AutoBot. Implemented its current paper/forest theme from `globals.css` and
`atlas.css`, local Inter/Instrument Serif fonts, contour artwork, compass GLB,
and responsive motion. Career GPS reference files remain unchanged.

AutoBot serves its own copied assets and licensed Three.js modules locally.
`career-gps.css` supplies the shared visual language across existing views;
`career-gps.js` connects compass milestones, visibility/reduced-motion handling,
and discovery navigation. `compass-scene.js` adapts the reference renderer.
The original functionality and API bindings remain in `app.js`.

Desktop and mobile screenshots: `/tmp/autobot-career-gps/`.
Initial browser/integration verification: 11 passed.
Live WebGL rendering was verified in Chromium: canvas ready, milestone controls
updated the caption, and no JavaScript errors were recorded. Mobile and desktop
Mission Control screenshots were visually inspected. Reduced-motion mode uses
the same reference artwork with functional milestone controls.

## Application Studio — supersedes the compass layout
The user rejected the compass and requested a new composition and richer motion.
Replaced it with horizontal workspace navigation, a full-width cinematic overview,
three selectable workflow chapters, and an original procedural Three.js scene.
The scene uses floating application cards, a faceted core, orbital rings and
particles, with three animated arrangements and pointer interaction. It is a
workflow illustration, not invented application data. It includes a pause control,
reduced-motion handling, offscreen/tab suspension, and a CSS 3D fallback.

Interaction design adds staggered entry, card lighting, tactile buttons and modal
transitions. The existing eight views and backend bindings are preserved.
References: Linear UI refresh (https://linear.app/changelog/2026-03-12-ui-refresh)
and spatial/parallax examples including Dogstudio
(https://www.creativebloq.com/web-design/parallax-scrolling-1131762).

Browser integration after fixing the inherited vertical navigation rule: 12 passed.
Desktop and mobile visual captures: `/tmp/autobot-studio-final/`.
Full suite: 436 passed, 4 skipped, 8 existing Qdrant warnings. After final surface
and workspace-composition refinements, all 12 focused browser/integration tests
passed again. Live WebGL, chapter switching, pause, navigation, desktop/mobile
captures, JavaScript syntax, Ruff and whitespace checks verified.
Final screenshots: `/tmp/autobot-studio-delivery/`.
