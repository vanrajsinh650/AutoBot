/* ════════════════════════════════════════════════════════════════
   AutoBot — Job Discovery & Application Review workbench
   Vanilla JS. No framework, no build step. Every number on screen
   comes from the backend. Reviewed application controls require
   a signed-in account and an explicitly enabled worker.
   ════════════════════════════════════════════════════════════════ */

(function () {
  "use strict";

  // ── State ──────────────────────────────────────────────────────
  const state = {
    activeView: "mission",
    isRunning: false,
    currentNode: "idle",
    config: null,
    jobsOffset: 0,
    jobsLimit: 20,
    jobsTotal: 0,
    sseSource: null,
    logFilter: "all",
    autoScroll: true,
    featuredJobs: [],
    reqSeq: { portals: 0, discovery: 0, canon: 0, jobs: 0 },
    portals: {
      category: "all",
      platform: "all",
      search: "",
      minScore: 0.60,
      viewMode: localStorage.getItem("autobot_portal_view") || "grid",
      jobs: [],
      platforms: {},
      selected: new Set(),
      batchSize: 25,
      loading: false,
    },
    canonical: {
      freshness: "7d",
      country: "",
      provider: "",
      visa: "",
      intl: "",
      search: "",
      offset: 0,
      limit: 30,
      total: 0,
    },
  };

  // ── Tiny DOM helpers ───────────────────────────────────────────
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  function escapeHtml(value) {
    if (value == null) return "";
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  // Only plain http(s) links may reach an href sink.
  function safeUrl(url) {
    const s = String(url == null ? "" : url).trim();
    if (!/^https?:\/\//i.test(s) || /[\x00-\x1f\x7f"<>]/.test(s)) return "#";
    try {
      return new URL(s).href;
    } catch {
      return "#";
    }
  }

  function fmtPct(score) {
    const n = Number(score);
    if (!isFinite(n)) return "—";
    return Math.round(n <= 1 ? n * 100 : n) + "%";
  }

  function fmtWhen(raw) {
    if (!raw) return "—";
    const d = new Date(raw);
    if (isNaN(d)) return "—";
    return d.toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });
  }

  function fmtDay(raw) {
    if (!raw) return "—";
    return String(raw).slice(0, 10);
  }

  function initials(name) {
    const parts = String(name || "").trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return "–";
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  }

  function friendlyError(err, fallback) {
    if (!err) return fallback || "Something went wrong. Please try again.";
    if (err.name === "AbortError") return "Request timed out. The server or employer portal took too long to respond.";
    const msg = String(err.message || "").trim();
    if (/failed to fetch|networkerror|load failed/i.test(msg)) {
      return "Could not reach the AutoBot server. Check that the dashboard is running and try again.";
    }
    return msg || fallback || "Something went wrong. Please try again.";
  }

  function setBtnLoading(btn, loading, busyLabel) {
    if (!btn) return;
    const labelEl = btn.querySelector("span") || btn;
    if (loading) {
      if (btn.dataset.origLabel == null) btn.dataset.origLabel = labelEl.textContent;
      btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
      if (busyLabel) labelEl.textContent = busyLabel;
    } else {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      if (btn.dataset.origLabel != null) {
        labelEl.textContent = btn.dataset.origLabel;
        delete btn.dataset.origLabel;
      }
    }
  }

  function resolveLinkHtml(stableId, publicFormUrl, linkClass, defaultLabel) {
    if (publicFormUrl) {
      return '<a class="' + linkClass + '" href="' + escapeHtml(safeUrl(publicFormUrl)) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(defaultLabel || "Apply form") + "</a>";
    }
    const enc = encodeURIComponent(stableId);
    return '<a class="' + linkClass + ' btn-resolve-open-form" href="/api/jobs/' + enc + '/open-form" data-resolve-url="/api/jobs/' + enc + '/resolve-apply-url" data-ready-label="Apply form" target="_blank" rel="noopener noreferrer">' + escapeHtml(defaultLabel || "Find form") + "</a>";
  }

  // ── Toasts ─────────────────────────────────────────────────────
  function toast(message, type) {
    type = type || "success";
    const stack = $("#toast-container");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = "toast toast-" + type;
    el.setAttribute("role", type === "error" || type === "warning" ? "alert" : "status");
    el.innerHTML = '<span class="toast-dot" aria-hidden="true"></span><span></span>';
    el.lastElementChild.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.classList.add("is-leaving");
      setTimeout(() => el.remove(), 260);
    }, 4200);
  }

  // ── API wrapper ────────────────────────────────────────────────
  async function api(url, options) {
    const opts = Object.assign({}, options || {});
    const timeoutMs = opts.timeoutMs || 0;
    delete opts.timeoutMs;
    let timer = null;
    let controller = null;
    if (timeoutMs > 0 && !opts.signal) {
      controller = new AbortController();
      opts.signal = controller.signal;
      timer = setTimeout(() => controller.abort(), timeoutMs);
    }
    let res;
    try {
      res = await fetch(url, opts);
    } catch (netErr) {
      if (timer) clearTimeout(timer);
      const wrapped = new Error(friendlyError(netErr));
      wrapped.cause = netErr;
      throw wrapped;
    } finally {
      if (timer) clearTimeout(timer);
    }
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON */ }
    if (!res.ok) {
      const serverMsg = data && (data.error || data.detail || data.message);
      const fallback = res.status >= 500
        ? "Server error (" + res.status + "). Check the dashboard logs and try again."
        : "Request failed (HTTP " + res.status + ").";
      const err = new Error(serverMsg || fallback);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }
  const get = (url) => api(url);
  const post = (url, body) => api(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const put = (url, body) => api(url, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const del = (url) => api(url, { method: "DELETE" });

  // ── View switching ─────────────────────────────────────────────
  const VIEW_TITLES = {
    mission: "Mission Control",
    discovery: "Job Discovery",
    matching: "Fit & Eligibility",
    packs: "Application Packs",
    "apply-portals": "Apply Portals",
    applications: "Applications Tracker",
    profile: "Profile & Vector Memory",
    settings: "Agent Parameters",
  };

  function switchView(name) {
    state.activeView = name;
    $("#view-scroll").scrollTop = 0;
    $$(".nav-item").forEach(btn => {
      btn.classList.toggle("active", btn.dataset.view === name);
      if (btn.dataset.view === name) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + name));
    $("#page-title").textContent = VIEW_TITLES[name] || "Mission Control";
    closeSidebar();
    $("#page-title").focus({ preventScroll: true });

    if (name === "applications") loadJobs();
    if (name === "apply-portals") loadPortals();
    if (name === "profile") { loadProfile(); loadProfileFacts(); }
    if (name === "settings") { loadConfig(); loadLearnedQa(); loadModeSettings(); loadSavedAnswers(); }
    if (name === "discovery") { loadDiscoveryJobs(); loadSourceHealth(); loadKeywordExpansion(); loadUniversalDiscovery(); }
  }

  // ── Sidebar (mobile) ───────────────────────────────────────────
  function openSidebar() {
    $("#btn-menu").setAttribute("aria-expanded", "true");
    $("#btn-menu").setAttribute("aria-label", "Close navigation");
    $("#sidebar").classList.add("is-open");
    $("#sidebar-scrim").classList.add("is-open");
  }
  function closeSidebar() {
    $("#btn-menu").setAttribute("aria-expanded", "false");
    $("#btn-menu").setAttribute("aria-label", "Open navigation");
    $("#sidebar").classList.remove("is-open");
    $("#sidebar-scrim").classList.remove("is-open");
  }

  // ── Pipeline visualizer ────────────────────────────────────────
  const NODE_ORDER = ["search", "filter", "evaluate", "apply", "record", "advance"];

  function updateGraphNode(nodeName) {
    const node = String(nodeName || "").toLowerCase().trim();
    state.currentNode = node;
    const idx = NODE_ORDER.indexOf(node);
    $$(".pnode").forEach((el) => {
      const elIdx = NODE_ORDER.indexOf(el.dataset.node);
      el.classList.toggle("active", el.dataset.node === node && node !== "idle");
      el.classList.toggle("done", idx > -1 && elIdx > -1 && elIdx < idx);
    });
    const pill = $("#pipeline-status");
    const text = $("#pipeline-status-text");
    if (node === "idle") {
      pill.classList.remove("is-running");
      text.textContent = "Idle";
    } else {
      pill.classList.add("is-running");
      text.textContent = "Running · " + node;
    }
  }

  // ── Telemetry terminal ─────────────────────────────────────────
  function appendLog(level, message) {
    const feed = $("#terminal-feed");
    if (!feed) return;
    const lvl = String(level || "info").toLowerCase();
    const line = document.createElement("div");
    line.className = "log-line";
    line.dataset.level = lvl;
    if (state.logFilter !== "all" && lvl !== state.logFilter) line.hidden = true;

    const time = document.createElement("span");
    time.className = "log-time";
    time.textContent = "[" + new Date().toLocaleTimeString() + "]";

    const tag = document.createElement("span");
    const tagNames = { info: "INFO", success: "OK", warning: "WARN", error: "ERR" };
    tag.className = "log-tag tag-" + (tagNames[lvl] ? lvl : "info");
    tag.textContent = tagNames[lvl] || "INFO";

    const msg = document.createElement("span");
    msg.className = "log-msg";
    msg.textContent = String(message == null ? "" : message);

    line.append(time, tag, msg);
    feed.appendChild(line);

    while (feed.childElementCount > 300) feed.removeChild(feed.firstElementChild);
    if (state.autoScroll) feed.scrollTop = feed.scrollHeight;
  }

  function applyLogFilter() {
    $$("#terminal-feed .log-line").forEach((line) => {
      line.hidden = state.logFilter !== "all" && line.dataset.level !== state.logFilter;
    });
    if (state.autoScroll) {
      const feed = $("#terminal-feed");
      feed.scrollTop = feed.scrollHeight;
    }
  }

  // ── SSE ────────────────────────────────────────────────────────
  function initSSE() {
    if (state.sseSource) state.sseSource.close();
    const source = new EventSource("/api/events");
    state.sseSource = source;

    source.addEventListener("status", (e) => {
      try {
        const data = JSON.parse(e.data);
        setRunningState(data.state === "running");
        updateGraphNode(data.node);
      } catch (_) { /* ignore malformed frame */ }
    });

    source.addEventListener("log", (e) => {
      try {
        const data = JSON.parse(e.data);
        appendLog(data.level || "info", data.message || "");
      } catch (_) { /* ignore */ }
    });

    source.addEventListener("portal_update", () => {
      loadPortals();
      loadMissionFeatured();
      loadStatus();
    });

    source.onopen = () => {
      $("#sse-dot").classList.remove("conn-dot-idle");
      $("#sse-text").textContent = "Telemetry connected";
    };
    source.onerror = () => {
      $("#sse-dot").classList.add("conn-dot-idle");
      $("#sse-text").textContent = "Reconnecting…";
      setTimeout(initSSE, 4000);
    };
  }

  function setRunningState(running) {
    state.isRunning = running;
    const agentDot = $("#agent-dot");
    const agentText = $("#agent-text");
    agentDot.classList.toggle("conn-dot-idle", !running);
    agentDot.classList.toggle("is-busy", running);
    agentText.textContent = running ? "Search running" : "Agent idle";
    $("#btn-stop-run").disabled = !running;
    $("#btn-search-chrome").disabled = running;
  }

  // ── Status & metrics ───────────────────────────────────────────
  async function loadStatus() {
    try {
      const data = await get("/api/status");
      setRunningState(data.status === "running");
      updateGraphNode(data.current_node);

      if (data.llm_provider) $("#llm-provider-badge").textContent = String(data.llm_provider).toLowerCase();
      if (data.browser_health) updateBrowserHealthUI(data.browser_health);

      const stats = data.stats || {};
      $("#metric-total").textContent = stats.total ?? 0;
      $("#metric-applied").textContent = stats.applied ?? 0;
      $("#metric-dry-run").textContent = stats.dry_run ?? 0;
      $("#metric-skipped").textContent = stats.skipped ?? 0;

      if (data.qdrant_collection) {
        $("#profile-vector-info").textContent = "Qdrant · " + data.qdrant_collection;
      }
    } catch (err) {
      console.error("status load failed:", err);
    }
  }

  // ── Browser health (admin engine control) ──────────────────────
  function updateBrowserHealthUI(health) {
    if (!health) return;
    const isObscura = health.active_engine === "obscura";
    $("#browser-engine-text").textContent = isObscura ? "Obscura v0.2.7" : "Chromium";
    $("#engine-badge").textContent = health.active_engine || "chromium";
    $("#browser-proc-status").textContent = String(health.process_status || "ready").toLowerCase();

    const pulse = $("#browser-pulse-indicator");
    pulse.classList.toggle("fallback", Boolean(health.fallback_active));

    const fallback = $("#browser-fallback-badge");
    if (health.fallback_active) {
      fallback.className = "badge-fallback-triggered";
      fallback.textContent = "fallback active";
    } else {
      fallback.className = "badge-fallback-ok";
      fallback.textContent = "fallback standby";
    }

    // Admin-only engine card
    const card = $("#admin-browser-config-card");
    if (health.is_admin) {
      card.hidden = false;
      $("#cfg-browser-engine").value = health.active_engine || "chromium";
      $("#cfg-experimental-browser-toggle").checked = Boolean(health.experimental_backend && health.experimental_backend.enabled);
      $("#info-active-engine").textContent = health.active_engine || "chromium";
      $("#info-proc-status").textContent = health.process_status || "ready";
      $("#info-last-health").textContent = health.last_health_check ? fmtWhen(health.last_health_check) : "—";
      $("#info-fallback-status").textContent = health.fallback_status || "standby";

      const locked = Boolean(health.active_application);
      $("#cfg-browser-engine").disabled = locked;
      $("#cfg-experimental-browser-toggle").disabled = locked;
      $("#btn-save-browser-config").disabled = locked;
      $("#btn-save-browser-config").title = locked ? "Locked during an active run" : "";
    } else {
      card.hidden = true;
    }
  }

  async function saveBrowserConfiguration() {
    const engine = $("#cfg-browser-engine").value;
    const experimental = $("#cfg-experimental-browser-toggle").checked;
    if (engine === "obscura" && !experimental) {
      toast("Enable the experimental backend before selecting Obscura.", "error");
      return;
    }
    try {
      const data = await post("/api/browser/configure", {
        engine: engine,
        experimental_enabled: experimental,
      });
      toast("Browser engine configuration updated.");
      const receipt = $("#browser-config-status-msg");
      receipt.hidden = false;
      setTimeout(() => { receipt.hidden = true; }, 3000);
      updateBrowserHealthUI(data.browser_health);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // ── Mission: candidate strip ───────────────────────────────────
  async function loadCandidateStrip() {
    try {
      const [profile, prefs] = await Promise.all([
        get("/api/candidate/profile").catch(() => ({})),
        get("/api/candidate/preferences").catch(() => ({})),
      ]);

      const name = profile.full_name || "";
      $("#cand-name").textContent = name || "No profile yet";
      $("#cand-avatar").textContent = initials(name);

      const headlineTag = $("#cand-headline-tag");
      if (profile.headline) {
        headlineTag.hidden = false;
        headlineTag.textContent = profile.headline;
      } else {
        headlineTag.hidden = true;
      }

      const locTag = $("#cand-location-tag");
      const loc = profile.location || profile.country || "";
      if (loc) {
        locTag.hidden = false;
        locTag.textContent = loc;
      } else {
        locTag.hidden = true;
      }

      const skills = (profile.technical_skills || profile.primary_skills || []).slice(0, 6);
      $("#cand-skills").innerHTML = skills
        .map((s) => '<span class="skill-tag">' + escapeHtml(s) + "</span>")
        .join("");

      // Fit cutoff from preferences/config
      const cutoff = prefs.min_fit_threshold != null ? prefs.min_fit_threshold : null;
      $("#meta-cutoff").textContent = cutoff != null ? "≥ " + cutoff + "% fit" : "—";
    } catch (_) { /* strip stays in empty state */ }
  }

  async function loadVectorMeta() {
    try {
      const data = await get("/api/profile");
      const file = String(data.path || "resume.pdf").split("/").pop();
      $("#meta-vector").textContent = data.found
        ? file + " · " + (data.total_chunks || 0) + " chunks"
        : "no resume on disk";
    } catch (_) {
      $("#meta-vector").textContent = "—";
    }
  }

  // ── Mission: featured portals ──────────────────────────────────
  async function loadMissionFeatured() {
    const box = $("#mission-featured");
    if (!box) return;
    try {
      const data = await get("/api/apply-portals?limit=6");
      const jobs = data.jobs || [];

      state.featuredJobs = jobs;

      const navCount = $("#nav-count-portals");
      if (data.grand_total != null) {
        navCount.hidden = data.grand_total === 0;
        navCount.textContent = data.grand_total;
      }
      $("#meta-portals").textContent = data.grand_total != null ? data.grand_total : jobs.length;
      if ($("#eng-matching-jobs")) {
        $("#eng-matching-jobs").textContent = String(data.grand_total != null ? data.grand_total : jobs.length);
      }

      if (!jobs.length) {
        box.innerHTML =
          '<div class="empty-state"><strong>No matched opportunities yet</strong>' +
          "<span>Run a discovery or a live search to collect postings.</span></div>";
        return;
      }

      box.innerHTML = jobs.map((job, idx) => featuredCard(job, idx)).join("");
    } catch (err) {
      box.innerHTML = '<div class="empty-state"><strong>Could not load matches</strong><span>' + escapeHtml(err.message) + "</span></div>";
    }
  }

  function featuredCard(job, idx) {
    const stableId = job.stable_id || job.id;
    const pct = Math.round((job.match_score || 0) * 100);
    const tier = pct >= 80 ? "badge-emerald" : pct >= 60 ? "badge-cyan" : "badge-dim";
    const liUrl = linkedinUrlFor(job);
    const formHtml = resolveLinkHtml(stableId, job.public_form_url, "btn btn-ghost btn-xs", job.public_form_url ? "Apply form" : "Find public form");
    return (
      '<div class="featured-card" data-idx="' + idx + '">' +
        '<div class="featured-top">' +
          platformBadge(job) +
          '<span class="badge ' + tier + '">' + pct + "% fit</span>" +
        "</div>" +
        '<div class="featured-role">' + escapeHtml(job.title) + "</div>" +
        '<div class="featured-sub">' + escapeHtml(job.company) + " · " + escapeHtml(job.location || "Location not specified") + "</div>" +
        '<div class="featured-actions">' +
          formHtml +
          (liUrl ? '<a class="btn btn-ghost btn-xs" href="' + escapeHtml(safeUrl(liUrl)) + '" target="_blank" rel="noopener noreferrer">LinkedIn</a>' : "") +
          '<button class="btn btn-ghost btn-xs btn-featured-view" data-idx="' + idx + '">Details</button>' +
        "</div>" +
      "</div>"
    );
  }

  // ── Platform helpers ───────────────────────────────────────────
  function isEasyApply(job) {
    return (
      job.apply_type === "Easy Apply" ||
      job.is_easy_apply === true ||
      String(job.platform || "").toLowerCase().includes("easy apply") ||
      job.platform_category === "linkedin"
    );
  }

  function platformName(job) {
    const p = String(job.platform || "").toLowerCase();
    if (isEasyApply(job)) return "LinkedIn (Easy Apply)";
    if (p.includes("greenhouse")) return "Greenhouse";
    if (p.includes("ashby")) return "Ashby";
    if (p.includes("lever")) return "Lever";
    if (p.includes("workday")) return "Workday";
    if (p.includes("smartrecruiters")) return "SmartRecruiters";
    if (p.includes("icims")) return "iCIMS";
    if (p.includes("oracle")) return "Oracle Cloud";
    if (p.includes("linkedin")) return "LinkedIn (External Form)";
    return job.platform || "Direct ATS";
  }

  function platformBadge(job, asButton) {
    const easy = isEasyApply(job);
    const name = platformName(job);
    const cls = easy ? "is-easy" : "is-ext";
    const icon = easy
      ? '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M19 3a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h14m-.5 15.5v-5.3a3.26 3.26 0 0 0-3.26-3.26c-.85 0-1.84.52-2.28 1.3v-1.11h-2.79v8.37h2.79v-4.93c0-.77.62-1.4 1.39-1.4a1.4 1.4 0 0 1 1.4 1.4v4.93h2.75M6.46 8.76a1.64 1.64 0 1 0 0-3.28 1.64 1.64 0 0 0 0 3.28m1.4 9.74v-8.37H5.06v8.37z"/></svg>'
      : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><path d="M15 3h6v6"/><path d="M10 14 21 3"/></svg>';
    const inner = icon + "<span>" + escapeHtml(name) + "</span>";
    if (asButton === false) {
      return '<span class="platform-badge ' + cls + '">' + inner + "</span>";
    }
    const filterPlatform = job.platform || name;
    return (
      '<button type="button" class="platform-badge ' + cls + ' btn-filter-platform" data-platform="' + escapeHtml(filterPlatform) + '" title="Filter by ' + escapeHtml(name) + '">' +
        inner +
      "</button>"
    );
  }

  function linkedinUrlFor(job) {
    const stableId = String(job.stable_id || job.id || "");
    const digits = stableId.match(/^(?:linkedin[:_])?(\d{6,15})$/i)?.[1];
    if (job.linkedin_url) return job.linkedin_url;
    if (digits && (isEasyApply(job) || String(job.platform || "").toLowerCase().includes("linkedin") || String(job.source_name || "").toLowerCase().includes("linkedin"))) {
      return "https://www.linkedin.com/jobs/view/" + digits + "/";
    }
    if (job.url && String(job.url).includes("linkedin.com")) return job.url;
    return "";
  }

  // ── Apply Portals view ─────────────────────────────────────────
  const reviewEndpoint = "/api/applications/reviewed";
  let reviewTimer;
  let searchTimer;

  function setCutoff(score) {
    const percent = Math.round(score * 100);
    state.portals.minScore = score;
    $("#portal-threshold-slider").value = percent;
    $("#portal-threshold-val").textContent = percent + "%";
    $("#search-modal-threshold").value = percent;
    $("#search-modal-threshold-display").textContent = percent + "%";
    $("#pref-min-fit").value = percent;
  }

  const mailboxEndpoint = "/api/v1/mailbox";
  async function loadMailbox() {
    const panel = $("#mailbox-panel");
    try {
      const status = await get(mailboxEndpoint);
      panel.hidden = false;
      $("#mail-connect").hidden = !status.available || status.connected;
      $("#mail-check").hidden = $("#mail-disconnect").hidden = !status.connected;
      if (status.available) {
        $("#mailbox-info").textContent = status.connected
          ? "Gmail connected for this session. Check the latest 8 inbox messages for hiring platform mail from the past 15 minutes. Open Gmail to verify the sender and enter any code on the employer site."
          : "Optional read-only Gmail access for your AutoBot sign-in address. Google grants access to message metadata. We check only sender and arrival time on request. No message bodies, codes or sending access. Connecting takes you to Google and reloads this page.";
      }
    } catch { panel.hidden = true; }
  }

  async function mailboxAction(action, button) {
    const result = $("#mail-result");
    button.disabled = true;
    result.textContent = "Please wait…";
    try {
      const data = await post(mailboxEndpoint + "/" + action, {});
      if (action === "connect") {
        const url = new URL(data.url);
        if (url.origin !== "https://accounts.google.com") throw new Error("Invalid sign-in destination.");
        location.assign(url.href);
        return;
      }
      if (action === "check") {
        result.textContent = data.arrivals.map(m => m.provider + " · " + new Date(m.received * 1000).toLocaleTimeString()).join("  /  ")
          || "No recent messages from recognized hiring platforms. Check your inbox and spam folder directly.";
      } else {
        result.textContent = data.revoked ? "Gmail disconnected." : "Disconnected locally. Review access in your Google Account.";
        await loadMailbox();
      }
    } catch (err) {
      result.textContent = err.message;
      await loadMailbox();
    } finally { button.disabled = false; }
  }

  async function previewAutomatic() {
    const selected = state.portals.jobs.filter(j => state.portals.selected.has(String(j.id)));
    if (!selected.length || selected.length > state.portals.batchSize || selected.some(j => !j.can_queue))
      return toast("Select 1–" + state.portals.batchSize + " roles with a Review form button.", "warning");
    const button = $("#auto-selected");
    button.disabled = true;
    try {
      const {previews} = await post(reviewEndpoint, {action:"preview", items:selected.map(j => ({key:j.id}))});
      const details = $("#auto-contact");
      details.replaceChildren();
      for (const [key, label] of Object.entries({version_name:"Résumé",full_name:"Name",email:"Email",phone:"Phone",
          linkedin_url:"LinkedIn",github_url:"GitHub",portfolio_url:"Portfolio"})) {
        if (!previews[0][key]) continue;
        const term = document.createElement("dt"), value = document.createElement("dd");
        term.textContent = label;
        value.textContent = previews[0][key];
        details.append(term, value);
      }
      $("#auto-roles").replaceChildren(...previews.map(p => {
        const row = document.createElement("li"), link = document.createElement("a");
        link.textContent = p.title + " · " + p.company + " (" + new URL(p.apply_url).hostname + ")";
        link.href = safeUrl(p.apply_url);
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        row.append(link);
        return row;
      }));
      const dialog = $("#auto-dialog");
      $("#auto-confirm").checked = false;
      $("#auto-form").onsubmit = async event => {
        event.preventDefault();
        if (!$("#auto-confirm").checked) return;
        const items = previews.map(p => ({key:p.key,revision:p.revision,confirmed:true}));
        if (await queueRequest("automatic", items, $("#auto-submit"))) dialog.close();
      };
      dialog.showModal();
    } catch (err) { toast(friendlyError(err), "error"); }
    finally { button.disabled = false; }
  }

  let reviewCursor = "";
  let reviewPages = [];
  function queueUrl() {
    return reviewEndpoint + (reviewCursor ? "?cursor=" + encodeURIComponent(reviewCursor) : "");
  }
  async function reviewControl(body, onSuccess) {
    try {
      const result = await post(queueUrl(), body);
      onSuccess?.();
      renderQueue(result);
    } catch (error) { toast(friendlyError(error), "error"); }
  }

  function reviewButton(title, action) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-ghost btn-sm";
    btn.textContent = title;
    btn.onclick = action;
    return btn;
  }

  function renderDiagnostics(report, limits, groups, cursor, forceAttention = false) {
    const pause = $("#review-pause");
    pause.textContent = limits.paused ? "Resume queue" : "Pause queue";
    pause.onclick = () => reviewControl({action:limits.paused ? "resume" : "pause"});
    const previous = $("#reviews-back"), next = $("#reviews-next");
    previous.disabled = !reviewPages.length;
    next.disabled = !cursor;
    const page = (offset) => {
      reviewCursor = offset;
      refreshQueue();
    };
    previous.onclick = () => page(reviewPages.pop() || "");
    next.onclick = () => { reviewPages.push(reviewCursor); page(cursor); };
    $("#reviews-page").textContent = "Page " + (reviewPages.length + 1);
    const plan = report.plan, counts = report.states;
    $("#queue-mode").textContent = [
      limits.fixture ? "Local simulation" : limits.enabled && limits.cap ? "Reviewed sending" : "Live sending off",
      limits.paused ? "Paused" : "Active",
      limits.used + " of " + limits.cap + " daily slots used or reserved",
      limits.zone,
    ].join(" · ");
    const format = (values) => values ? values.map(x => (x / 1000).toFixed(2)).join(" / ") + " s" : "no sample";
    const metrics = $("#queue-metrics");
    metrics.replaceChildren();
    const line = text => {
      const p = document.createElement("p");
      p.textContent = text;
      metrics.append(p);
    };
    line(report.inspected + " inspected · " + (counts.review || 0) + " awaiting review · " + (counts.approved || 0) + " approved");
    if (report.awaiting_approval != null) {
      line(report.waiting + " missing required answers · " + report.awaiting_approval + " awaiting approval · " +
        report.duplicate_holds + " duplicate holds · " + report.closed + " closed");
      line("Mean attempt time today " + (report.mean_attempt_ms == null ? "unavailable" : (report.mean_attempt_ms / 1000).toFixed(1) + " s") +
        " · Estimated completion unavailable until supply and review time are known · Local worker service fees ₹0");
    }
    line((counts.manual || 0) + " manual · " + (counts.rejected || 0) + " rejected · " + plan.unresolved + " uncertain");
    line("Today’s measured cohort has " + plan.confirmed + " confirmations from " + plan.inspected +
      " completed inspections and " + plan.sent + " transmissions. Unresolved sends count against the limit.");
    line(plan.remaining === 0 ? "Goal reached." : plan.needed_sends == null ? "Insufficient evidence to forecast confirmations." :
      "At today’s observed yield, about " + plan.needed_inspections + " more inspections and " + plan.needed_sends +
      " sends are needed. Budget " + plan.seconds_per_send + " seconds per send. Missing slots at this limit " + plan.cap_gap + ".");
    line("Median / p95 inspection " + format(report.timings.inspection_ms) + " · attempt " + format(report.timings.attempt_ms) +
      " · review wait " + report.review_wait_min + " min including idle time.");
    const rate = n => n == null ? "no sample" : (100*n).toFixed(1) + "%";
    line("Confirmation share per completed inspection " + rate(plan.inspection_yield) +
      " · per transmission " + rate(plan.send_yield) + " · 95% Wilson interval " +
      (plan.interval ? plan.interval.map(rate).join(" to ") : "insufficient evidence"));
    line("Current ceilings · " + (counts.approved || 0) +
      " approvals · " + plan.slots + " slots · " + (report.throughput_ceiling ?? "unknown") + " attempts at median speed. Active review time is unmeasured.");
    $("#measure-supply").onclick = async (event) => {
      const button = event.currentTarget;
      const label = $("#queue-supply");
      button.disabled = true;
      label.textContent = "Counting current matches… You can continue reviewing.";
      try {
        const stats = await get(reviewEndpoint + "?supply=1");
        const c = stats.coverage;
        label.textContent = new Date().toLocaleTimeString() + " · " + stats.discovered + " matched records · " +
          stats.eligible + " eligible · " + stats.forms + " verified forms including prior work. " +
          (c.requests ? "Past hour · " + c.boards + " boards synced · " + c.requests + " measured requests · " +
          c.eligible_per_100 + " new eligible verified forms per 100 requests · average fetch / processing " +
          c.fetch_ms + " / " + c.process_ms + " ms." : "No measured board requests in the past hour.");
      } catch (error) {
        label.textContent = friendlyError(error);
      } finally {
        button.disabled = false;
      }
    };
    if (report.cooldown_s) line("Longest active provider cooldown " + report.cooldown_s + " s.");
    for (const [issue, count] of report.blockers) line(count + " · " + issue.replaceAll("_"," ") + " · " +
      (issue === "uncertain" ? "Check employer records before any further action." :
       issue === "dynamic_change" ? "Inspect again and review the changed questions." :
       "Open the role for the employer link and next step."));
    for (const [provider, reason, count] of report.providers) line(provider + " · " + reason.replaceAll("_"," ") + " · " + count);
    const box = $("#question-groups");
    renderAttentionBox(groups, forceAttention);
    if (box.contains(document.activeElement) || box.querySelector("[data-edited]")) return;
    box.replaceChildren();
    for (const group of groups) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = group.label + " · " + group.count + (group.count === 1 ? " role" : " roles");
      details.append(summary);
      for (const role of group.roles) {
        const p = document.createElement("p");
        p.textContent = role.company + " · " + role.title + " — " + role.wording;
        details.append(p);
      }
      const field = document.createElement(group.options.length ? "select" : "input");
      field.className = group.options.length ? "select" : "input";
      field.setAttribute("aria-label", group.label);
      if (group.options.length) {
        field.add(new Option("Choose an answer", ""));
        for (const v of group.options) field.add(new Option(v, v));
      }
      field.value = group.value || "";
      const opt = document.createElement("label"), remember = document.createElement("input");
      remember.type = "checkbox";
      remember.checked = group.remembered;
      opt.append(remember, " Save for future matching questions");
      const act = action => {
        reviewControl({action, scope:group.scope, revision:group.revision, value:field.value, remember:remember.checked}, () => box.replaceChildren());
      };
      details.addEventListener("input", () => { details.dataset.edited = "1"; });
      details.append(field, opt, reviewButton("Update drafts", () => act("reuse")));
      if (group.remembered) details.append(reviewButton("Forget answer", () => act("forget")));
      box.append(details);
    }
  }

  function renderAttentionBox(groups, force = false) {
    const container = $("#attention-box");
    const itemsEl = $("#attention-items");
    if (!container || !itemsEl) return;
    if (!force && (itemsEl.querySelector("input:focus, select:focus, textarea:focus") || itemsEl.querySelector("[data-edited]"))) return;
    const pending = (groups || []).filter(g => g.count > 0 && !g.value);
    container.hidden = pending.length === 0;
    if (!pending.length) { itemsEl.replaceChildren(); return; }
    const cards = pending.map(group => {
      const card = document.createElement("div");
      card.className = "attention-card";
      const title = document.createElement("strong");
      title.textContent = group.label;
      const meta = document.createElement("div");
      meta.className = "attention-meta";
      const employers = [...new Set((group.roles || []).map(r => r.company).filter(Boolean))].join(", ");
      meta.textContent = [
        group.count + (group.count === 1 ? " application affected" : " applications affected"),
        employers ? "Employer: " + employers : "",
        group.currency ? "Currency: " + group.currency : "",
        group.units ? "Units: " + group.units : "",
        group.country ? "Country: " + group.country : "",
      ].filter(Boolean).join(" · ");
      const why = document.createElement("p");
      why.className = "field-hint";
      why.textContent = group.reason || "AutoBot needs your verified answer.";
      card.append(title, meta, why);
      if (group.suggestion) {
        const sug = document.createElement("p");
        sug.className = "field-hint";
        sug.textContent = "Suggested from evidence: " + group.suggestion + (group.suggestion_evidence ? " (" + group.suggestion_evidence + ")" : "");
        card.append(sug);
      }
      const input = document.createElement(group.options?.length ? "select" : "input");
      input.className = group.options?.length ? "select" : "input";
      input.setAttribute("aria-label", group.label);
      if (group.options?.length) {
        input.add(new Option("Choose an answer", ""));
        for (const opt of group.options) input.add(new Option(opt, opt));
      } else if (group.type === "city") {
        input.placeholder = "City, State, Country";
      }
      input.value = group.value || group.suggestion || "";
      input.addEventListener("input", () => { card.dataset.edited = "1"; });
      const actions = document.createElement("div");
      actions.className = "attention-actions";
      const sendChoice = async (choice) => {
        try {
          const res = await post("/api/v1/applications/attention", {
            action: "reuse",
            choice,
            scope: group.scope,
            revision: group.revision,
            value: input.value,
          });
          delete card.dataset.edited;
          renderQueue(res, { forceAttention: true });
          loadEngineSummary();
          toast(choice === "skip" ? "Affected application skipped." : "Answer saved.");
        } catch (err) { toast(friendlyError(err), "error"); }
      };
      for (const [choice, label, cls] of [
        ["remember_auto", "Remember & answer automatically", "btn btn-primary btn-xs"],
        ["ask_every_time", "Ask me every time", "btn btn-ghost btn-xs"],
        ["once", "Use for this application only", "btn btn-ghost btn-xs"],
        ["skip", "Skip this application", "btn btn-danger-ghost btn-xs"],
      ]) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = cls;
        btn.textContent = label;
        btn.onclick = () => sendChoice(choice);
        actions.append(btn);
      }
      card.append(input, actions);
      return card;
    });
    itemsEl.replaceChildren(...cards);
  }

  async function loadEngineSummary() {
    try {
      const mode = await get("/api/v1/applications/mode");
      const snap = mode?.reviewed_apply ? await get("/api/v1/applications/reviewed") : null;
      const progress = snap?.progress || {};
      const limits = snap?.limits || {};
      const brk = snap?.report?.breakdown || {};
      const confirmed = progress.verified ?? 0;
      const goal = limits.goal ?? progress.goal ?? mode?.goal ?? 150;
      const modeName = (mode?.application_mode || "manual") === "automatic" ? "Automatic" : "Manual review";
      const paused = Boolean(mode?.paused);
      if ($("#eng-confirmed")) $("#eng-confirmed").textContent = confirmed + " / " + goal;
      if ($("#eng-in-progress")) $("#eng-in-progress").textContent = String(progress.pending ?? 0);
      if ($("#eng-needs-answers")) $("#eng-needs-answers").textContent = String((snap?.attention_items || []).length || progress.review || 0);
      const blockedSkipped = (brk.employer_blocked ?? 0) + (brk.unsupported_form ?? 0) + (brk.verification_required ?? 0) + (snap?.report?.closed ?? 0) + (snap?.report?.duplicate_holds ?? 0);
      if ($("#eng-blocked-skipped")) $("#eng-blocked-skipped").textContent = String(blockedSkipped);
      if ($("#eng-remaining-eligible")) $("#eng-remaining-eligible").textContent = snap?.report?.plan?.remaining != null ? String(snap.report.plan.remaining) : "—";
      if ($("#eng-daily-limit") && document.activeElement !== $("#eng-daily-limit")) {
        $("#eng-daily-limit").value = String(mode?.cap ?? limits?.cap ?? 150);
      }
      if ($("#brk-confirmed")) $("#brk-confirmed").textContent = String(brk.confirmed ?? confirmed);
      if ($("#brk-auto")) $("#brk-auto").textContent = String(brk.automatically_submitted ?? 0);
      if ($("#brk-assisted")) $("#brk-assisted").textContent = String(brk.assisted_submitted ?? 0);
      if ($("#brk-verify")) $("#brk-verify").textContent = String(brk.verification_required ?? 0);
      if ($("#brk-missing")) $("#brk-missing").textContent = String(brk.missing_candidate_info ?? 0);
      if ($("#brk-blocked")) $("#brk-blocked").textContent = String(brk.employer_blocked ?? 0);
      if ($("#brk-unsupported")) $("#brk-unsupported").textContent = String(brk.unsupported_form ?? 0);
      if ($("#brk-uncertain")) $("#brk-uncertain").textContent = String(brk.uncertain ?? progress.uncertain ?? 0);
      if ($("#engine-mode-summary")) {
        const disconnected = mode?.execution_backend_connected === false;
        $("#engine-mode-summary").textContent = disconnected
          ? "Execution backend disconnected · Manual review only"
          : modeName + " · " + (paused ? "Paused" : "Active") +
            (mode?.authorized_at ? " · Scope authorized" : " · Authorization required for automatic send");
        if ($("#btn-engine-mode-toggle")) $("#btn-engine-mode-toggle").disabled = disconnected;
      }
      if ($("#btn-engine-mode-toggle")) {
        $("#btn-engine-mode-toggle").textContent = modeName === "Automatic" ? "Switch to Manual" : "Switch to Automatic";
        $("#btn-engine-mode-toggle").dataset.nextMode = modeName === "Automatic" ? "manual" : "automatic";
      }
      if ($("#btn-engine-pause-toggle")) {
        $("#btn-engine-pause-toggle").textContent = paused ? "Resume" : "Pause";
        $("#btn-engine-pause-toggle").dataset.paused = paused ? "1" : "0";
      }
      get("/api/candidate/preferences").then((pref) => {
        const fitPct = Math.round(Number(pref?.min_fit_threshold ?? 60));
        if ($("#eng-threshold-input") && document.activeElement !== $("#eng-threshold-input")) {
          $("#eng-threshold-input").value = String(fitPct);
        }
        $$("#eng-threshold-presets .chip").forEach(c => c.classList.toggle("is-active", Number(c.dataset.val) === fitPct));
      }).catch(() => {});
    } catch {}
  }

  async function loadOnboarding() {
    try {
      const ob = await get("/api/v1/profile/onboarding");
      const panel = $("#onboarding-panel");
      if (!panel) return;
      panel.hidden = Boolean(ob.completed && ob.has_resume);
      if ($("#ob-resume-status")) {
        $("#ob-resume-status").textContent = ob.has_resume ? "Active resume: " + ob.active_resume : "Upload a PDF or DOCX resume to extract verified facts.";
      }
      const p = ob.profile || {};
      if ($("#ob-full-name")) $("#ob-full-name").value = p.full_name || "";
      if ($("#ob-email")) $("#ob-email").value = p.email || "";
      if ($("#ob-phone")) $("#ob-phone").value = p.phone || "";
      if ($("#ob-location")) $("#ob-location").value = p.location || "";
      const pref = ob.preferences || {};
      const ans = pref.screening_answers || {};
      if ($("#ob-roles")) $("#ob-roles").value = (pref.target_roles || []).join(", ");
      if ($("#ob-arrangement")) $("#ob-arrangement").value = pref.work_arrangement || "any";
      if ($("#ob-salary")) $("#ob-salary").value = ans.expected_salary || "";
      if ($("#ob-notice")) $("#ob-notice").value = ans.notice_period || "";
      if ($("#ob-auth")) $("#ob-auth").value = ans.india_authorized || "";
      if ($("#ob-sponsor")) $("#ob-sponsor").value = ans.india_sponsorship || "";
      if ($("#ob-mode")) $("#ob-mode").value = ob.policy?.application_mode || "manual";
      if ($("#ob-daily-limit")) $("#ob-daily-limit").value = ob.policy?.cap ?? 150;
      if ($("#ob-authorize")) $("#ob-authorize").checked = Boolean(ob.policy?.authorized_at);
    } catch {}
  }

  async function loadProfileFacts() {
    const list = $("#profile-facts-list");
    if (!list) return;
    try {
      const res = await get("/api/v1/profile/facts");
      const facts = res?.facts || [];
      if (!facts.length) {
        list.innerHTML = '<div class="empty-state empty-state-sm">Upload a resume to inspect extracted facts.</div>';
        return;
      }
      const rows = facts.slice(0, 40).map(f => {
        const row = document.createElement("div");
        row.className = "saved-answer-row";
        const valStr = typeof f.value === "string" ? f.value : JSON.stringify(f.value);
        row.innerHTML = '<div><strong>' + escapeHtml(f.fact_key) + '</strong> <span class="tag">' + escapeHtml(f.verification_status) + '</span></div>' +
          '<div class="field-hint">Source: ' + escapeHtml(f.source) + (f.resume_version ? ' · v' + escapeHtml(String(f.resume_version)) : '') + '</div>';
        const controls = document.createElement("div");
        controls.className = "saved-answer-controls";
        const inp = document.createElement("input");
        inp.className = "input input-sm";
        inp.value = valStr;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-ghost btn-xs";
        btn.textContent = "Update fact";
        btn.onclick = async () => {
          try {
            await put("/api/v1/profile/facts/" + encodeURIComponent(f.fact_key), {value: inp.value});
            toast("Fact updated and confirmed.");
            loadProfileFacts();
          } catch (err) { toast(friendlyError(err), "error"); }
        };
        controls.append(inp, btn);
        row.append(controls);
        return row;
      });
      list.replaceChildren(...rows);
    } catch {}
  }

  async function loadModeSettings() {
    try {
      const mode = await get("/api/v1/applications/mode");
      const panel = $("#mode-settings-panel");
      if (!panel?.dataset.edited) {
        if ($("#set-app-mode")) $("#set-app-mode").value = mode.application_mode || "manual";
        if ($("#set-daily-limit")) $("#set-daily-limit").value = mode.cap ?? 150;
        if ($("#set-authorize-auto")) $("#set-authorize-auto").checked = Boolean(mode.authorized_at);
      }
      if ($("#mode-settings-status")) {
        $("#mode-settings-status").textContent = "Current mode: " + (mode.application_mode || "manual") +
          " · Daily limit: " + (mode.cap ?? 0) +
          (mode.authorized_at ? " · Automatic scope authorized" : " · Not authorized for unattended send");
      }
    } catch {}
  }

  async function loadSavedAnswers() {
    const list = $("#saved-answers-list");
    if (!list) return;
    try {
      const res = await get("/api/v1/applications/saved-answers");
      const items = res?.saved_answers || [];
      if (!items.length) {
        list.innerHTML = '<div class="empty-state empty-state-sm">No saved screening answers yet.</div>';
        return;
      }
      const rows = items.map(item => {
        const row = document.createElement("div");
        row.className = "saved-answer-row";
        const lbl = document.createElement("strong");
        lbl.textContent = item.label || item.intent || "Saved answer";
        const controls = document.createElement("div");
        controls.className = "saved-answer-controls";
        const valInput = document.createElement(item.options?.length ? "select" : "input");
        valInput.className = item.options?.length ? "select select-sm" : "input input-sm";
        if (item.options?.length) {
          valInput.add(new Option("Choose", ""));
          for (const opt of item.options) valInput.add(new Option(opt, opt));
        }
        valInput.value = item.answer || "";
        const modeSel = document.createElement("select");
        modeSel.className = "select select-sm";
        modeSel.add(new Option("Remember automatically", "remember_auto"));
        modeSel.add(new Option("Ask me every time", "ask_every_time"));
        modeSel.value = item.reuse_mode || "remember_auto";
        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "btn btn-primary btn-xs";
        saveBtn.textContent = "Save";
        saveBtn.onclick = async () => {
          try {
            await put("/api/v1/applications/saved-answers/" + encodeURIComponent(item.scope), {value: valInput.value, reuse_mode: modeSel.value});
            toast("Saved answer updated.");
            loadSavedAnswers();
          } catch (err) { toast(friendlyError(err), "error"); }
        };
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger-ghost btn-xs";
        delBtn.textContent = "Delete";
        delBtn.onclick = async () => {
          try {
            await del("/api/v1/applications/saved-answers/" + encodeURIComponent(item.scope));
            toast("Saved answer deleted.");
            loadSavedAnswers();
          } catch (err) { toast(friendlyError(err), "error"); }
        };
        controls.append(valInput, modeSel, saveBtn, delBtn);
        row.append(lbl, controls);
        return row;
      });
      list.replaceChildren(...rows);
    } catch {}
  }

  function renderQueue({tasks, progress, groups, report, limits, cursor}, opts = {}) {
    if (report) renderDiagnostics(report, limits, groups, cursor, Boolean(opts.forceAttention));
    clearTimeout(reviewTimer);
    const area = $("#review-queue");
    area.hidden = !progress && !tasks.length;
    if (progress) {
      const {verified, goal, pending, review, uncertain} = progress;
      $("#daily-meter").max = goal;
      $("#daily-meter").value = verified;
      $("#daily-summary").textContent = verified + " of " + goal + " verified today · " +
        (verified >= goal ? "Goal reached" : (goal - verified) + " remaining");
      $("#daily-detail").textContent = Object.values(report?.states || {}).reduce((n, v) => n + v, 0) + " total · " + pending + " processing or queued · " + review + " need review · " +
        uncertain + " unverified";
    }
    const list = $("#review-rows");
    const saved = new Map($$("details[data-review]", list).map(row => [row.dataset.review, row]));
    const rows = tasks.map((task) => {
      const token = task.form?.review || task.challenge;
      const existing = token && saved.get(token);
      const suggestions = task.form && JSON.stringify(task.form.fields.map(f => f.value));
      if (existing && (!task.form || existing.dataset.edited || existing.suggestions === suggestions)) return existing;
      const row = document.createElement("details");
      if (task.form) {
        row.suggestions = suggestions;
        row.open = Boolean(existing?.open);
        row.addEventListener("input", () => { row.dataset.edited = "1"; });
      }
      row.dataset.key = task.key;
      if (token) row.dataset.review = token;
      const title = (task.title || "Application") + " · " + (task.company || "");
      const summary = document.createElement("summary");
      const manualTag = {
        captcha: "Verification required",
        email_verification: "Verification required",
        login: "Verification required",
        login_or_challenge: "Verification required",
        employer_blocked: "Employer blocked",
        rate_limited: "Employer blocked (rate limited)",
        unsupported_form: "Unsupported form",
        unsupported_widget: "Unsupported form",
        policy_restriction: "Unsupported form",
        validation_error: "Validation error",
        closed: "Vacancy closed",
      }[task.reason || ""] || "Manual intervention";
      summary.textContent = title + " — " + (task.state === "review" ? "Missing candidate information / Review" :
        task.state === "waiting_email_code" ? "Verification required (8-char code)" :
        task.state === "waiting_email" ? "Verification required (email)" :
        task.state === "submitted" ? "Confirmed" :
        task.state === "uncertain" ? "Uncertain (locked)" :
        task.state === "manual" ? manualTag : task.state);
      if (["waiting_email", "waiting_email_code"].includes(task.state)) row.open = true;
      summary.addEventListener("keydown", event => {
        if (!["ArrowDown","ArrowUp"].includes(event.key)) return;
        event.preventDefault();
        const neighbor = event.key === "ArrowDown" ? row.nextElementSibling : row.previousElementSibling;
        neighbor?.querySelector("summary")?.focus();
      });
      row.append(summary);
      const info = document.createElement("p");
      info.textContent = [task.receipt, task.detail].filter(Boolean).join(" · ") || (token ? "Check each answer and the attached resume. Required fields are marked with *." : "Waiting for the application worker.");
      row.append(info);
      const durations = [];
      if (task.inspection_ms != null) durations.push("Form inspection " + (task.inspection_ms / 1000).toFixed(1) + " s");
      if (task.attempt_ms != null) durations.push("Application attempt " + (task.attempt_ms / 1000).toFixed(1) + " s");
      if (durations.length) {
        const timing = document.createElement("p");
        timing.className = "field-hint";
        timing.textContent = durations.join(" · ");
        row.append(timing);
      }
      const link = document.createElement("a");
      link.href = safeUrl(task.target);
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "Open employer form";
      row.append(link);
      for (const [file, caption] of [[task.before_png, "Before submission"], [task.after_png, "Result screenshot"]]) {
        if (!file) continue;
        const a = link.cloneNode(false);
        a.href = "/api/proofs/" + encodeURIComponent(file);
        a.textContent = caption;
        row.append(a);
      }
      if (task.state === "uncertain") {
        const hold = document.createElement("p");
        hold.textContent = "Submission locked. Compare the employer portal and your inbox with this record. An email code alone is not a receipt.";
        row.append(hold);
      }
      if (task.confirmed_at) {
        const timestamp = document.createElement("p");
        timestamp.textContent = "Sent " + new Date(task.sent_at*1000).toISOString() + " · Confirmed " + new Date(task.confirmed_at*1000).toISOString();
        row.append(timestamp);
      }
      if (["approved","filling","sending","inspecting"].includes(task.state) && !task.sent_at) {
        row.append(reviewButton("Revoke approval", () => reviewControl({action:"revoke",items:[{key:task.key}]})));
      }
      if (["submitted","manual","rejected","uncertain"].includes(task.state) && (task.before_png || task.after_png)) {
        row.append(reviewButton("Delete screenshots", () => {
          if (confirm("Permanently delete your screenshots for this application? The status and receipt will be kept.")) reviewControl({action:"delete_proof",key:task.key});
        }));
      }
      if (task.challenge) {
        const form = document.createElement("form");
        form.className = "review-fields";
        const label = document.createElement("label");
        label.textContent = "Eight-character Greenhouse application code. Never enter a sign-in code.";
        const code = document.createElement("input");
        code.className = "input";
        code.autocomplete = "off";
        code.spellcheck = false;
        code.autocapitalize = "none";
        code.pattern = "[A-Za-z0-9]{8}";
        code.required = true;
        label.append(code);
        const send = document.createElement("button");
        send.className = "btn btn-primary";
        send.textContent = "Verify application";
        form.append(label, send);
        form.onsubmit = async event => {
          event.preventDefault();
          send.disabled = true;
          const value = code.value;
          code.value = "";
          try {
            await post("/api/v1/applications/email-code", {key:task.key,challenge:task.challenge,code:value});
            form.remove();
            info.textContent = "Code received. Waiting for an employer receipt.";
          } catch (err) {
            toast(friendlyError(err), "error");
            send.disabled = false;
          }
        };
        row.append(form);
      }
      if (task.form?.review) {
        const form = document.createElement("form");
        form.className = "review-fields";
        if (task.form.fields[0]?.notice) {
          const notice = document.createElement("p");
          notice.textContent = "Employer disclosure · " + task.form.fields[0].notice;
          form.append(notice);
          if (task.form.fields[0].extended_notice) {
            const check = document.createElement("input");
            check.type = "checkbox";
            check.required = true;
            check.dataset.readNotice = "1";
            const acknowledgement = document.createElement("label");
            acknowledgement.append(check, " I have read the full disclosure and reviewed the linked terms on the employer form.");
            form.append(acknowledgement);
          }
        }
        task.form.fields.forEach((f, index) => {
          const label = document.createElement("label");
          label.textContent = f.label + (f.required ? " *" : "");
          const field = document.createElement(f.options.length ? "select" : f.type === "textarea" ? "textarea" : "input");
          if (f.options.length) {
            field.add(new Option("Choose an answer", ""));
            f.options.forEach(value => field.add(new Option(value, value)));
          } else if (field.tagName === "INPUT") {
            field.type = ["file","omit-file","city","search_single"].includes(f.type) ? "text" : f.type;
            if (f.type === "search_single") field.placeholder = "Exact option text, subject to verification";
            if (f.type === "city") field.placeholder = "City, State, Country";
          }
          field.className = f.options.length ? "select" : "input";
          field.required = f.required;
          field.readOnly = ["file","omit-file"].includes(f.type);
          if (f.type === "omit-file") field.placeholder = "Optional attachment omitted";
          if (f.translation) label.append(" · " + f.translation + " (review wording)");
          if (f.attestation) label.prepend("Personal acknowledgement · ");
          if (f.source) label.append(" · " + f.source);
          if (f.suggestion) label.append(" · Private suggestion for review: " + f.suggestion);
          field.value = f.value;
          const difference = document.createElement("small");
          difference.setAttribute("aria-live", "polite");
          field.addEventListener("input", () => {
            difference.textContent = field.value === (f.value || "") ? "" : f.value ? "Changed from the reviewed draft" : "Added to the draft";
            const confirm = form.querySelector(".review-confirm input");
            if (confirm) confirm.checked = false;
          });
          field.dataset.answer = "1";
          label.append(field, difference);
          if (f.screening_prompt) {
            const hint = document.createElement("small");
            hint.className = "field-hint";
            hint.textContent = (f.value ? "Suggested from Settings · " : "Available in Settings · ") + f.screening_prompt;
            label.append(hint);
          }
          if (task.form.can_remember && f.screening_prompt &&
              ["radio", "select-one", "combobox"].includes(f.type) &&
              f.options.some(v => /^(yes|no)$/i.test(v))) {
            const group = document.createElement("div");
            group.className = "field";
            const save = document.createElement("label");
            save.className = "remember-choice";
            const checkbox = document.createElement("input");
            checkbox.type = "checkbox";
            checkbox.dataset.remember = index;
            const updateChoice = () => {
              checkbox.disabled = !/^(yes|no)$/i.test(field.value);
              checkbox.checked = false;
            };
            field.addEventListener("change", updateChoice);
            updateChoice();
            save.append(checkbox, "Remember for matching questions");
            group.append(label, save);
            form.append(group);
          } else if (f.scope && !f.attestation) {
            const save = document.createElement("label");
            save.className = "remember-choice";
            const checkbox = document.createElement("input");
            checkbox.type = "checkbox";
            checkbox.dataset.privateAnswer = index;
            const update = () => {
              checkbox.checked = false;
              checkbox.disabled = !field.value.trim() || field.value.length > 500;
            };
            update();
            field.addEventListener("input", update);
            save.append(checkbox, "Save this answer to my account when I approve");
            form.append(label, save);
          } else {
            form.append(label);
          }
        });
        if (task.eligibility && task.eligibility !== "eligible") {
          const eligibility = document.createElement("label"), verified = document.createElement("input");
          verified.type = "checkbox";
          verified.required = true;
          verified.dataset.eligibility = "1";
          eligibility.append(verified, " I checked the requirements and am eligible for this specific role.");
          form.append(eligibility);
        }
        const check = document.createElement("label");
        check.className = "review-confirm";
        const consent = document.createElement("input");
        consent.type = "checkbox";
        consent.required = true;
        check.append(consent);
        check.append("I confirm these answers and authorize sending this resume and application to " + task.company + ".");
        form.append(check);
        row.append(form);
      }
      if (["queued", "manual", "review", "approved"].includes(task.state)) {
        const cancel = document.createElement("button");
        cancel.className = "btn btn-ghost btn-xs";
        cancel.textContent = "Remove from queue";
        cancel.onclick = () => queueRequest("cancel", [{key:task.key}], cancel);
        row.append(cancel);
      }
      return row;
    });
    const focused = document.activeElement;
    if (!list.contains(focused) || !rows.some(row => row.contains(focused))) {
      list.replaceChildren(...rows);
    } else {
      for (const row of rows) if (!list.contains(row)) list.append(row);
      for (const row of Array.from(list.children)) if (!rows.includes(row)) row.remove();
    }
    $("#send-reviewed").hidden = !tasks.some(t => t.state === "review");
    if (location.hash === "#review-queue" && !area.hidden) {
      history.replaceState(null, "", location.pathname);
      area.scrollIntoView({block:"start"});
    }
    if (progress?.pending || tasks.some(t => ["queued", "inspecting", "approved", "filling", "sending", "waiting_email", "waiting_email_code"].includes(t.state))) {
      reviewTimer = setTimeout(refreshQueue, 4000);
    }
  }

  async function refreshQueue() {
    if (state.activeView !== "apply-portals" || !state.portals.enabled) return;
    try {
      const result = await get(queueUrl());
      renderQueue(result);
    } catch (err) { toast(friendlyError(err), "error"); }
  }

  async function queueRequest(action, items, button) {
    if (!items.length || items.length > state.portals.batchSize) return toast("Choose 1–" + state.portals.batchSize + " roles.", "warning");
    setBtnLoading(button, true, "Saving…");
    try {
      const result = await post(queueUrl(), {action, items});
      renderQueue(result);
      state.portals.selected.clear();
      const affected = new Set(items.map(item => item.key));
      for (const job of state.portals.jobs) {
        if (affected.has(job.id)) job.can_queue = false;
      }
      if (action === "cancel") loadPortals(state.portals.offset);
      renderPortals();
      updateBatchBar();
      if (action === "inspect") {
        toast("Forms queued for review. Nothing has been sent.");
        $("#review-queue").scrollIntoView({block:"start"});
      }
      if (action === "approve" || action === "automatic") {
        toast("Authorized applications queued. Check progress and receipts here.");
        $("#review-queue").scrollIntoView({block:"start"});
      }
      return true;
    } catch (err) { toast(friendlyError(err), "error"); }
    finally { setBtnLoading(button, false); }
  }

  function approveReviewed() {
    const items = [];
    for (const row of $$("#review-rows details[data-review]")) {
      const form = $("form", row);
      if (!form || !$(".review-confirm input", form)?.checked) continue;
      row.open = true;
      if (!form.reportValidity()) return;
      items.push({key:row.dataset.key, review:row.dataset.review, confirmed:true,
        eligibility:Boolean($("[data-eligibility]", form)?.checked),
        read_notice:Boolean($("[data-read-notice]", form)?.checked),
        save_answers:$$("[data-private-answer]:checked", form).map(input => Number(input.dataset.privateAnswer)),
        remember:$$("[data-remember]:checked", form).map(input => Number(input.dataset.remember)),
        answers:$$("[data-answer]", form).map(input => input.value)});
    }
    if (!items.length) return toast("Open a role and confirm its answers first.", "warning");
    queueRequest("approve", items, $("#send-reviewed"));
  }

  function showAuth() {
    const modal = $("#account-dialog");
    if (!modal || modal.open) return;
    modal.showModal();
    modal.oncancel = e => e.preventDefault();
    $("#account-form").onsubmit = async e => {
      e.preventDefault();
      const button = e.submitter;
      button.disabled = true;
      try {
        await post("/api/auth/" + button.value, {browser:true, email:$("#account-email").value, password:$("#account-password").value});
        location.reload();
      } catch (err) { $("#account-error").textContent = err.message; }
      finally { button.disabled = false; }
    };
  }

  async function loadPortals(pageOffset = 0) {
    const grid = $("#portals-cards-grid");
    if (!grid) return;
    const seq = ++state.reqSeq.portals;
    state.portals.loading = true;
    grid.setAttribute("aria-busy", "true");
    grid.innerHTML = '<div class="empty-state empty-state-wide" role="status"><span class="spinner" aria-hidden="true"></span>Loading portals…</div>';

    try {
      const p = state.portals;
      p.offset = typeof pageOffset === "number" ? pageOffset : 0;
      let url = "/api/apply-portals?limit=0&offset=" + p.offset;
      if (p.category && p.category !== "all") url += "&category=" + encodeURIComponent(p.category);
      if (p.platform && p.platform !== "all") url += "&platform=" + encodeURIComponent(p.platform);
      if (p.search) url += "&q=" + encodeURIComponent(p.search);

      const data = await get(url);
      if (seq !== state.reqSeq.portals) return;
      p.jobs = data.jobs || [];
      p.enabled = Boolean(data.reviewed_apply);
      p.batchSize = data.batch_size || 25;
      p.ranked = Boolean(data.pipeline);
      p.size = data.limit || 50;
      if (data.configured_threshold != null) setCutoff(data.configured_threshold);
      $("#btn-delete-all-portals").hidden = p.ranked || p.enabled || !$("#account-logout").hidden;
      $("#modal-delete-btn").hidden = $("#btn-delete-all-portals").hidden;
      $("#portal-pages").hidden = !data.has_more && !p.offset;
      $("#portal-prev").disabled = p.offset === 0;
      $("#portal-next").disabled = !data.has_more;
      $("#portal-page").textContent = "Page " + (1 + Math.floor(p.offset / p.size));
      const run = data.pipeline;
      $("#pipeline-note").textContent = run ? (run.version ? "Resume " + run.version : "Profile") + " · " + run.state + " · " +
        run.scored.toLocaleString() + " jobs scored. " + run.warning : "";
      clearTimeout(searchTimer);
      if (run && ["queued", "scoring", "failed"].includes(run.state)) {
        searchTimer = setTimeout(() => {
          if (state.activeView === "apply-portals" && !p.selected.size) loadPortals(p.offset);
        }, 8000);
      }
      if (p.enabled) refreshQueue();
      p.platforms = data.platforms || {};
      p.grandTotal = data.grand_total != null ? data.grand_total : p.jobs.length;

      // Prune selections no longer present in the filtered dataset
      const visibleIds = new Set(p.jobs.map((j, idx) => String(j.id != null ? j.id : j.job_id || idx)));
      for (const sid of Array.from(p.selected)) {
        if (!visibleIds.has(sid)) p.selected.delete(sid);
      }

      const total = p.grandTotal;
      $("#stat-apply-total").textContent = total;
      $("#stat-apply-external").textContent = data.direct_ats_count != null ? data.direct_ats_count : (data.external_count || 0);
      $("#stat-apply-linkedin-easy").textContent = data.linkedin_easy_count || 0;
      $("#stat-apply-linkedin-ext").textContent = data.linkedin_external_count || 0;

      $("#cnt-tab-all").textContent = total;
      $("#cnt-tab-external").textContent = data.direct_ats_count != null ? data.direct_ats_count : (data.external_count || 0);
      $("#cnt-tab-linkedin-easy").textContent = data.linkedin_easy_count || 0;
      $("#cnt-tab-linkedin-ext").textContent = data.linkedin_external_count || 0;

      renderPlatformPills();
      renderPlatformSelect();
      renderPortals();
      updateBatchBar();
    } catch (err) {
      if (seq !== state.reqSeq.portals) return;
      grid.innerHTML =
        '<div class="empty-state empty-state-wide" role="alert"><strong>Could not load portals</strong>' +
        "<span>" + escapeHtml(friendlyError(err)) + "</span>" +
        '<button class="btn btn-ghost btn-xs" type="button" id="btn-retry-portals">Retry</button></div>';
    } finally {
      if (seq === state.reqSeq.portals) {
        state.portals.loading = false;
        grid.removeAttribute("aria-busy");
      }
    }
  }

  function renderPlatformPills() {
    const slot = $("#portal-dynamic-platform-pills");
    const entries = Object.entries(state.portals.platforms || {}).filter(([, n]) => n > 0);
    if (!entries.length) { slot.innerHTML = ""; return; }
    slot.innerHTML = entries
      .map(([name, count]) => {
        if (/easy apply|external form|linkedin external/i.test(name)) return "";
        const active = state.portals.platform.toLowerCase() === name.toLowerCase();
        return (
          '<button class="platform-pill' + (active ? " active" : "") + '" data-platform="' + escapeHtml(name) + '">' +
            "<span>" + escapeHtml(name) + "</span>" +
            '<span class="pill-count">' + count + "</span>" +
          "</button>"
        );
      })
      .join("");
  }

  function renderPlatformSelect() {
    const select = $("#portal-platform-select");
    const current = state.portals.platform || "all";
    let html = '<option value="all">All platforms</option>';
    Object.entries(state.portals.platforms || {}).forEach(([name, count]) => {
      if (count > 0) html += '<option value="' + escapeHtml(name) + '">' + escapeHtml(name) + " (" + count + ")</option>";
    });
    select.innerHTML = html;
    select.value = Array.from(select.options).some((o) => o.value === current) ? current : "all";
    state.portals.platform = select.value;
  }

  function renderPortals() {
    const grid = $("#portals-cards-grid");
    const jobs = state.portals.jobs;
    if (!jobs.length) {
      const p = state.portals;
      const hasFilters = p.category !== "all" || p.platform !== "all" || Boolean(p.search) || p.minScore > 0.60;
      grid.innerHTML =
        '<div class="empty-state empty-state-wide"><strong>No portals match these filters</strong>' +
        "<span>" + (hasFilters
          ? "Adjust your platform, search query, or minimum fit threshold."
          : "Run a discovery or live search to collect opportunities.") + "</span>" +
        (hasFilters
          ? '<button class="btn btn-ghost btn-xs" type="button" id="btn-reset-portal-filters">Reset filters</button>'
          : '<button class="btn btn-primary btn-xs" type="button" id="btn-portals-goto-discovery">Go to Discover</button>') +
        "</div>";
      return;
    }

    if (state.portals.viewMode === "grouped") {
      const groups = {};
      jobs.forEach((job, idx) => {
        const name = platformName(job);
        (groups[name] = groups[name] || []).push({ job, idx });
      });
      let html = "";
      Object.entries(groups).forEach(([name, items]) => {
        const filterPlatform = items[0].job.platform || name;
        html +=
          '<div class="group-head">' +
            '<div class="group-head-info">' +
              '<span class="group-head-name">' + escapeHtml(name) + "</span>" +
              '<span class="count-pill">' + items.length + " roles</span>" +
            "</div>" +
            '<div class="head-actions">' +
              '<button class="btn btn-ghost btn-xs btn-group-select" data-platform="' + escapeHtml(name) + '">Select all</button>' +
              '<button class="btn btn-ghost btn-xs btn-filter-only" data-platform="' + escapeHtml(filterPlatform) + '">Filter only</button>' +
            "</div>" +
          "</div>";
        html += items.map((it) => portalCard(it.job, it.idx)).join("");
      });
      grid.innerHTML = html;
    } else {
      grid.innerHTML = jobs.map((job, idx) => portalCard(job, idx)).join("");
    }
  }

  function portalCard(job, idx) {
    const jobId = String(job.id != null ? job.id : job.job_id || idx);
    const stableId = String(job.stable_id || jobId);
    const selected = state.portals.selected.has(jobId);
    const pct = Math.round((job.match_score || 0) * 100);
    const tier = pct >= 80 ? "badge-emerald" : pct >= 60 ? "badge-cyan" : "badge-dim";
    const status = job.status || "discovered";
    const statusBadge = statusBadgeFor(status);
    const desc = String(job.description || "").replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim();
    const snippet = desc.length > 180 ? desc.slice(0, 180) + "…" : desc || "No description captured.";
    const liUrl = linkedinUrlFor(job);
    const formHtml = resolveLinkHtml(stableId, job.public_form_url, "btn btn-ghost btn-xs", job.public_form_url ? "Apply form" : "Find form");
    const dimmed = status === "skipped_low_fit" || pct < 50;

    let notices = "";
    if (job.eligibility === "uncertain") {
      notices += '<div class="portal-notice notice-warn">Check location eligibility with the employer.</div>';
    }
    if (job.failure_reason && status !== "applied" && status !== "dry_run") {
      notices +=
        '<div class="portal-notice notice-danger">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 9v4"/><path d="M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/></svg>' +
          "<span>" + escapeHtml(job.failure_reason) + "</span>" +
        "</div>";
    }
    if (job.pending_questions_count > 0) {
      notices +=
        '<div class="portal-notice notice-warn">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>' +
          "<span>Paused on " + job.pending_questions_count + " question(s). Open the proof to teach an answer.</span>" +
        "</div>";
    }

    return (
      '<div class="portal-card' + (selected ? " is-selected" : "") + (dimmed ? " is-dimmed" : "") + '" data-id="' + escapeHtml(jobId) + '" data-stable-id="' + escapeHtml(stableId) + '" data-idx="' + idx + '">' +
        '<div class="portal-card-top">' +
          '<label class="check"><input type="checkbox" class="portal-check" data-id="' + escapeHtml(jobId) + '"' + (selected ? " checked" : "") + ' aria-label="Select"></label>' +
          '<div class="portal-badges">' + platformBadge(job) + "</div>" +
        "</div>" +
        '<div class="portal-badges">' +
          '<span class="badge ' + tier + '">' + pct + "% fit</span>" +
          (job.freshness ? '<span class="badge">' + escapeHtml(({last_hour:"Last hour",day:"Past day",older:"Older",unknown:"Publication unknown",date_only:"Date only"})[job.freshness] || "Check publication") + "</span>" : "") +
          statusBadge +
        "</div>" +
        '<div class="portal-title">' + escapeHtml(job.title) + "</div>" +
        '<div class="portal-company"><strong>' + escapeHtml(job.company) + "</strong> · " + escapeHtml(job.location || "Location not specified") + "</div>" +
        '<div class="portal-snippet">' + escapeHtml(snippet) + "</div>" +
        notices +
        '<div class="portal-card-foot">' +
          '<button class="btn btn-ghost btn-xs btn-view-desc" data-idx="' + idx + '">Details</button>' +
          (job.proof_screenshot
            ? '<button class="btn btn-ghost btn-xs btn-view-proof" data-shot="' + escapeHtml(job.proof_screenshot) + '" data-id="' + escapeHtml(jobId) + '" data-stable-id="' + escapeHtml(stableId) + '" data-title="' + escapeHtml(job.title) + '" data-company="' + escapeHtml(job.company) + '" data-reason="' + escapeHtml(job.failure_reason || "") + '">Proof</button>'
            : "") +
          (state.portals.enabled && job.can_queue && status !== "submitted"
            ? '<button class="btn btn-primary btn-xs inspect-one" data-idx="' + idx + '">Review form</button>' : "") +
          formHtml +
          (liUrl ? '<a class="btn btn-ghost btn-xs" href="' + escapeHtml(safeUrl(liUrl)) + '" target="_blank" rel="noopener noreferrer">LinkedIn</a>' : "") +
          ($("#btn-delete-all-portals").hidden ? "" : '<button class="btn btn-danger-ghost btn-xs btn-delete-one" data-id="' + escapeHtml(jobId) + '" data-title="' + escapeHtml(job.title) + '" data-company="' + escapeHtml(job.company) + '" aria-label="Delete">' +
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>' +
          "</button>") +
        "</div>" +
      "</div>"
    );
  }

  function statusBadgeFor(status) {
    const map = {
      applied: "badge-emerald", submitted: "badge-emerald", interview: "badge-emerald", offer: "badge-emerald",
      dry_run: "badge-violet", prepared: "badge-violet", evaluated: "badge-violet",
      failed: "badge-rose", rejected: "badge-rose",
      skipped: "badge-dim", skipped_low_fit: "badge-dim",
      requires_manual: "badge-amber", challenge_detected: "badge-amber",
    };
    const cls = map[status] || "badge-dim";
    return '<span class="badge ' + cls + '">' + escapeHtml(String(status).replace(/_/g, " ")) + "</span>";
  }

  function updateBatchBar() {
    const count = state.portals.selected.size;
    const choose = $("#select-eligible");
    const available = Math.min(state.portals.batchSize, state.portals.jobs.filter(j => j.can_queue).length);
    choose.hidden = !state.portals.enabled || !available;
    choose.textContent = "Select top " + available + " on this page";
    $("#portals-selected-counter").textContent = count + " selected";
    $("#btn-clear-selection").hidden = count === 0;
    $("#btn-delete-selected").hidden = count === 0 || $("#btn-delete-all-portals").hidden;
    $("#auto-selected").hidden = $("#inspect-selected").hidden = !state.portals.enabled || !count;
    $("#btn-delete-selected-count").textContent = count;
    const jobs = state.portals.jobs;
    const allChecked = jobs.length > 0 && jobs.every((j) => state.portals.selected.has(String(j.id != null ? j.id : j.job_id)));
    $("#portals-select-all-checkbox").checked = allChecked;
  }

  async function deletePortals(body, confirmText) {
    if (!window.confirm(confirmText)) return;
    try {
      const data = await post("/api/apply-portals/delete", body);
      toast("Deleted " + (data.deleted_count || 0) + " opportunit" + ((data.deleted_count || 0) === 1 ? "y" : "ies") + ".");
      state.portals.selected.clear();
      loadPortals();
      loadMissionFeatured();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  // Keep background controls out of keyboard navigation while a dialog is open.
  const modalStack = [];

  function syncModalBackground() {
    const active = modalStack.at(-1);
    $(".app-shell").inert = Boolean(active);
    modalStack.forEach(({ overlay }) => { overlay.inert = overlay !== active.overlay; });
  }

  function showModal(selector, focusSelector) {
    const overlay = $(selector);
    if (modalStack.some((entry) => entry.overlay === overlay)) return;
    modalStack.push({ overlay, trigger: document.activeElement });
    overlay.hidden = false;
    syncModalBackground();
    $(focusSelector, overlay).focus();
  }

  function hideModal(selector) {
    const overlay = $(selector);
    const index = modalStack.findIndex((entry) => entry.overlay === overlay);
    overlay.hidden = true;
    overlay.inert = false;
    if (index < 0) return;
    const wasTop = index === modalStack.length - 1;
    const [{ trigger }] = modalStack.splice(index, 1);
    syncModalBackground();
    if (wasTop && trigger && trigger.isConnected) trigger.focus();
  }

  // ── Job details modal ──────────────────────────────────────────
  let modalJob = null;

  function openJobModal(job) {
    modalJob = job;
    const stableId = job.stable_id || job.id || job.job_id || "";
    const badgeSlot = $("#modal-platform-badge");
    badgeSlot.outerHTML = platformBadge(job, false).replace('class="platform-badge', 'id="modal-platform-badge" class="platform-badge');
    $("#modal-job-title").textContent = job.title || "Untitled";
    $("#modal-job-subtitle").textContent = (job.company || "") + " · " + (job.location || "Remote");
    const desc = String(job.description || "").replace(/<[^>]*>/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
    $("#modal-job-desc").textContent = desc || "No detailed job description captured.";

    const liUrl = linkedinUrlFor(job);
    const liLink = $("#modal-linkedin-link");
    if (liUrl && !isEasyApply(job)) {
      liLink.href = safeUrl(liUrl);
      liLink.hidden = false;
    } else {
      liLink.hidden = true;
    }

    const applyLink = $("#modal-apply-link");
    applyLink.classList.remove("btn-resolve-open-form");
    applyLink.removeAttribute("data-resolve-url");
    applyLink.removeAttribute("aria-busy");
    if (isEasyApply(job)) {
      applyLink.href = safeUrl(liUrl || job.apply_url || "https://www.linkedin.com/jobs/");
      $("#modal-apply-link-text").textContent = "Easy Apply on LinkedIn";
    } else if (job.public_form_url) {
      applyLink.href = safeUrl(job.public_form_url);
      $("#modal-apply-link-text").textContent = "Open apply form";
    } else {
      const enc = encodeURIComponent(stableId);
      applyLink.href = "/api/jobs/" + enc + "/open-form";
      applyLink.classList.add("btn-resolve-open-form");
      applyLink.dataset.resolveUrl = "/api/jobs/" + enc + "/resolve-apply-url";
      applyLink.dataset.readyLabel = "Open apply form";
      $("#modal-apply-link-text").textContent = "Find public form";
    }

    const proofBtn = $("#modal-proof-btn");
    if (job.proof_screenshot) {
      proofBtn.hidden = false;
      proofBtn.onclick = () => openProofModal(job.proof_screenshot, job.title, job.company, job.failure_reason, String(job.id || ""), String(stableId));
    } else {
      proofBtn.hidden = true;
      proofBtn.onclick = null;
    }

    showModal("#job-modal-overlay", "#modal-close-btn");
  }

  function closeJobModal() {
    hideModal("#job-modal-overlay");
    modalJob = null;
  }

  // ── Proof lightbox + teach ─────────────────────────────────────
  let proofContext = { jobId: "", stableId: "", title: "", company: "" };

  function openProofModal(screenshotPath, title, company, reason, jobId, stableId) {
    proofContext = {
      jobId: String(jobId || ""),
      stableId: String(stableId || jobId || ""),
      title: String(title || ""),
      company: String(company || ""),
    };
    const filename = String(screenshotPath || "").replace(/^.*[\\/]/, "");
    const img = $("#proof-modal-img");
    const statusBox = $("#proof-img-status");
    const blocked = filename.includes("blocked");
    $("#proof-modal-title").textContent = blocked ? "Application blocker" : "Application proof";
    $("#proof-modal-subtitle").textContent =
      (title || "Job application") + (company ? " · " + company : "") + (reason ? " · " + reason : "");

    if (!filename) {
      img.hidden = true;
      statusBox.hidden = false;
      statusBox.className = "proof-status is-error";
      statusBox.textContent = "No screenshot file is attached to this record.";
    } else {
      img.hidden = true;
      statusBox.hidden = false;
      statusBox.className = "proof-status";
      statusBox.innerHTML = '<span class="spinner" aria-hidden="true"></span><span>Loading proof screenshot…</span>';
      img.onload = () => {
        statusBox.hidden = true;
        img.hidden = false;
      };
      img.onerror = () => {
        img.hidden = true;
        statusBox.hidden = false;
        statusBox.className = "proof-status is-error";
        statusBox.textContent = 'Proof screenshot "' + filename + '" could not be loaded (file missing or removed).';
      };
      img.src = "/api/proofs/" + encodeURIComponent(filename) + "?t=" + Date.now();
    }

    showModal("#proof-modal-overlay", "#proof-modal-close-btn");
    loadPendingQuestions(proofContext.stableId || proofContext.jobId);
  }

  function closeProofModal() {
    hideModal("#proof-modal-overlay");
    proofContext = { jobId: "", stableId: "", title: "", company: "" };
  }

  async function loadPendingQuestions(jobKey) {
    const section = $("#proof-teach-section");
    const list = $("#proof-pending-questions-list");
    if (!jobKey) {
      section.hidden = false;
      list.innerHTML = '<div class="field-hint">Add a rule below if you see an unanswered question in the screenshot.</div>';
      return;
    }
    section.hidden = false;
    list.innerHTML = '<div class="empty-state empty-state-sm" role="status"><span class="spinner" aria-hidden="true"></span>Checking unanswered questions…</div>';
    try {
      const data = await get("/api/portals/" + encodeURIComponent(jobKey) + "/pending-questions");
      const questions = data.questions || [];
      if (!questions.length) {
        list.innerHTML = '<div class="field-hint">No unanswered questions were flagged automatically — add a rule below if needed.</div>';
        return;
      }
      list.innerHTML = questions
        .map((q, i) => {
          const opts = Array.isArray(q.options) ? q.options : [];
          const input = opts.length
            ? '<select class="select select-sm teach-answer" data-q="' + escapeHtml(q.question_text) + '" data-ftype="' + escapeHtml(q.field_type || "select") + '" data-opts=\'' + escapeHtml(JSON.stringify(opts)) + '\'>' +
                '<option value="">Choose the answer to remember…</option>' +
                opts.map((o) => '<option value="' + escapeHtml(o) + '">' + escapeHtml(o) + "</option>").join("") +
              "</select>"
            : '<input class="input input-sm teach-answer" type="text" data-q="' + escapeHtml(q.question_text) + '" data-ftype="' + escapeHtml(q.field_type || "text") + '" data-opts="[]" placeholder="Answer to remember…">';
          return (
            '<div class="teach-q">' +
              '<div class="teach-q-text">Q' + (i + 1) + ": " + escapeHtml(q.question_text) + "</div>" +
              (q.reason ? '<div class="teach-q-reason">' + escapeHtml(q.reason) + "</div>" : "") +
              '<div class="teach-q-row">' + input +
                '<button class="btn btn-primary btn-xs btn-teach-q" type="button">Teach</button>' +
              "</div>" +
            "</div>"
          );
        })
        .join("");
    } catch (err) {
      list.innerHTML = '<div class="field-hint">Could not load pending questions (' + escapeHtml(friendlyError(err)) + '). You can still save a rule below.</div>';
    }
  }

  async function teachRule(question, answer, options, fieldType, btn) {
    if (!question || !answer) { toast("Enter both a question and an answer.", "warning"); return false; }
    setBtnLoading(btn, true, "Saving…");
    try {
      await post("/api/learned-qa", {
        question: question,
        answer: answer,
        options: options || [],
        field_type: fieldType || "text",
        job_id: proofContext.stableId || proofContext.jobId || "",
        company: proofContext.company || "",
      });
      toast('Learned: "' + question.slice(0, 40) + (question.length > 40 ? "…" : "") + '"');
      loadLearnedQa();
      if (proofContext.stableId || proofContext.jobId) {
        loadPendingQuestions(proofContext.stableId || proofContext.jobId);
        loadPortals();
      }
      return true;
    } catch (err) {
      toast(friendlyError(err), "error");
      return false;
    } finally {
      setBtnLoading(btn, false);
    }
  }

  // ── Learned Q&A (settings) ─────────────────────────────────────
  async function loadLearnedQa() {
    const box = $("#learned-qa-list-container");
    if (!box) return;
    try {
      const data = await get("/api/learned-qa");
      const rules = data.rules || [];
      if (!rules.length) {
        box.innerHTML = '<div class="empty-state empty-state-sm">No learned rules yet. Teach one above, or answer a paused question from a proof screenshot.</div>';
        return;
      }
      box.innerHTML = rules
        .map((r) =>
          '<div class="qa-rule">' +
            "<div>" +
              '<div class="qa-rule-q">' + escapeHtml(r.question_pattern) + "</div>" +
              '<div class="qa-rule-a">Answer: <strong>' + escapeHtml(r.user_answer) + "</strong>" +
                (r.hit_count ? ' <span class="qa-rule-hits">(' + r.hit_count + " reuses)</span>" : "") +
              "</div>" +
            "</div>" +
            '<button class="btn btn-danger-ghost btn-xs btn-delete-rule" data-id="' + escapeHtml(r.id) + '">Delete</button>' +
          "</div>"
        )
        .join("");
    } catch (err) {
      box.innerHTML = '<div class="empty-state empty-state-sm">Could not load rules: ' + escapeHtml(err.message) + "</div>";
    }
  }

  // ── Discovery view ─────────────────────────────────────────────
  async function loadSourceHealth() {
    const box = $("#sources-health-container");
    if (!box) return;
    try {
      const data = await get("/api/discovery/sources/health");
      const sources = data.sources || [];
      if (!sources.length) {
        box.innerHTML = '<div class="empty-state empty-state-sm">No ATS sources configured.</div>';
        return;
      }
      box.innerHTML = sources
        .map((s) => {
          const active = s.status === "active";
          return (
            '<div class="source-card">' +
              '<div class="source-card-top">' +
                '<span class="source-name">' + escapeHtml(s.name) + "</span>" +
                '<span class="badge ' + (active ? "badge-emerald" : "badge-rose") + '">' + (active ? "active" : "error") + "</span>" +
              "</div>" +
              '<div class="source-meta">' + escapeHtml(s.source_type) + " · " + escapeHtml(s.board_slug) + "</div>" +
              '<div class="source-meta"><strong>' + s.active_jobs_count + "</strong> active" +
                (s.expired_jobs_count ? " · " + s.expired_jobs_count + " expired" : "") + "</div>" +
              '<div class="source-meta">Synced ' + escapeHtml(fmtDay(s.last_synced_at)) + "</div>" +
              (s.last_error ? '<div class="source-error">' + escapeHtml(String(s.last_error).slice(0, 90)) + "</div>" : "") +
            "</div>"
          );
        })
        .join("");
    } catch (err) {
      box.innerHTML = '<div class="empty-state empty-state-sm">Could not load sources: ' + escapeHtml(err.message) + "</div>";
    }
  }

  function formatPostedAge(postedAt) {
    if (!postedAt) return "Posting date unknown";
    const dt = new Date(postedAt.endsWith("Z") ? postedAt : postedAt + "Z");
    if (isNaN(dt.getTime())) return "Posting date unknown";
    const diffMin = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 60000));
    if (diffMin < 60) return diffMin + "m ago";
    const diffH = Math.floor(diffMin / 60);
    if (diffH < 24) return diffH + "h ago";
    const diffD = Math.floor(diffH / 24);
    if (diffD === 1) return "Yesterday";
    return diffD + "d ago";
  }

  async function loadCanonicalFeed() {
    const feedBox = $("#canonical-live-feed");
    if (!feedBox) return;
    const seq = ++state.reqSeq.canon;
    const c = state.canonical;
    feedBox.setAttribute("aria-busy", "true");
    feedBox.innerHTML = '<div class="empty-state empty-state-sm" role="status"><span class="spinner" aria-hidden="true"></span>Loading verified openings…</div>';
    if ($("#btn-canon-prev")) $("#btn-canon-prev").disabled = true;
    if ($("#btn-canon-next")) $("#btn-canon-next").disabled = true;

    const params = new URLSearchParams({
      freshness: c.freshness || "7d",
      limit: String(c.limit),
      offset: String(c.offset),
    });
    if (c.country) params.set("country", c.country);
    if (c.provider) params.set("provider", c.provider);
    if (c.visa) params.set("visa", c.visa);
    if (c.intl) params.set("intl", c.intl);
    if (c.search) params.set("q", c.search);

    try {
      const canon = await get("/api/discovery/canonical-jobs?" + params.toString());
      const provider = $("#canon-filter-provider");
      const known = new Set(Array.from(provider.options, opt => opt.value));
      for (const name of canon.providers || []) {
        if (!known.has(name)) provider.add(new Option(name.replaceAll("_", " "), name));
      }
      if (seq !== state.reqSeq.canon) return;
      c.total = Number(canon.total || 0);
      const jobs = canon.jobs || [];
      if ($("#canonical-total-pill")) $("#canonical-total-pill").textContent = c.total.toLocaleString() + " verified";
      const page = Math.floor(c.offset / c.limit) + 1;
      const totalPages = Math.max(1, Math.ceil(c.total / c.limit));
      if ($("#canonical-page-info")) $("#canonical-page-info").textContent = "Page " + page + " of " + totalPages + " (" + c.total.toLocaleString() + ")";
      if ($("#btn-canon-prev")) $("#btn-canon-prev").disabled = c.offset <= 0;
      if ($("#btn-canon-next")) $("#btn-canon-next").disabled = (c.offset + c.limit) >= c.total;

      const st = canon.stats || {};
      if ($("#stat-canonical-verified")) $("#stat-canonical-verified").textContent = String(st.verified_jobs ?? 0);
      if ($("#stat-canonical-forms-note")) $("#stat-canonical-forms-note").textContent = String(st.verified_forms ?? 0) + " verified forms";
      if ($("#stat-fresh-7d")) $("#stat-fresh-7d").textContent = String(st.posted_7d ?? 0);
      if ($("#stat-fresh-breakdown")) {
        $("#stat-fresh-breakdown").textContent =
          String(st.posted_1h ?? 0) + " <1h posted · " +
          String(st.appeared_1h ?? 0) + " <1h appeared · " +
          String(st.posted_24h ?? 0) + " <24h";
      }
      if ($("#stat-canonical-companies")) $("#stat-canonical-companies").textContent = String(st.unique_companies ?? 0);
      if ($("#stat-intl-note")) $("#stat-intl-note").textContent = String(st.visa_available ?? 0) + " visa · " + String(st.international_eligible_yes ?? 0) + " intl";
      if ($("#stat-canonical-boards")) $("#stat-canonical-boards").textContent = String(st.unique_boards ?? 0);
      if ($("#stat-canonical-auth-note")) $("#stat-canonical-auth-note").textContent = String(st.auth_required_jobs ?? 0) + " auth-required";
      if ($("#stat-canonical-dups")) $("#stat-canonical-dups").textContent = String(st.duplicates_prevented ?? 0);
      if ($("#stat-canonical-closed-note")) {
        $("#stat-canonical-closed-note").textContent =
          String(st.unresolved_destinations ?? 0) + " unresolved · " + String(st.closed_expired_jobs ?? 0) + " expired";
      }

      if (!jobs.length) {
        const hasCanonFilters = Boolean(c.search || c.country || c.visa || c.intl || c.provider) || c.freshness !== "all";
        feedBox.innerHTML =
          '<div class="empty-state empty-state-sm"><strong>No verified openings match these filters</strong>' +
          "<span>Try widening the date range (14d, 30d, or All) or clearing active filters.</span>" +
          (hasCanonFilters ? '<button class="btn btn-ghost btn-xs" type="button" id="btn-reset-canon-filters">Reset filters</button>' : "") +
          "</div>";
        return;
      }
      feedBox.innerHTML = jobs
        .map((j) => {
          const postedLabel = formatPostedAge(j.posted_at);
          const visaBadge = j.visa_sponsorship === "available"
            ? '<span class="badge badge-emerald">Visa sponsorship</span>'
            : (j.visa_sponsorship === "unavailable" ? '<span class="badge badge-slate">No sponsorship</span>' : "");
          const intlBadge = j.international_eligible === "yes"
            ? '<span class="badge badge-cyan">Intl eligible</span>' : "";
          const relocBadge = j.relocation_assistance === "available"
            ? '<span class="badge badge-cyan">Relocation</span>' : "";
          const applyHref = escapeHtml(safeUrl(j.apply_url || j.job_url));
          return (
            '<div class="job-row">' +
              '<div class="job-row-main">' +
                '<div class="job-row-title">' + escapeHtml(j.title) +
                  '<span class="badge badge-emerald">' + escapeHtml(j.ats_provider) + "</span>" +
                  '<span class="badge badge-slate">' + escapeHtml(postedLabel) + "</span>" +
                  visaBadge + relocBadge + intlBadge +
                "</div>" +
                '<div class="job-row-sub">' +
                  "<span>" + escapeHtml(j.company || j.ats_tenant || "Employer") + "</span>" +
                  "<span>·</span><span>" + escapeHtml(j.country || j.location || "Location unspecified") + "</span>" +
                  "<span>·</span><span>" + escapeHtml(j.workplace_type || "on-site") + "</span>" +
                  (j.salary_text ? "<span>·</span><span>" + escapeHtml(j.salary_text) + "</span>" : "") +
                "</div>" +
              "</div>" +
              '<div class="job-row-actions">' +
                '<a class="btn btn-primary btn-xs" href="' + applyHref + '" target="_blank" rel="noopener noreferrer">Official Apply</a>' +
              "</div>" +
            "</div>"
          );
        })
        .join("");
    } catch (err) {
      if (seq !== state.reqSeq.canon) return;
      feedBox.innerHTML =
        '<div class="empty-state empty-state-sm" role="alert"><strong>Could not load verified openings</strong>' +
        "<span>" + escapeHtml(friendlyError(err)) + "</span>" +
        '<button class="btn btn-ghost btn-xs" type="button" id="btn-retry-canon">Retry</button></div>';
    } finally {
      if (seq === state.reqSeq.canon) feedBox.removeAttribute("aria-busy");
    }
  }

  async function loadApiCredentials() {
    const box = $("#api-credentials-container");
    if (!box) return;
    box.closest(".subpanel").hidden = !state.isAdmin;
    if (!state.isAdmin) return;
    try {
      const data = await get("/api/discovery/credentials");
      const providers = data.providers || [];
      box.innerHTML = providers
        .map((p) => {
          const badge = p.configured
            ? '<span class="badge badge-emerald">Configured (' + escapeHtml(p.key_hint) + ")</span>"
            : '<span class="badge badge-amber">Not configured</span>';
          return (
            '<div class="source-card">' +
              '<div class="source-card-top">' +
                '<span class="source-name">' + escapeHtml(p.name) + "</span>" + badge +
              "</div>" +
              '<div class="source-meta">Env: <code>' + escapeHtml(p.env_var) + '</code> · <a href="' + escapeHtml(safeUrl(p.signup_url)) + '" target="_blank" rel="noopener noreferrer">Get key</a></div>' +
              '<div class="source-meta">' + escapeHtml(p.free_tier_note) + "</div>" +
              '<div class="source-meta">Used: <strong>' + Number(p.records_used || 0) + "</strong> / " + Number(p.quota_limit || 0) + " · Verified jobs: <strong>" + Number(p.unique_verified_jobs || 0) + "</strong></div>" +
              (p.last_test_status ? '<div class="source-meta">Last check: ' + escapeHtml(p.last_test_status) + " (" + escapeHtml(fmtDay(p.last_test_at)) + ")</div>" : "") +
              '<div class="filter-bar">' +
                '<input class="input input-sm api-key-input" type="password" placeholder="Paste API key…" data-provider="' + escapeHtml(p.provider_id) + '">' +
                '<button class="btn btn-secondary btn-xs btn-save-api-key" type="button" data-provider="' + escapeHtml(p.provider_id) + '">Save</button>' +
                '<button class="btn btn-ghost btn-xs btn-test-api-key" type="button" data-provider="' + escapeHtml(p.provider_id) + '">Test</button>' +
              "</div>" +
            "</div>"
          );
        })
        .join("");
    } catch (err) {
      box.innerHTML = '<div class="empty-state empty-state-sm">Could not load credentials: ' + escapeHtml(err.message) + "</div>";
    }
  }

  async function loadJobAlerts() {
    const box = $("#alert-notifications-container");
    if (!box) return;
    try {
      const data = await get("/api/discovery/alerts");
      const notifs = data.notifications || [];
      if (!notifs.length) {
        const count = (data.alerts || []).length;
        box.innerHTML = '<div class="empty-state empty-state-sm">' + count + " active alert(s). No matching notifications yet.</div>";
        return;
      }
      box.innerHTML = notifs
        .slice(0, 20)
        .map((n) => (
          '<div class="job-row">' +
            '<div class="job-row-main">' +
              '<div class="job-row-title">' + escapeHtml(n.title) + "</div>" +
              '<div class="job-row-sub"><span>' + escapeHtml(n.company || "Employer") + "</span><span>·</span><span>" + escapeHtml(formatPostedAge(n.posted_at)) + "</span></div>" +
            "</div>" +
            '<div class="job-row-actions">' +
              '<a class="btn btn-primary btn-xs" href="' + escapeHtml(safeUrl(n.apply_url)) + '" target="_blank" rel="noopener noreferrer">Apply</a>' +
            "</div>" +
          "</div>"
        ))
        .join("");
    } catch (err) {
      box.innerHTML = '<div class="empty-state empty-state-sm">Could not load alerts: ' + escapeHtml(err.message) + "</div>";
    }
  }

  async function loadUniversalDiscovery() {
    const manifestBox = $("#manifest-sources-container");
    if (!manifestBox) return;
    try {
      loadCanonicalFeed();
      loadApiCredentials();
      loadJobAlerts();
      const [manifest, sched] = await Promise.all([
        get("/api/discovery/manifest"),
        get("/api/discovery/scheduler/status").catch(() => null),
      ]);
      if (sched && $("#scheduler-status-badge")) {
        $("#scheduler-status-badge").textContent =
          "Scheduler: " + (sched.paused ? "paused" : (sched.running ? "running" : "idle")) +
          " (" + Number(sched.fast_tier_boards || 0) + " fast · " + Number(sched.pending_crawl_tasks || 0) + " queued)";
      }

      const list = manifest.sources || [];
      if (!list.length) {
        manifestBox.innerHTML = '<div class="empty-state empty-state-sm">No manifest entries found.</div>';
        return;
      }
      manifestBox.innerHTML = list
        .map((m) => {
          const isExcluded = String(m.availability || "").startsWith("excluded_") || m.availability === "private_unavailable" || m.availability === "unavailable_404";
          const badgeCls = m.availability === "available" ? (m.enabled ? "badge-emerald" : "badge-slate") : (isExcluded ? "badge-red" : "badge-amber");
          const statusLabel = m.availability !== "available" ? m.availability : (!m.commercial_allowed ? "personal-free" : (m.enabled ? "enabled" : "zero-spend"));
          const credLine = m.requires_credentials && m.credential_env
            ? '<div class="source-meta">Key: <code>' + escapeHtml(m.credential_env) + "</code></div>"
            : "";
          return (
            '<div class="source-card">' +
              '<div class="source-card-top">' +
                '<span class="source-name">' + escapeHtml(m.name) + "</span>" +
                '<span class="badge ' + badgeCls + '">' + escapeHtml(statusLabel) + "</span>" +
              "</div>" +
              '<div class="source-meta">' + escapeHtml(m.category) + " · " + escapeHtml(m.license) + "</div>" +
              credLine +
              '<div class="source-meta">Processed: <strong>' + Number(m.total_processed || 0).toLocaleString() + "</strong> · Imported: <strong>" + Number(m.boards_imported || 0).toLocaleString() + "</strong></div>" +
              '<div class="source-meta">Usage: <strong>' + Number(m.records_this_month || 0) + "</strong> rec · $" + Number(m.spent_usd_this_month || 0).toFixed(2) + "</div>" +
            "</div>"
          );
        })
        .join("");
    } catch (err) {
      manifestBox.innerHTML = '<div class="empty-state empty-state-sm">Could not load manifest: ' + escapeHtml(err.message) + "</div>";
    }
  }

  async function loadKeywordExpansion() {
    const box = $("#keyword-expansion-container");
    if (!box) return;
    try {
      const data = await get("/api/matching/expand-keywords");
      const keywords = data.expanded_keywords || [];
      if (!keywords.length) {
        box.innerHTML = '<div class="empty-state empty-state-sm">No skills configured. Add skills in your candidate profile.</div>';
        return;
      }
      box.innerHTML =
        '<div class="kw-tags">' + keywords.map((k) => '<span class="skill-tag">' + escapeHtml(k) + "</span>").join("") + "</div>" +
        '<div class="kw-note">Expanded from ' + keywords.length + " terms (" + (data.explanations || []).length +
        " mappings) from: <em>" + escapeHtml((data.original_skills || []).join(", ")) + "</em></div>";
    } catch (err) {
      box.innerHTML = '<div class="empty-state empty-state-sm">Could not expand keywords: ' + escapeHtml(err.message) + "</div>";
    }
  }

  async function loadDiscoveryJobs() {
    const box = $("#discovery-jobs-container");
    if (!box) return;
    const seq = ++state.reqSeq.discovery;
    box.setAttribute("aria-busy", "true");
    box.innerHTML = '<div class="empty-state empty-state-sm" role="status"><span class="spinner" aria-hidden="true"></span>Loading discovered jobs…</div>';
    try {
      const params = new URLSearchParams();
      const q = $("#discovery-filter-search").value.trim();
      const status = $("#discovery-filter-status").value;
      const score = $("#discovery-filter-score").value;
      const type = $("#discovery-filter-type").value;
      const workplace = $("#discovery-filter-workplace").value;
      if (q) params.set("q", q);
      if (status) params.set("status", status);
      if (score) params.set("min_score", score);
      if (type) params.set("employment_type", type);
      if (workplace) params.set("workplace_type", workplace);

      const data = await get("/api/discovery/jobs?" + params.toString());
      if (seq !== state.reqSeq.discovery) return;
      const jobs = data.jobs || [];
      $("#discovery-job-count").textContent = jobs.length + " jobs";
      renderDiscoveryJobs(jobs, { hasFilters: Boolean(q || score || type || workplace || (status && status !== "active")) });
    } catch (err) {
      if (seq !== state.reqSeq.discovery) return;
      box.innerHTML =
        '<div class="empty-state empty-state-sm" role="alert"><strong>Could not load jobs</strong>' +
        "<span>" + escapeHtml(friendlyError(err)) + "</span>" +
        '<button class="btn btn-ghost btn-xs" type="button" id="btn-retry-discovery">Retry</button></div>';
    } finally {
      if (seq === state.reqSeq.discovery) box.removeAttribute("aria-busy");
    }
  }

  function renderDiscoveryJobs(jobs, opts) {
    const box = $("#discovery-jobs-container");
    const hasFilters = Boolean(opts && opts.hasFilters);
    const personalized = Boolean(opts && opts.personalized);
    if (!jobs.length) {
      if (personalized) {
        box.innerHTML =
          '<div class="empty-state empty-state-sm"><strong>No personalized matches found</strong>' +
          "<span>Add technical skills in Profile, or view all discovered jobs.</span>" +
          '<button class="btn btn-ghost btn-xs" type="button" id="btn-reset-discovery-filters">Show all jobs</button></div>';
      } else if (hasFilters) {
        box.innerHTML =
          '<div class="empty-state empty-state-sm"><strong>No jobs match these filters</strong>' +
          "<span>Clear your search query or filter selections to see all jobs.</span>" +
          '<button class="btn btn-ghost btn-xs" type="button" id="btn-reset-discovery-filters">Clear filters</button></div>';
      } else {
        box.innerHTML =
          '<div class="empty-state empty-state-sm"><strong>No discovered jobs yet</strong>' +
          "<span>Click Run discovery or import a posting to evaluate it.</span></div>";
      }
      return;
    }
    box.innerHTML = jobs
      .map((j) => {
        const expired = j.status === "expired";
        const easy = j.apply_type === "Easy Apply" || j.is_easy_apply === true || String(j.source_name || "").toLowerCase().includes("easy apply");
        const fit = j.fit_score != null ? Number(j.fit_score) : null;
        const stableId = j.stable_id || j.id;
        const liUrl = j.linkedin_url || (String(j.stable_id || "").match(/^\d+$/) ? "https://www.linkedin.com/jobs/view/" + j.stable_id + "/" : "");
        const directUrl = j.application_url && !/linkedin\.com|lnkd\.in/i.test(j.application_url) ? j.application_url : "";
        return (
          '<div class="job-row' + (expired ? " is-expired" : "") + '">' +
            '<div class="job-row-main">' +
              '<div class="job-row-title">' + escapeHtml(j.title) +
                (fit != null ? '<span class="badge ' + (fit >= 75 ? "badge-emerald" : fit >= 60 ? "badge-cyan" : "badge-dim") + '">fit ' + fit.toFixed(0) + "%</span>" : "") +
              "</div>" +
              '<div class="job-row-sub">' +
                "<span>" + escapeHtml(j.company) + "</span><span>·</span><span>" + escapeHtml(j.location || (j.is_remote ? "Remote" : "Location not specified")) + "</span>" +
                '<span class="badge ' + (expired ? "badge-rose" : "badge-emerald") + '">' + (expired ? "expired" : "active") + "</span>" +
                '<span class="badge badge-dim">' + escapeHtml(j.workplace_type || (j.is_remote ? "remote" : "on-site")) + "</span>" +
                '<span class="badge badge-dim">' + escapeHtml(j.employment_type || "full-time") + "</span>" +
              "</div>" +
              '<div class="job-row-dates">Discovered ' + escapeHtml(fmtDay(j.discovered_at || j.created_at)) + " · verified " + escapeHtml(fmtDay(j.last_verified_at) || "recent") + "</div>" +
            "</div>" +
            '<div class="job-row-actions">' +
              '<button class="btn btn-ghost btn-xs btn-evaluate" data-stable="' + escapeHtml(stableId) + '">Evaluate</button>' +
              (easy
                ? '<a class="btn btn-ghost btn-xs" href="' + escapeHtml(safeUrl(liUrl || "https://www.linkedin.com/jobs/")) + '" target="_blank" rel="noopener noreferrer">Easy Apply</a>'
                : resolveLinkHtml(stableId, directUrl, "btn btn-ghost btn-xs", directUrl ? "Apply form" : "Find form") +
                  (liUrl ? '<a class="btn btn-ghost btn-xs" href="' + escapeHtml(safeUrl(liUrl)) + '" target="_blank" rel="noopener noreferrer">LinkedIn</a>' : "")) +
            "</div>" +
          "</div>"
        );
      })
      .join("");
  }

  async function loadPersonalized() {
    const box = $("#discovery-jobs-container");
    const btn = $("#btn-load-personalized");
    if (!box) return;
    const seq = ++state.reqSeq.discovery;
    setBtnLoading(btn, true, "Finding…");
    box.setAttribute("aria-busy", "true");
    box.innerHTML = '<div class="empty-state empty-state-sm" role="status"><span class="spinner" aria-hidden="true"></span>Searching personalized matches…</div>';
    try {
      const data = await get("/api/discovery/personalized");
      if (seq !== state.reqSeq.discovery) return;
      const jobs = data.jobs || [];
      $("#discovery-job-count").textContent = jobs.length + " personalized";
      renderDiscoveryJobs(jobs, { personalized: true });
    } catch (err) {
      if (seq !== state.reqSeq.discovery) return;
      box.innerHTML =
        '<div class="empty-state empty-state-sm" role="alert"><strong>Could not load matches</strong>' +
        "<span>" + escapeHtml(friendlyError(err)) + "</span>" +
        '<button class="btn btn-ghost btn-xs" type="button" id="btn-retry-discovery">Back to all jobs</button></div>';
    } finally {
      setBtnLoading(btn, false);
      if (seq === state.reqSeq.discovery) box.removeAttribute("aria-busy");
    }
  }

  // ── Matching view ──────────────────────────────────────────────
  async function evaluateJob(stableId) {
    switchView("matching");
    const card = $("#matching-evaluation-card");
    card.setAttribute("aria-busy", "true");
    card.innerHTML = '<div class="empty-state" role="status"><span class="spinner" aria-hidden="true"></span>Computing deterministic fit…</div>';
    try {
      const data = await post("/api/matching/evaluate", { stable_id: stableId });
      const elig = data.eligibility_status;
      const eligColor = elig === "eligible" ? "is-emerald" : elig === "uncertain" ? "is-amber" : "is-rose";
      const noSkillsEvidence = Number(data.required_skills_score) <= 30 && (!data.matched_requirements || !data.matched_requirements.length);
      card.innerHTML =
        '<div class="eval-head">' +
          "<div>" +
            '<div class="eval-title">' + escapeHtml(data.job_title) + " at " + escapeHtml(data.company) + "</div>" +
            '<div class="eval-elig ' + eligColor + '">Eligibility: ' + escapeHtml(elig) + "</div>" +
          "</div>" +
          '<div class="eval-score">' +
            '<div class="eval-score-value">' + Number(data.overall_score).toFixed(1) + "<small>/100</small></div>" +
            '<div class="eval-score-label">Deterministic fit</div>' +
          "</div>" +
        "</div>" +
        '<div class="eval-components">' +
          evalComp("Required skills · 35%", data.required_skills_score, "is-emerald") +
          evalComp("Responsibilities · 25%", data.responsibilities_score, "") +
          evalComp("Target role · 15%", data.target_role_score, "is-violet") +
          evalComp("Exp & education · 15%", data.experience_edu_score, "") +
          evalComp("Preferred · 10%", data.preferred_skills_score, "is-cyan") +
        "</div>" +
        (noSkillsEvidence
          ? '<div class="inline-notice" role="status"><span>Add technical skills or upload a resume in Profile for a more accurate skill breakdown.</span><button class="btn btn-ghost btn-xs" type="button" id="btn-eval-goto-profile">Complete profile</button></div>'
          : "") +
        '<div class="eval-explanation">' + escapeHtml(data.explanation) + "</div>" +
        '<button class="btn btn-primary btn-sm" id="btn-prepare-pack" data-stable="' + escapeHtml(stableId) + '">Prepare application materials</button>';
    } catch (err) {
      card.innerHTML = '<div class="empty-state" role="alert"><strong>Evaluation failed</strong><span>' + escapeHtml(friendlyError(err)) + "</span></div>";
    } finally {
      card.removeAttribute("aria-busy");
    }
  }

  function evalComp(label, value, cls) {
    return (
      '<div class="eval-comp">' +
        '<div class="eval-comp-label">' + escapeHtml(label) + "</div>" +
        '<div class="eval-comp-value ' + cls + '">' + Number(value).toFixed(0) + "%</div>" +
      "</div>"
    );
  }

  // ── Packs view ─────────────────────────────────────────────────
  async function preparePack(stableId) {
    switchView("packs");
    const box = $("#application-pack-container");
    box.setAttribute("aria-busy", "true");
    box.innerHTML = '<div class="empty-state" role="status"><span class="spinner" aria-hidden="true"></span>Assembling application pack…</div>';
    try {
      const data = await post("/api/application/prepare", { stable_id: stableId });
      const packId = data.id || data.pack_id;
      const drafts = data.question_drafts || [];
      const checklist = data.missing_info_checklist || [];
      box.innerHTML =
        '<div class="pack-head">' +
          '<div class="pack-title">Application pack #' + escapeHtml(packId) + "</div>" +
          '<a class="btn btn-ghost btn-sm" href="/api/application/download/' + escapeHtml(packId) + '" download>Download pack</a>' +
        "</div>" +
        (data.job_match_explanation
          ? '<div class="pack-rationale"><div class="pack-rationale-title">Why this role fits</div><div class="pack-rationale-body">' + escapeHtml(data.job_match_explanation) + "</div></div>"
          : "") +
        '<div class="pack-section">' +
          '<div class="pack-section-head"><span class="pack-section-title">Tailored experience summary</span>' +
            '<button class="btn btn-ghost btn-xs btn-copy" data-target="pack-summary">Copy</button></div>' +
          '<div class="pack-text" id="pack-summary">' + escapeHtml(data.tailored_resume_summary) + "</div>" +
        "</div>" +
        '<div class="pack-section">' +
          '<div class="pack-section-head"><span class="pack-section-title">Cover letter</span>' +
            '<button class="btn btn-ghost btn-xs btn-copy" data-target="pack-cover">Copy</button></div>' +
          '<textarea class="pack-textarea" id="pack-cover">' + escapeHtml(data.cover_letter) + "</textarea>" +
        "</div>" +
        '<div class="pack-section">' +
          '<div class="pack-section-head"><span class="pack-section-title">Screening question drafts</span></div>' +
          (drafts.length
            ? drafts.map((q, i) =>
                '<div class="qa-draft"><div>' +
                  '<div class="qa-draft-q">' + escapeHtml(q.question) + "</div>" +
                  '<div class="qa-draft-a' + (q.draft_answer ? "" : " is-blank") + '" id="qdraft-' + i + '">' +
                    escapeHtml(q.draft_answer || "Left blank — answer this yourself on the employer's form.") +
                  "</div>" +
                "</div>" +
                (q.draft_answer ? '<button class="btn btn-ghost btn-xs btn-copy" data-target="qdraft-' + i + '">Copy</button>' : "") +
              "</div>").join("")
            : '<div class="empty-state empty-state-sm">No screening questions were detected.</div>') +
        "</div>" +
        (checklist.length
          ? '<div class="pack-section"><div class="pack-section-head"><span class="pack-section-title">Pre-submit checklist</span></div>' +
              '<ul class="checklist-list">' + checklist.map((c) => "<li>• " + escapeHtml(c.item || "") + "</li>").join("") + "</ul></div>"
          : "") +
        '<div class="pack-approval">' +
          '<label class="check"><input type="checkbox" id="pack-approval-check"' + (data.user_approved ? " checked" : "") + '> <span>I have reviewed and approved these materials</span></label>' +
          '<button class="btn btn-primary btn-sm" id="btn-confirm-linkedin" data-stable="' + escapeHtml(stableId) + '">Confirm manual LinkedIn submission</button>' +
          '<span class="field-hint">External applications are submitted by you on the employer\u2019s site.</span>' +
        "</div>";

      const approval = $("#pack-approval-check");
      const cover = $("#pack-cover");
      const download = box.querySelector("a[download]");
      let savedCover = cover.value;
      const savePack = async () => {
        if (approval.disabled) return false;
        const approved = approval.checked;
        const text = cover.value;
        approval.disabled = true;
        cover.readOnly = approved;
        try {
          await post("/api/application/approve", { pack_id: packId, approved, cover_letter: text });
          savedCover = text;
          toast(approved ? "Pack approved." : "Draft saved without approval.");
          return true;
        } catch (err) {
          approval.checked = false;
          toast(friendlyError(err), "error");
          return false;
        } finally {
          approval.disabled = false;
          cover.readOnly = false;
        }
      };
      approval.addEventListener("change", savePack);
      cover.addEventListener("input", () => {
        if (approval.checked) {
          approval.checked = false;
          savePack();
        }
      });
      download.addEventListener("click", async (event) => {
        if (approval.disabled || savedCover !== cover.value) {
          event.preventDefault();
          if (await savePack()) download.click();
        }
      });
      loadStatus();
      $("#btn-confirm-linkedin").addEventListener("click", (e) => confirmLinkedIn(stableId, e.currentTarget));
    } catch (err) {
      box.innerHTML = '<div class="empty-state" role="alert"><strong>Preparation failed</strong><span>' + escapeHtml(friendlyError(err)) + "</span></div>";
    } finally {
      box.removeAttribute("aria-busy");
    }
  }

  async function confirmLinkedIn(stableId, btn) {
    setBtnLoading(btn, true, "Recording…");
    try {
      await post("/api/application/confirm-linkedin", {
        stable_id: stableId,
        confirmed: true,
        notes: "Confirmed via dashboard",
      });
      toast("Recorded as submitted in the tracker.");
      switchView("applications");
    } catch (err) {
      toast(friendlyError(err), "error");
    } finally {
      setBtnLoading(btn, false);
    }
  }

  // ── Applications tracker ───────────────────────────────────────
  async function loadJobs() {
    const body = $("#jobs-table-body");
    const seq = ++state.reqSeq.jobs;
    if (body) {
      body.innerHTML = '<tr><td colspan="9" class="table-empty"><span class="spinner" aria-hidden="true"></span> Loading applications…</td></tr>';
    }
    try {
      const q = encodeURIComponent($("#table-search").value.trim());
      const status = encodeURIComponent($("#status-filter").value.trim());
      const data = await get("/api/jobs?limit=" + state.jobsLimit + "&offset=" + state.jobsOffset + "&status=" + status + "&q=" + q);
      if (seq !== state.reqSeq.jobs) return;
      state.jobsTotal = data.total;
      renderJobsTable(data.jobs || [], Boolean(q || status));
      updatePager();
    } catch (err) {
      if (seq !== state.reqSeq.jobs) return;
      if (body) {
        body.innerHTML =
          '<tr><td colspan="9" class="table-empty">Could not load applications (' + escapeHtml(friendlyError(err)) +
          ') <button class="btn btn-ghost btn-xs" type="button" id="btn-retry-jobs">Retry</button></td></tr>';
      }
    }
  }

  function renderJobsTable(jobs, hasFilters) {
    const body = $("#jobs-table-body");
    if (!jobs.length) {
      body.innerHTML =
        '<tr><td colspan="9" class="table-empty">' +
        (hasFilters
          ? 'No applications match these filters. <button class="btn btn-ghost btn-xs" type="button" id="btn-reset-jobs-filters">Clear filters</button>'
          : "No applications recorded yet. Discover and prepare a job to start tracking.") +
        "</td></tr>";
      return;
    }
    body.innerHTML = jobs
      .map((job) => {
        const score = Math.round((job.match_score || 0) * 100);
        const tier = score >= 80 ? "match-high" : score >= 60 ? "match-mid" : "match-low";
        const jobId = job.job_id || job.id;
        const hasExternal = job.url && !/linkedin\.com|lnkd\.in/i.test(job.url);
        const titleLink = hasExternal
          ? '<a href="' + escapeHtml(safeUrl(job.url)) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(job.job_title || job.title || "Untitled") + "</a>"
          : '<a class="btn-resolve-open-form" href="/api/jobs/' + encodeURIComponent(jobId) + '/open-form" data-resolve-url="/api/jobs/' + encodeURIComponent(jobId) + '/resolve-apply-url" data-ready-label="' + escapeHtml(job.job_title || job.title || "Untitled") + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(job.job_title || job.title || "Untitled") + "</a>";
        const liUrl = job.linkedin_url && /linkedin\.com/i.test(job.linkedin_url) ? safeUrl(job.linkedin_url) : "";
        return (
          "<tr>" +
            '<td class="cell-id">#' + escapeHtml(job.id) + "</td>" +
            '<td class="cell-role">' + titleLink +
              (liUrl ? ' <a href="' + escapeHtml(liUrl) + '" target="_blank" rel="noopener noreferrer" title="View on LinkedIn">LI</a>' : "") + "</td>" +
            '<td class="cell-company">' + escapeHtml(job.company || "Unknown") + "</td>" +
            "<td>" + escapeHtml(job.location || "Location not specified") + "</td>" +
            "<td>" + escapeHtml(job.apply_type === "assisted" ? "Assisted (Extension)" : job.apply_type === "automatic" ? "Automatic" : (job.apply_type || "—")) + "</td>" +
            '<td><span class="match-pill ' + tier + '">' + score + "%</span></td>" +
            "<td>" + statusBadgeFor(job.status) +
              (job.proof_screenshot ? ' <button class="btn btn-ghost btn-xs btn-view-proof" data-shot="' + escapeHtml(job.proof_screenshot) + '" data-id="' + escapeHtml(job.id) + '" data-stable-id="' + escapeHtml(jobId) + '" data-title="' + escapeHtml(job.job_title || "") + '" data-company="' + escapeHtml(job.company || "") + '" data-reason="' + escapeHtml(job.failure_reason || "") + '">Proof</button>' : "") +
            "</td>" +
            '<td class="cell-time">' + escapeHtml(fmtWhen(job.apply_type === "reviewed" && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(job.applied_at) ?
              job.applied_at.replace(" ", "T") + "Z" : job.applied_at || job.timestamp)) + "</td>" +
            '<td><div class="row-actions"><select class="select select-sm btn-status-move" data-job="' + escapeHtml(jobId) + '">' +
              '<option value="">Move to…</option>' +
              '<option value="interview">Interview</option>' +
              '<option value="offer">Offer</option>' +
              '<option value="rejected">Rejected</option>' +
              '<option value="submitted">Submitted</option>' +
            "</select></div></td>" +
          "</tr>"
        );
      })
      .join("");
  }

  function updatePager() {
    const start = state.jobsTotal === 0 ? 0 : state.jobsOffset + 1;
    const end = Math.min(state.jobsOffset + state.jobsLimit, state.jobsTotal);
    $("#pagination-info").textContent = "Showing " + start + "–" + end + " of " + state.jobsTotal;
    $("#btn-prev-page").disabled = state.jobsOffset === 0;
    $("#btn-next-page").disabled = end >= state.jobsTotal;
  }

  async function moveStatus(jobId, status, selectEl) {
    if (!status) return;
    if (selectEl) selectEl.disabled = true;
    try {
      await post("/api/tracker/status", { job_id: jobId, status: status });
      toast("Status moved to " + status + ".");
      loadJobs();
      loadStatus();
    } catch (err) {
      if (selectEl) selectEl.value = "";
      toast(friendlyError(err), "error");
    } finally {
      if (selectEl) selectEl.disabled = false;
    }
  }

  // ── Profile view ───────────────────────────────────────────────
  async function loadProfile() {
    const candidateFields = [
      "#cand-full-name", "#cand-email", "#cand-phone", "#cand-location",
      "#cand-headline", "#cand-tech-skills", "#cand-achievements",
      "#pref-target-roles", "#pref-emp-type", "#pref-experience-level",
      "#pref-work-arrangement", "#pref-min-salary", "#pref-eligible-countries", "#pref-min-fit",
    ];
    const initialValues = new Map(candidateFields.map((selector) => [selector, $(selector).value]));
    const setIfUnchanged = (selector, value) => {
      const input = $(selector);
      if (input.value === initialValues.get(selector)) input.value = value;
    };
    try {
      const data = await get("/api/profile");
      $("#profile-resume-path").textContent = data.filename || data.path || "—";
      $("#profile-total-chunks").textContent = data.total_chunks || 0;
      const badge = $("#profile-status-badge");
      if (data.found) {
        badge.className = "badge badge-emerald";
        badge.textContent = "ingested";
      } else {
        badge.className = "badge badge-violet";
        badge.textContent = "no resume";
      }
      renderProfileSections(data.sections || {});
    } catch (err) {
      toast("Could not load resume profile: " + friendlyError(err), "error");
    }

    let loadedProfile = {};
    try {
      const prof = await get("/api/candidate/profile");
      loadedProfile = prof || {};
      setIfUnchanged("#cand-full-name", prof.full_name || "");
      setIfUnchanged("#cand-email", prof.email || "");
      setIfUnchanged("#cand-phone", prof.phone || "");
      setIfUnchanged("#cand-location", prof.location || "");
      setIfUnchanged("#cand-headline", prof.headline || "");
      setIfUnchanged("#cand-tech-skills", (prof.technical_skills || []).join(", "));
      setIfUnchanged("#cand-achievements", (prof.achievements || [])
        .map((a) => (typeof a === "object" ? a.title || a.description || "" : a))
        .join("\n"));
    } catch (err) {
      toast("Could not load candidate details: " + friendlyError(err), "error");
    }
    updateProfileCompleteness(loadedProfile);

    try {
      const pref = await get("/api/candidate/preferences");
      setIfUnchanged("#pref-target-roles", (pref.target_roles || []).join(", "));
      const types = pref.employment_types || ["full-time"];
      setIfUnchanged("#pref-emp-type",
        types.includes("full-time") && types.includes("internship") ? "both"
        : types.includes("internship") ? "internship" : "full-time");
      setIfUnchanged("#pref-experience-level", pref.experience_level || "mid");
      setIfUnchanged("#pref-work-arrangement", pref.work_arrangement || "remote");
      setIfUnchanged("#pref-min-salary", pref.min_salary || 0);
      setIfUnchanged("#pref-eligible-countries", (pref.eligible_countries || []).join(", "));
      setIfUnchanged("#pref-min-fit", pref.min_fit_threshold ?? 60);
    } catch (_) { /* leave blanks */ }
  }

  function updateProfileCompleteness(prof) {
    const banner = $("#profile-completeness-banner");
    if (!banner) return;
    const missing = [];
    if (!String((prof && prof.full_name) || "").trim()) missing.push("full name");
    if (!String((prof && prof.email) || "").trim()) missing.push("email");
    if (!(prof && Array.isArray(prof.technical_skills) && prof.technical_skills.length)) missing.push("technical skills");
    if (missing.length) {
      banner.hidden = false;
      banner.textContent = "Profile incomplete — add your " + missing.join(", ") + " for accurate fit scores and application drafts.";
    } else {
      banner.hidden = true;
      banner.textContent = "";
    }
  }

  function renderProfileSections(sections) {
    const box = $("#profile-sections-container");
    const keys = Object.keys(sections);
    if (!keys.length) {
      box.innerHTML = '<div class="panel"><div class="empty-state"><strong>No extracted sections yet</strong><span>Upload a resume above, or fill in your candidate details.</span></div></div>';
      return;
    }
    box.innerHTML = keys
      .map((key) => {
        const chunks = sections[key] || [];
        const title = key.replace(/_/g, " ");
        let body;
        if (key === "skills") {
          const tags = [];
          chunks.forEach((chunk) => {
            chunk.split(/[,•|\n]+/).forEach((item) => {
              const clean = item.trim();
              if (clean.length > 1 && clean.length < 40) tags.push('<span class="skill-tag">' + escapeHtml(clean) + "</span>");
            });
          });
          body = '<div class="tag-cloud">' + tags.join("") + "</div>";
        } else {
          body = chunks.map((c) => '<div class="chunk-card">' + escapeHtml(c) + "</div>").join("");
        }
        return (
          '<div class="section-card">' +
            '<div class="section-card-head">' +
              '<span class="section-card-title">' + escapeHtml(title) + "</span>" +
              '<span class="count-pill">' + chunks.length + " chunks</span>" +
            "</div>" + body +
          "</div>"
        );
      })
      .join("");
  }

  async function uploadResume(file) {
    if (!file) return;
    const ext = "." + file.name.split(".").pop().toLowerCase();
    if (![".pdf", ".docx", ".doc", ".txt"].includes(ext)) {
      toast("Unsupported format " + ext + ". Use PDF, DOCX, or TXT.", "error");
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      toast("File exceeds the 15 MB limit.", "error");
      return;
    }

    const dropzone = $("#resume-dropzone");
    const progressBox = $("#upload-progress-box");
    const fill = $("#upload-progress-fill");
    const pct = $("#upload-pct-label");
    const label = $("#upload-status-label");

    dropzone.classList.add("is-busy");
    progressBox.hidden = false;
    fill.style.width = "20%";
    pct.textContent = "20%";
    label.textContent = "Uploading " + file.name + "…";

    try {
      const form = new FormData();
      form.append("file", file);
      const data = await api("/api/upload", { method: "POST", body: form });

      fill.style.width = "100%";
      pct.textContent = "100%";
      if (data.warning) throw new Error(data.warning);
      label.textContent = "Resume parsed. Finding matches…";
      toast("Resume parsed. Follow matching progress in Apply Portals.");
      appendLog("success", "Resume uploaded: " + file.name + " (" + (data.chunks_count || 0) + " chunks).");
      setTimeout(() => {
        dropzone.classList.remove("is-busy");
        progressBox.hidden = true;
        fill.style.width = "0%";
        loadProfile();
        loadStatus();
        loadVectorMeta();
      }, 900);
    } catch (err) {
      dropzone.classList.remove("is-busy");
      progressBox.hidden = true;
      toast(err.message, "error");
    }
  }

  async function saveCandidateProfile() {
    const emailInput = $("#cand-email");
    const email = emailInput.value.trim();
    if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      emailInput.setAttribute("aria-invalid", "true");
      emailInput.focus();
      toast("Enter a valid email address (e.g. you@example.com).", "warning");
      return;
    }
    emailInput.removeAttribute("aria-invalid");

    const btn = $("#btn-save-cand-profile");
    const skills = $("#cand-tech-skills").value.split(",").map((s) => s.trim()).filter(Boolean);
    const achievements = $("#cand-achievements").value.split("\n").map((s) => s.trim()).filter(Boolean);
    const payload = {
      full_name: $("#cand-full-name").value.trim(),
      email: email,
      phone: $("#cand-phone").value.trim(),
      location: $("#cand-location").value.trim(),
      headline: $("#cand-headline").value.trim(),
      technical_skills: skills,
      achievements: achievements,
    };
    setBtnLoading(btn, true, "Saving…");
    try {
      await put("/api/candidate/profile", payload);
      toast("Candidate details saved.");
      updateProfileCompleteness(payload);
      loadCandidateStrip();
    } catch (err) {
      toast(friendlyError(err), "error");
    } finally {
      setBtnLoading(btn, false);
    }
  }

  async function savePreferences() {
    const fitInput = $("#pref-min-fit");
    const fitRaw = fitInput.value.trim();
    const minFit = fitRaw === "" ? 60 : Number(fitRaw);
    if (!isFinite(minFit) || minFit < 0 || minFit > 100) {
      fitInput.setAttribute("aria-invalid", "true");
      fitInput.focus();
      toast("Minimum fit threshold must be between 0 and 100%.", "warning");
      return;
    }
    fitInput.removeAttribute("aria-invalid");

    const btn = $("#btn-save-preferences");
    const types = $("#pref-emp-type").value;
    const employmentTypes = types === "both" ? ["full-time", "internship"] : [types];
    setBtnLoading(btn, true, "Saving…");
    try {
      await put("/api/candidate/preferences", {
        target_roles: $("#pref-target-roles").value.split(",").map((s) => s.trim()).filter(Boolean),
        employment_types: employmentTypes,
        experience_level: $("#pref-experience-level").value,
        work_arrangement: $("#pref-work-arrangement").value,
        min_salary: Math.max(0, Number($("#pref-min-salary").value) || 0),
        eligible_countries: $("#pref-eligible-countries").value.split(",").map((s) => s.trim()).filter(Boolean),
        min_fit_threshold: minFit,
      });
      setCutoff(minFit / 100);
      toast("Search preferences saved.");
      loadCandidateStrip();
    } catch (err) {
      toast(friendlyError(err), "error");
    } finally {
      setBtnLoading(btn, false);
    }
  }

  // ── Settings: config ───────────────────────────────────────────
  async function loadConfig() {
    const errBox = $("#settings-load-error");
    if (errBox) errBox.hidden = true;
    try {
      const cfg = await get("/api/config");
      state.config = cfg;
      populateConfigForm(cfg);
    } catch (err) {
      if (errBox) {
        errBox.hidden = false;
        errBox.innerHTML =
          "Could not load settings (" + escapeHtml(friendlyError(err)) +
          ') <button class="btn btn-ghost btn-xs" type="button" id="btn-retry-config">Retry</button>';
      }
    }
  }

  function populateConfigForm(cfg) {
    if (!cfg) return;
    $("#settings-scope").textContent = cfg.personal
      ? "Saved to your account. Search keywords and minimum fit are shared with Profile."
      : "Saved to the system configuration.";
    for (const id of ["cfg-max-apps", "cfg-cookie-policy", "cfg-login-portal-policy"]) {
      $("#" + id).closest(".field").hidden = Boolean(cfg.personal);
    }
    const kw = cfg.search && cfg.search.keywords;
    $("#cfg-keywords").value = Array.isArray(kw) ? kw.join(", ") : kw || "";
    $("#cfg-location").value = (cfg.search && cfg.search.location) || "";
    $("#cfg-max-apps").value = (cfg.apply && cfg.apply.max_applications) || 10;

    const minScore = (cfg.apply && cfg.apply.min_match_score) != null ? cfg.apply.min_match_score : 0.70;
    $("#cfg-min-score").value = minScore;
    $("#cfg-score-display").textContent = Number(minScore).toFixed(2);

    const answers = (cfg.apply && cfg.apply.answers) || {};
    for (const field of $$("[data-personal-screening]")) field.hidden = !cfg.personal;
    $("#cfg-current-salary").value = answers.current_salary || "";
    $("#cfg-current-city").value = answers.current_city || "";
    const common = $("#screening-common");
    const cities = $("#screening-cities");
    common.replaceChildren();
    cities.replaceChildren();
    for (const [key, prompt] of Object.entries(cfg.screening_questions || {})) {
      const wrapper = document.createElement("div");
      wrapper.className = "field";
      const label = document.createElement("label");
      label.className = "field-label";
      label.textContent = prompt;
      const select = document.createElement("select");
      select.className = "select";
      select.id = "cfg-screening-" + key;
      select.dataset.screeningKey = key;
      label.htmlFor = select.id;
      select.add(new Option("Ask me", ""));
      for (const choice of ["Yes", "No"]) select.add(new Option(choice, choice));
      select.value = answers[key] || "";
      wrapper.append(label, select);
      (/_onsite$|_hybrid$/.test(key) ? cities : common).append(wrapper);
    }
    $("#cfg-exp-salary").value = answers.expected_salary || "";
    $("#cfg-years-exp").value = answers.years_of_experience != null ? answers.years_of_experience : "";
    $("#cfg-work-auth").value = answers.work_authorization || answers.legally_authorized || "";
    const spon = String(answers.sponsorship_required ?? answers.require_sponsorship ?? "").toLowerCase();
    $("#cfg-sponsorship").value = spon ? (spon === "true" || spon === "yes" ? "true" : "false") : "";
    $("#cfg-notice").value = answers.notice_period || "";
    if (cfg.browser && cfg.browser.cookie_policy) $("#cfg-cookie-policy").value = cfg.browser.cookie_policy;
    if (cfg.apply && cfg.apply.login_portal_policy) $("#cfg-login-portal-policy").value = cfg.apply.login_portal_policy;
  }

  async function saveConfig() {
    if (!state.config) {
      try { state.config = await get("/api/config"); } catch (_) { state.config = {}; }
    }
    state.config.search = Object.assign({}, state.config.search, {
      keywords: $("#cfg-keywords").value.split(",").map((k) => k.trim()).filter(Boolean),
      location: $("#cfg-location").value.trim(),
    });
    state.config.apply = Object.assign({}, state.config.apply, {
      max_applications: parseInt($("#cfg-max-apps").value, 10) || 10,
      min_match_score: Number($("#cfg-min-score").value),
      login_portal_policy: $("#cfg-login-portal-policy").value,
      answers: Object.assign({}, state.config.apply && state.config.apply.answers, {
        expected_salary: $("#cfg-exp-salary").value.trim(),
        years_of_experience: String($("#cfg-years-exp").value || "").trim(),
        work_authorization: $("#cfg-work-auth").value.trim(),
        sponsorship_required: sponsorshipAnswer("#cfg-sponsorship"),
        notice_period: $("#cfg-notice").value.trim(),
      }),
    });
    state.config.browser = Object.assign({}, state.config.browser, {
      cookie_policy: $("#cfg-cookie-policy").value,
    });

    const btn = $("#btn-save-settings");
    setBtnLoading(btn, true, "Saving…");
    try {
      const { search, apply, personal } = state.config;
      if (personal) {
        await put("/api/candidate/preferences", {
          target_roles: search.keywords,
          target_locations: search.location ? [search.location] : [],
          min_fit_threshold: Math.round(apply.min_match_score * 100),
          screening_answers: {
            ...apply.answers,
            current_salary: $("#cfg-current-salary").value.trim(),
            current_city: $("#cfg-current-city").value.trim(),
            ...Object.fromEntries($$("[data-screening-key]").map(el => [el.dataset.screeningKey, el.value])),
          },
        });
        setCutoff(apply.min_match_score);
        loadCandidateStrip();
      } else {
        await post("/api/config", state.config);
      }
      toast("Configuration saved.");
      appendLog("success", "Updated search and screening parameters.");
    } catch (err) {
      toast(friendlyError(err), "error");
    } finally {
      setBtnLoading(btn, false);
    }
  }

  // ── Search modal ───────────────────────────────────────────────
  function sponsorshipAnswer(selector) {
    const value = $(selector).value;
    return value ? (value === "true" ? "Yes" : "No") : "";
  }

  async function openSearchModal() {
    showModal("#search-modal-overlay", "#search-modal-keywords");

    // Pre-fill screening answers + thresholds from config
    try {
      const cfg = await get("/api/config");
      const answers = (cfg.apply && cfg.apply.answers) || {};
      $("#search-modal-location").value = cfg.search?.location || "";
      $("#launch-exp-salary").value = answers.expected_salary || "";
      $("#launch-years-exp").value = answers.years_of_experience ?? answers.years_experience ?? "";
      $("#launch-work-auth").value = answers.work_authorization || "";
      const sponsorship = String(answers.sponsorship_required ?? answers.visa_sponsorship ?? "").toLowerCase();
      $("#launch-sponsorship").value = sponsorship ? (sponsorship === "yes" || sponsorship === "true" ? "true" : "false") : "";
      $("#launch-notice").value = answers.notice_period || "";
      const types = (cfg.search && cfg.search.job_type) || ["full-time", "internship"];
      $("#search-modal-jt-fulltime").checked = types.includes("full-time");
      $("#search-modal-jt-internship").checked = types.includes("internship");
      $("#search-modal-jt-contract").checked = types.includes("contract");
      $("#search-modal-jt-parttime").checked = types.includes("part-time");
      const minMatch = cfg.apply && cfg.apply.min_match_score;
      if (minMatch != null) {
        const pct = Math.round(minMatch * 100);
        $("#search-modal-threshold").value = pct;
        $("#search-modal-threshold-display").textContent = pct + "%";
      }
    } catch (_) { /* keep defaults */ }

    // Suggested keyword pills
    const pills = $("#search-modal-suggested-pills");
    pills.innerHTML = '<span class="field-hint">Loading resume keywords…</span>';
    try {
      const data = await get("/api/candidate/suggested-keywords");
      const kws = data.suggested_keywords || [];
      if (!kws.length) {
        pills.innerHTML = '<span class="field-hint">No suggested keywords in your profile yet.</span>';
      } else {
        pills.innerHTML = kws
          .map((kw) => '<button class="chip btn-suggest-kw" data-kw="' + escapeHtml(kw) + '">+ ' + escapeHtml(kw) + "</button>")
          .join("");
      }
    } catch (_) {
      pills.innerHTML = '<span class="field-hint">Could not load suggestions.</span>';
    }
  }

  function closeSearchModal() {
    hideModal("#search-modal-overlay");
  }

  async function startSearch() {
    const keywords = $("#search-modal-keywords").value.trim();
    if (!$("#search-modal-location").value.trim()) {
      toast("Choose a target location for this search.", "warning");
      $("#search-modal-location").focus();
      return;
    }
    const jobTypes = [];
    if ($("#search-modal-jt-fulltime").checked) jobTypes.push("full-time");
    if ($("#search-modal-jt-internship").checked) jobTypes.push("internship");
    if ($("#search-modal-jt-contract").checked) jobTypes.push("contract");
    if ($("#search-modal-jt-parttime").checked) jobTypes.push("part-time");

    const numBrowsers = parseInt($("#search-modal-browsers").value, 10) || 2;
    const minScore = Number($("#search-modal-threshold").value) / 100;
    const answers = {
      expected_salary: $("#launch-exp-salary").value.trim(),
      years_of_experience: $("#launch-years-exp").value.trim(),
      work_authorization: $("#launch-work-auth").value,
      sponsorship_required: sponsorshipAnswer("#launch-sponsorship"),
      notice_period: $("#launch-notice").value.trim(),
    };

    closeSearchModal();
    setRunningState(true);
    appendLog("info", "Starting live search · keywords: " + (keywords || "primary role") + " · " + numBrowsers + " browsers · cutoff ≥ " + Math.round(minScore * 100) + "%");

    try {
      await post("/api/search/live", {
        keyword: keywords || undefined,
        keywords: keywords || undefined,
        job_types: jobTypes,
        num_browsers: numBrowsers,
        min_score: minScore,
        answers: answers,
        save_settings: $("#search-modal-save-settings").checked,
        background: $("#search-modal-background").checked,
        headless: $("#search-modal-background").checked,
        location: $("#search-modal-location").value.trim(),
        max_pages: 1,
        target: "linkedin",
      });
      toast("Live search started. Watch the telemetry feed.");
    } catch (err) {
      toast(err.message, "error");
      setRunningState(false);
    }
  }

  // ── Clipboard ──────────────────────────────────────────────────
  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      toast("Copied to clipboard.");
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); toast("Copied to clipboard."); }
      catch (_) { toast("Copy failed.", "error"); }
      ta.remove();
    }
  }

  // ── Event wiring ───────────────────────────────────────────────
  function wireEvents() {
    // Navigation
    $$(".nav-item").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
    $("#btn-menu").addEventListener("click", () => {
      if ($("#sidebar").classList.contains("is-open")) closeSidebar();
      else { openSidebar(); $(".nav-item.active").focus(); }
    });
    $("#sidebar-scrim").addEventListener("click", closeSidebar);

    // Top bar
    $("#btn-search-chrome").addEventListener("click", openSearchModal);
    $("#btn-stop-run").addEventListener("click", async () => {
      try {
        await post("/api/stop");
        toast("Search stopped.");
        setRunningState(false);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Mission shortcuts
    $("#btn-goto-profile").addEventListener("click", () => switchView("profile"));
    $("#btn-goto-discovery").addEventListener("click", () => switchView("discovery"));
    $("#btn-mission-all-portals").addEventListener("click", () => switchView("apply-portals"));
    $("#mission-featured").addEventListener("click", (e) => {
      const details = e.target.closest(".btn-featured-view");
      if (details) {
        const job = state.featuredJobs[Number(details.dataset.idx)];
        if (job) openJobModal(job);
        return;
      }
      const platform = e.target.closest(".btn-filter-platform");
      if (platform) {
        state.portals.platform = platform.dataset.platform;
        state.portals.category = "all";
        switchView("apply-portals");
      }
    });

    // Terminal controls
    $("#log-filter-seg").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      $$("#log-filter-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.logFilter = btn.dataset.filter;
      applyLogFilter();
    });
    $("#btn-copy-logs").addEventListener("click", () => {
      const lines = $$("#terminal-feed .log-line").filter((l) => !l.hidden).map((l) => l.textContent.trim());
      copyText(lines.join("\n"));
    });
    $("#btn-autoscroll").addEventListener("click", (e) => {
      state.autoScroll = !state.autoScroll;
      e.currentTarget.textContent = "Auto: " + (state.autoScroll ? "on" : "off");
    });
    $("#btn-clear-logs").addEventListener("click", () => {
      $("#terminal-feed").innerHTML = "";
    });

    // Discovery
    $("#btn-trigger-discovery").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.querySelector("span").textContent = "Discovering…";
      appendLog("info", "Running discovery across configured sources…");
      try {
        const data = await post("/api/discovery/run", {});
        toast("Discovered " + (data.discovered_count || 0) + " jobs.");
        appendLog("success", "Discovery indexed " + (data.discovered_count || 0) + " jobs.");
        loadDiscoveryJobs();
        loadPortals();
      } catch (err) {
        const msg = friendlyError(err);
        toast(msg, "error");
        appendLog("error", "Discovery failed: " + msg);
      } finally {
        btn.disabled = false;
        btn.querySelector("span").textContent = "Run discovery";
      }
    });
    $("#btn-refresh-sources").addEventListener("click", loadSourceHealth);
    if ($("#btn-refresh-manifest")) $("#btn-refresh-manifest").addEventListener("click", loadUniversalDiscovery);
    if ($("#btn-scheduler-pause")) {
      $("#btn-scheduler-pause").addEventListener("click", async () => {
        try {
          await post("/api/discovery/scheduler/pause", {});
          loadUniversalDiscovery();
        } catch (err) { toast(friendlyError(err), "error"); }
      });
    }
    if ($("#btn-scheduler-resume")) {
      $("#btn-scheduler-resume").addEventListener("click", async () => {
        try {
          await post("/api/discovery/scheduler/resume", {});
          loadUniversalDiscovery();
        } catch (err) { toast(friendlyError(err), "error"); }
      });
    }
    $("#btn-load-personalized").addEventListener("click", loadPersonalized);
    $("#import-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const errBox = $("#import-form-error");
      const titleEl = $("#import-job-title");
      const companyEl = $("#import-job-company");
      const urlEl = $("#import-job-url");
      const descEl = $("#import-job-desc");
      [titleEl, companyEl, urlEl, descEl].forEach((el) => el.removeAttribute("aria-invalid"));
      errBox.hidden = true;

      const title = titleEl.value.trim();
      const company = companyEl.value.trim();
      const appUrl = urlEl.value.trim();
      const desc = descEl.value.trim();
      const problems = [];
      if (!title) { titleEl.setAttribute("aria-invalid", "true"); problems.push("Job title is required"); }
      if (!company) { companyEl.setAttribute("aria-invalid", "true"); problems.push("Company is required"); }
      if (appUrl && !/^https?:\/\//i.test(appUrl)) {
        urlEl.setAttribute("aria-invalid", "true");
        problems.push("Posting URL must start with http:// or https://");
      }
      if (!desc) { descEl.setAttribute("aria-invalid", "true"); problems.push("Job description is required"); }

      if (problems.length) {
        errBox.hidden = false;
        errBox.textContent = problems.join(". ") + ".";
        errBox.focus();
        return;
      }

      const submitBtn = $("#btn-submit-import");
      setBtnLoading(submitBtn, true, "Importing…");
      try {
        await post("/api/discovery/import", {
          title: title,
          company: company,
          location: $("#import-job-location").value.trim(),
          application_url: appUrl,
          description: desc,
        });
        toast("Job imported.");
        e.target.reset();
        loadDiscoveryJobs();
      } catch (err) {
        errBox.hidden = false;
        errBox.textContent = friendlyError(err);
        toast(friendlyError(err), "error");
      } finally {
        setBtnLoading(submitBtn, false);
      }
    });
    $("#import-form").addEventListener("input", (e) => {
      e.target.removeAttribute("aria-invalid");
      if (!$("#import-form [aria-invalid='true']")) $("#import-form-error").hidden = true;
    });
    ["discovery-filter-search", "discovery-filter-status", "discovery-filter-score", "discovery-filter-type", "discovery-filter-workplace"].forEach((id) => {
      const el = $("#" + id);
      el.addEventListener(el.tagName === "INPUT" ? "input" : "change", debounce(loadDiscoveryJobs, 300));
    });

    // Phase 9 Canonical Freshness & International Feed + Credentials + Alerts
    if ($("#canonical-freshness-chips")) {
      $("#canonical-freshness-chips").addEventListener("click", (e) => {
        const chip = e.target.closest(".chip");
        if (!chip) return;
        $$("#canonical-freshness-chips .chip").forEach((c) => c.classList.toggle("is-active", c === chip));
        state.canonical.freshness = chip.dataset.freshness || "7d";
        state.canonical.offset = 0;
        loadCanonicalFeed();
      });
    }
    ["canon-filter-search", "canon-filter-country", "canon-filter-visa", "canon-filter-intl", "canon-filter-provider"].forEach((id) => {
      const el = $("#" + id);
      if (!el) return;
      el.addEventListener(el.tagName === "INPUT" ? "input" : "change", debounce(() => {
        state.canonical.search = ($("#canon-filter-search") && $("#canon-filter-search").value.trim()) || "";
        state.canonical.country = ($("#canon-filter-country") && $("#canon-filter-country").value) || "";
        state.canonical.visa = ($("#canon-filter-visa") && $("#canon-filter-visa").value) || "";
        state.canonical.intl = ($("#canon-filter-intl") && $("#canon-filter-intl").value) || "";
        state.canonical.provider = ($("#canon-filter-provider") && $("#canon-filter-provider").value) || "";
        state.canonical.offset = 0;
        loadCanonicalFeed();
      }, 250));
    });
    if ($("#btn-canon-prev")) $("#btn-canon-prev").addEventListener("click", () => {
      state.canonical.offset = Math.max(0, state.canonical.offset - state.canonical.limit);
      loadCanonicalFeed();
    });
    if ($("#btn-canon-next")) $("#btn-canon-next").addEventListener("click", () => {
      state.canonical.offset += state.canonical.limit;
      loadCanonicalFeed();
    });
    if ($("#btn-refresh-creds")) $("#btn-refresh-creds").addEventListener("click", loadApiCredentials);
    if ($("#api-credentials-container")) {
      $("#api-credentials-container").addEventListener("click", async (e) => {
        const saveBtn = e.target.closest(".btn-save-api-key");
        if (saveBtn) {
          const pid = saveBtn.dataset.provider;
          const card = saveBtn.closest(".source-card");
          const inp = card ? card.querySelector(".api-key-input") : null;
          const val = inp ? inp.value.trim() : "";
          if (!val) {
            toast("Paste an API key before saving.", "warning");
            if (inp) inp.focus();
            return;
          }
          setBtnLoading(saveBtn, true, "Saving…");
          try {
            await post("/api/discovery/credentials", { provider_id: pid, api_key: val });
            if (inp) inp.value = "";
            toast("Credential updated securely.");
            loadApiCredentials();
          } catch (err) {
            toast(friendlyError(err), "error");
          } finally {
            setBtnLoading(saveBtn, false);
          }
          return;
        }
        const testBtn = e.target.closest(".btn-test-api-key");
        if (testBtn) {
          const pid = testBtn.dataset.provider;
          setBtnLoading(testBtn, true, "Testing…");
          try {
            const res = await post("/api/discovery/credentials/" + encodeURIComponent(pid) + "/test", {}, );
            toast(pid + ": " + res.status + " — " + (res.message || ""));
            loadApiCredentials();
          } catch (err) {
            toast(friendlyError(err), "error");
          } finally {
            setBtnLoading(testBtn, false);
          }
        }
      });
    }
    if ($("#job-alert-form")) {
      $("#job-alert-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        const keywords = $("#alert-keywords").value.trim();
        const country = $("#alert-country").value.trim();
        if (!keywords && !country) {
          toast("Enter keywords or a country before creating an alert.", "warning");
          $("#alert-keywords").focus();
          return;
        }
        const btn = $("#btn-create-alert");
        setBtnLoading(btn, true, "Saving…");
        try {
          const res = await post("/api/discovery/alerts", {
            keywords: keywords,
            country: country,
          });
          toast("Alert saved (" + (res.notifications_generated || 0) + " matches).");
          e.target.reset();
          loadJobAlerts();
        } catch (err) {
          toast(friendlyError(err), "error");
        } finally {
          setBtnLoading(btn, false);
        }
      });
    }
    if ($("#btn-evaluate-alerts")) $("#btn-evaluate-alerts").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      setBtnLoading(btn, true, "Checking…");
      try {
        const res = await post("/api/discovery/alerts/evaluate", {});
        toast("Evaluated alerts: " + (res.new_notifications || 0) + " new.");
        loadJobAlerts();
      } catch (err) {
        toast(friendlyError(err), "error");
      } finally {
        setBtnLoading(btn, false);
      }
    });

    // Portals
    $("#portal-tabs").addEventListener("click", (e) => {
      const tab = e.target.closest(".tab");
      if (!tab) return;
      $$("#portal-tabs .tab").forEach((t) => t.classList.toggle("active", t === tab));
      state.portals.category = tab.dataset.category;
      state.portals.platform = "all";
      loadPortals();
    });
    $("#portal-dynamic-platform-pills").addEventListener("click", (e) => {
      const pill = e.target.closest(".platform-pill");
      if (!pill) return;
      const plat = pill.dataset.platform;
      state.portals.platform = state.portals.platform.toLowerCase() === plat.toLowerCase() ? "all" : plat;
      loadPortals();
    });
    $("#portal-platform-select").addEventListener("change", (e) => {
      state.portals.platform = e.target.value;
      loadPortals();
    });
    $("#portal-view-toggle").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      $$("#portal-view-toggle .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      state.portals.viewMode = btn.dataset.mode;
      localStorage.setItem("autobot_portal_view", btn.dataset.mode);
      renderPortals();
    });
    $("#portal-threshold-slider").addEventListener("input", (e) => {
      $("#portal-threshold-val").textContent = e.target.value + "%";
    });
    $("#portal-prev").onclick = () => loadPortals(Math.max(0, state.portals.offset - state.portals.size));
    $("#portal-next").onclick = () => loadPortals(state.portals.offset + state.portals.size);
    $("#refresh-reviews").onclick = refreshQueue;
    $("#send-reviewed").onclick = approveReviewed;
    $("#select-eligible").onclick = () => {
      const p = state.portals;
      p.selected.clear();
      p.jobs.filter(j => j.can_queue).sort((a, b) => b.match_score - a.match_score)
        .slice(0, p.batchSize).forEach(job => p.selected.add(String(job.id)));
      renderPortals();
      updateBatchBar();
    };
    $("#auto-selected").onclick = previewAutomatic;
    $("#auto-cancel").onclick = () => $("#auto-dialog").close();
    for (const action of ["connect", "check", "disconnect"]) {
      const button = $("#mail-" + action);
      button.onclick = () => mailboxAction(action, button);
    }
    $("#inspect-selected").onclick = () => {
      const items = state.portals.jobs.filter(j => state.portals.selected.has(String(j.id)));
      if (items.some(j => !j.can_queue)) return toast("Select roles with a Review form button. Other roles need manual completion.", "warning");
      queueRequest("inspect", items.map(j => ({key:j.id})), $("#inspect-selected"));
    };
    $("#portal-threshold-slider").addEventListener("change", async (e) => {
      const val = Number(e.target.value);
      e.target.disabled = true;
      try {
        await put("/api/candidate/preferences", {min_fit_threshold:val});
        setCutoff(val / 100);
        loadPortals();
      } catch (err) { setCutoff(state.portals.minScore); toast(friendlyError(err), "error"); }
      finally { e.target.disabled = false; }
    });
    $("#portals-search-input").addEventListener("input", debounce((e) => {
      state.portals.search = e.target.value.trim();
      loadPortals();
    }, 300));
    $("#btn-refresh-portals").addEventListener("click", loadPortals);
    $("#btn-delete-all-portals").addEventListener("click", () =>
      deletePortals({ all: true, category: state.portals.category, platform: state.portals.platform }, "Delete every scraped opportunity? This cannot be undone.")
    );

    // Portals grid (delegated)
    const grid = $("#portals-cards-grid");
    grid.addEventListener("change", (e) => {
      if (e.target.classList.contains("portal-check")) {
        const id = e.target.dataset.id;
        if (e.target.checked) state.portals.selected.add(id);
        else state.portals.selected.delete(id);
        e.target.closest(".portal-card").classList.toggle("is-selected", e.target.checked);
        updateBatchBar();
      }
    });
    grid.addEventListener("click", (e) => {
      const inspect = e.target.closest(".inspect-one");
      if (inspect) return queueRequest("inspect", [{key:state.portals.jobs[Number(inspect.dataset.idx)].id}], inspect);
      const viewBtn = e.target.closest(".btn-view-desc");
      if (viewBtn) {
        const job = state.portals.jobs[parseInt(viewBtn.dataset.idx, 10)];
        if (job) openJobModal(job);
        return;
      }
      const filterBtn = e.target.closest(".btn-filter-platform, .btn-filter-only");
      if (filterBtn) {
        state.portals.platform = filterBtn.dataset.platform;
        loadPortals();
        return;
      }
      const groupSel = e.target.closest(".btn-group-select");
      if (groupSel) {
        const plat = groupSel.dataset.platform.toLowerCase();
        const inGroup = state.portals.jobs.filter((j) => platformName(j).toLowerCase() === plat);
        const allSelected = inGroup.length && inGroup.every((j) => state.portals.selected.has(String(j.id != null ? j.id : j.job_id)));
        inGroup.forEach((j) => {
          const id = String(j.id != null ? j.id : j.job_id);
          if (allSelected) state.portals.selected.delete(id);
          else state.portals.selected.add(id);
        });
        renderPortals();
        updateBatchBar();
        return;
      }
      const delBtn = e.target.closest(".btn-delete-one");
      if (delBtn) {
        deletePortals({ job_id: delBtn.dataset.id }, 'Delete "' + delBtn.dataset.title + '" at ' + delBtn.dataset.company + "?");
      }
    });

    $("#portals-select-all-checkbox").addEventListener("change", (e) => {
      state.portals.selected.clear();
      if (e.target.checked) {
        state.portals.jobs.forEach((j) => state.portals.selected.add(String(j.id != null ? j.id : j.job_id)));
      }
      renderPortals();
      updateBatchBar();
    });
    $("#btn-clear-selection").addEventListener("click", () => {
      state.portals.selected.clear();
      renderPortals();
      updateBatchBar();
    });
    $("#btn-delete-selected").addEventListener("click", () =>
      deletePortals({ job_ids: Array.from(state.portals.selected) }, "Delete " + state.portals.selected.size + " selected opportunities?")
    );

    // Tracker
    $("#table-search").addEventListener("input", debounce(() => { state.jobsOffset = 0; loadJobs(); }, 300));
    $("#status-filter").addEventListener("change", () => { state.jobsOffset = 0; loadJobs(); });
    $("#btn-refresh-jobs").addEventListener("click", loadJobs);
    $("#btn-prev-page").addEventListener("click", () => { state.jobsOffset = Math.max(0, state.jobsOffset - state.jobsLimit); loadJobs(); });
    $("#btn-next-page").addEventListener("click", () => { state.jobsOffset += state.jobsLimit; loadJobs(); });
    $("#jobs-table-body").addEventListener("change", (e) => {
      if (e.target.classList.contains("btn-status-move")) moveStatus(e.target.dataset.job, e.target.value, e.target);
    });

    // Profile
    const dropzone = $("#resume-dropzone");
    const fileInput = $("#resume-file-input");
    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
    fileInput.addEventListener("change", (e) => uploadResume(e.target.files[0]));
    ["dragenter", "dragover"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.add("is-drag"); }));
    ["dragleave", "drop"].forEach((ev) => dropzone.addEventListener(ev, (e) => { e.preventDefault(); dropzone.classList.remove("is-drag"); }));
    dropzone.addEventListener("drop", (e) => { if (e.dataTransfer.files[0]) uploadResume(e.dataTransfer.files[0]); });
    $("#btn-save-cand-profile").addEventListener("click", saveCandidateProfile);
    $("#btn-save-preferences").addEventListener("click", savePreferences);

    // Settings
    $("#btn-save-settings").addEventListener("click", saveConfig);
    $("#cfg-min-score").addEventListener("input", (e) => { $("#cfg-score-display").textContent = Number(e.target.value).toFixed(2); });
    $("#btn-save-browser-config").addEventListener("click", saveBrowserConfiguration);
    $("#btn-refresh-learned-qa").addEventListener("click", loadLearnedQa);
    $("#btn-add-learned-qa").addEventListener("click", async (e) => {
      const q = $("#learned-qa-new-q").value.trim();
      const a = $("#learned-qa-new-a").value.trim();
      const ok = await teachRule(q, a, [], "text", e.currentTarget);
      if (ok) {
        $("#learned-qa-new-q").value = "";
        $("#learned-qa-new-a").value = "";
      }
    });
    $("#learned-qa-list-container").addEventListener("click", async (e) => {
      const btn = e.target.closest(".btn-delete-rule");
      if (!btn) return;
      try {
        await del("/api/learned-qa/" + encodeURIComponent(btn.dataset.id));
        toast("Rule deleted.");
        loadLearnedQa();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    // Search modal
    $("#search-modal-close-btn").addEventListener("click", closeSearchModal);
    $("#search-modal-cancel-btn").addEventListener("click", closeSearchModal);
    $("#search-modal-submit-btn").addEventListener("click", startSearch);
    $("#search-modal-overlay").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeSearchModal(); });
    $("#search-modal-threshold").addEventListener("input", (e) => { $("#search-modal-threshold-display").textContent = e.target.value + "%"; });
    $("#threshold-presets").addEventListener("click", (e) => {
      const chip = e.target.closest(".chip");
      if (!chip) return;
      $("#search-modal-threshold").value = chip.dataset.val;
      $("#search-modal-threshold-display").textContent = chip.dataset.val + "%";
    });
    $("#browser-count-buttons").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      $$("#browser-count-buttons .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      $("#search-modal-browsers").value = btn.dataset.count;
      $("#search-modal-browsers-label").textContent = btn.dataset.count + " browsers";
    });
    $("#search-modal-suggested-pills").addEventListener("click", (e) => {
      const chip = e.target.closest(".btn-suggest-kw");
      if (!chip) return;
      const input = $("#search-modal-keywords");
      const cur = input.value.trim();
      const kw = chip.dataset.kw;
      if (!cur) input.value = kw;
      else {
        const parts = cur.split(",").map((p) => p.trim());
        if (!parts.includes(kw)) input.value = cur + ", " + kw;
      }
      input.focus();
    });

    // Job modal
    $("#modal-close-btn").addEventListener("click", closeJobModal);
    $("#modal-cancel-btn").addEventListener("click", closeJobModal);
    $("#job-modal-overlay").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeJobModal(); });
    $("#modal-delete-btn").addEventListener("click", () => {
      if (!modalJob) return;
      const id = modalJob.id != null ? modalJob.id : modalJob.job_id;
      closeJobModal();
      deletePortals({ job_id: id }, 'Delete "' + modalJob.title + '" at ' + modalJob.company + "?");
    });

    // Proof modal
    $("#proof-modal-close-btn").addEventListener("click", closeProofModal);
    $("#proof-modal-dismiss-btn").addEventListener("click", closeProofModal);
    $("#proof-modal-overlay").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeProofModal(); });
    $("#proof-teach-section").addEventListener("click", (e) => {
      const btn = e.target.closest(".btn-teach-q");
      if (!btn) return;
      const input = btn.parentElement.querySelector(".teach-answer");
      let opts = [];
      try { opts = JSON.parse(input.dataset.opts || "[]"); } catch (_) { /* noop */ }
      teachRule(input.dataset.q, input.value.trim(), opts, input.dataset.ftype, btn);
    });
    $("#btn-proof-teach-custom").addEventListener("click", async (e) => {
      const q = $("#proof-custom-q").value.trim();
      const a = $("#proof-custom-a").value.trim();
      const ok = await teachRule(q, a, [], "text", e.currentTarget);
      if (ok) {
        $("#proof-custom-q").value = "";
        $("#proof-custom-a").value = "";
      }
    });

    // Delegated: proof buttons, slow/redirected apply-form resolver, evaluate, prepare, copy, empty-state actions
    document.addEventListener("click", async (e) => {
      const resolveLink = e.target.closest(".btn-resolve-open-form");
      if (resolveLink && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        if (resolveLink.getAttribute("aria-busy") === "true") return;
        const resolveUrl = resolveLink.dataset.resolveUrl;
        if (!resolveUrl) return;
        const labelEl = resolveLink.querySelector("span") || resolveLink;
        const origText = labelEl.textContent;
        resolveLink.setAttribute("aria-busy", "true");
        labelEl.textContent = "Finding form…";
        try {
          const res = await api(resolveUrl, { timeoutMs: 15000 });
          if (res && res.apply_url) {
            const targetUrl = safeUrl(res.apply_url);
            resolveLink.href = targetUrl;
            resolveLink.classList.remove("btn-resolve-open-form");
            labelEl.textContent = resolveLink.dataset.readyLabel || "Apply form";
            const win = window.open(targetUrl, "_blank", "noopener,noreferrer");
            if (!win) toast("Employer form found — click \"" + labelEl.textContent + "\" again to open.", "info");
          } else {
            labelEl.textContent = origText;
            toast((res && res.reason) || "No public employer application link was found for this posting.", "warning");
          }
        } catch (err) {
          labelEl.textContent = origText;
          toast(friendlyError(err, "Could not resolve employer application link."), "error");
        } finally {
          resolveLink.removeAttribute("aria-busy");
        }
        return;
      }
      const proof = e.target.closest(".btn-view-proof");
      if (proof) {
        openProofModal(proof.dataset.shot, proof.dataset.title, proof.dataset.company, proof.dataset.reason, proof.dataset.id || "", proof.dataset.stableId || proof.dataset.id || "");
        return;
      }
      const evalBtn = e.target.closest(".btn-evaluate");
      if (evalBtn) { evaluateJob(evalBtn.dataset.stable); return; }
      const packBtn = e.target.closest("#btn-prepare-pack");
      if (packBtn) { preparePack(packBtn.dataset.stable); return; }
      if (e.target.closest("#btn-eval-goto-profile")) { switchView("profile"); return; }
      if (e.target.closest("#btn-portals-goto-discovery")) { switchView("discovery"); return; }
      if (e.target.closest("#btn-retry-portals")) { loadPortals(); return; }
      if (e.target.closest("#btn-retry-discovery")) { loadDiscoveryJobs(); return; }
      if (e.target.closest("#btn-retry-canon")) { loadCanonicalFeed(); return; }
      if (e.target.closest("#btn-retry-jobs")) { loadJobs(); return; }
      if (e.target.closest("#btn-retry-config")) { loadConfig(); return; }
      if (e.target.closest("#btn-reset-portal-filters")) {
        state.portals.category = "all";
        state.portals.platform = "all";
        state.portals.search = "";
        $$("#portal-tabs .tab").forEach((t) => t.classList.toggle("active", t.dataset.category === "all"));
        $("#portals-search-input").value = "";
        setCutoff(state.portals.minScore);
        loadPortals();
        return;
      }
      if (e.target.closest("#btn-reset-discovery-filters")) {
        $("#discovery-filter-search").value = "";
        $("#discovery-filter-status").value = "active";
        $("#discovery-filter-score").value = "";
        $("#discovery-filter-type").value = "";
        $("#discovery-filter-workplace").value = "";
        loadDiscoveryJobs();
        return;
      }
      if (e.target.closest("#btn-reset-canon-filters")) {
        state.canonical.freshness = "all";
        state.canonical.country = "";
        state.canonical.provider = "";
        state.canonical.visa = "";
        state.canonical.intl = "";
        state.canonical.search = "";
        state.canonical.offset = 0;
        $$("#canonical-freshness-chips .chip").forEach((c) => c.classList.toggle("is-active", c.dataset.freshness === "all"));
        if ($("#canon-filter-search")) $("#canon-filter-search").value = "";
        if ($("#canon-filter-country")) $("#canon-filter-country").value = "";
        if ($("#canon-filter-visa")) $("#canon-filter-visa").value = "";
        if ($("#canon-filter-intl")) $("#canon-filter-intl").value = "";
        if ($("#canon-filter-provider")) $("#canon-filter-provider").value = "";
        loadCanonicalFeed();
        return;
      }
      if (e.target.closest("#btn-reset-jobs-filters")) {
        $("#table-search").value = "";
        $("#status-filter").value = "";
        state.jobsOffset = 0;
        loadJobs();
        return;
      }
      const copyBtn = e.target.closest(".btn-copy");
      if (copyBtn) {
        const target = $("#" + copyBtn.dataset.target);
        if (target) copyText(target.value != null ? target.value : target.textContent);
      }
    });

    $("#btn-toggle-onboarding")?.addEventListener("click", () => {
      const p = $("#onboarding-panel");
      if (p) p.hidden = !p.hidden;
    });
    $("#btn-close-onboarding")?.addEventListener("click", () => {
      if ($("#onboarding-panel")) $("#onboarding-panel").hidden = true;
    });
    $("#ob-resume-input")?.addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        const res = await fetch("/api/v1/profile/resume", {method: "POST", body: fd});
        if (!res.ok) throw new Error((await res.json()).error || "Upload failed");
        toast("Resume parsed and profile updated.");
        await loadOnboarding();
        loadCandidateStrip();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-complete-onboarding")?.addEventListener("click", async () => {
      const mode = $("#ob-mode")?.value || "manual";
      const limit = Number($("#ob-daily-limit")?.value || 150);
      const auth = Boolean($("#ob-authorize")?.checked);
      if (mode === "automatic" && !auth) {
        return toast("Check the authorization box to enable Automatic mode.", "warning");
      }
      try {
        await post("/api/v1/profile/onboarding", {
          profile: {
            full_name: $("#ob-full-name")?.value || "",
            email: $("#ob-email")?.value || "",
            phone: $("#ob-phone")?.value || "",
            location: $("#ob-location")?.value || "",
          },
          preferences: {
            target_roles: ($("#ob-roles")?.value || "").split(",").map(s => s.trim()).filter(Boolean),
            work_arrangement: $("#ob-arrangement")?.value || "any",
            screening_answers: {
              expected_salary: $("#ob-salary")?.value || "",
              notice_period: $("#ob-notice")?.value || "",
              india_authorized: $("#ob-auth")?.value || "",
              india_sponsorship: $("#ob-sponsor")?.value || "",
              current_city: $("#ob-location")?.value || "",
            },
          },
          application_mode: mode,
          daily_limit: limit,
          authorize: auth,
        });
        toast("Setup saved.");
        $("#onboarding-panel").hidden = true;
        loadEngineSummary();
        loadCandidateStrip();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-engine-mode-toggle")?.addEventListener("click", async (e) => {
      const next = e.currentTarget.dataset.nextMode || "manual";
      try {
        await post("/api/v1/applications/mode", {mode: next, authorize: next === "automatic", enqueue: next === "automatic"});
        toast("Switched to " + next + " mode.");
        loadEngineSummary();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-engine-pause-toggle")?.addEventListener("click", async (e) => {
      const isPaused = e.currentTarget.dataset.paused === "1";
      try {
        await post(queueUrl(), {action: isPaused ? "resume" : "pause"});
        toast(isPaused ? "Engine resumed." : "Engine paused.");
        loadEngineSummary();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#mode-settings-panel")?.addEventListener("input", (e) => {
      if (e.currentTarget) e.currentTarget.dataset.edited = "1";
    });
    $("#btn-save-mode")?.addEventListener("click", async () => {
      const mode = $("#set-app-mode")?.value || "manual";
      const limit = Number($("#set-daily-limit")?.value || 150);
      const auth = Boolean($("#set-authorize-auto")?.checked);
      try {
        await post("/api/v1/applications/mode", {mode, daily_limit: limit, authorize: auth, enqueue: mode === "automatic" && auth});
        toast("Mode settings saved.");
        loadModeSettings();
        loadEngineSummary();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-revoke-mode")?.addEventListener("click", async () => {
      try {
        await post("/api/v1/applications/mode", {mode: "manual", revoke: true});
        toast("Automatic authorization revoked.");
        loadModeSettings();
        loadEngineSummary();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-refresh-saved-answers")?.addEventListener("click", loadSavedAnswers);
    $("#btn-refresh-facts")?.addEventListener("click", loadProfileFacts);
    $("#eng-threshold-presets")?.addEventListener("click", async (e) => {
      const chip = e.target.closest(".chip");
      if (!chip) return;
      const pct = Number(chip.dataset.val);
      if ($("#eng-threshold-input")) $("#eng-threshold-input").value = String(pct);
      try {
        await put("/api/candidate/preferences", {min_fit_threshold: pct});
        setCutoff(pct / 100);
        toast("Matching threshold updated to " + pct + "%.");
        loadEngineSummary();
        loadMissionFeatured();
        loadCandidateStrip();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-eng-apply-threshold")?.addEventListener("click", async () => {
      const pct = Number($("#eng-threshold-input")?.value);
      if (!isFinite(pct) || pct < 0 || pct > 100) return toast("Enter a percentage between 0 and 100.", "warning");
      try {
        await put("/api/candidate/preferences", {min_fit_threshold: pct});
        setCutoff(pct / 100);
        toast("Matching threshold updated to " + pct + "%.");
        loadEngineSummary();
        loadMissionFeatured();
        loadCandidateStrip();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#btn-eng-apply-limit")?.addEventListener("click", async () => {
      const limit = Number($("#eng-daily-limit")?.value);
      if (!isFinite(limit) || limit < 0 || limit > 150) return toast("Daily limit must be between 0 and 150.", "warning");
      try {
        await post("/api/v1/applications/mode", {daily_limit: Math.round(limit)});
        toast("Daily limit saved (" + Math.round(limit) + ").");
        loadEngineSummary();
        loadModeSettings();
      } catch (err) { toast(friendlyError(err), "error"); }
    });
    $("#pref-threshold-presets")?.addEventListener("click", (e) => {
      const chip = e.target.closest(".chip");
      if (!chip) return;
      if ($("#pref-min-fit")) $("#pref-min-fit").value = chip.dataset.val;
      $$("#pref-threshold-presets .chip").forEach(c => c.classList.toggle("is-active", c === chip));
    });
    $("#btn-eng-edit-prefs")?.addEventListener("click", () => switchView("profile"));
    $("#btn-eng-view-history")?.addEventListener("click", () => switchView("applications"));
    $("#btn-eng-saved-answers")?.addEventListener("click", () => switchView("settings"));

    // Only the top dialog owns keyboard focus and Escape (proof can overlay details).
    document.addEventListener("keydown", (e) => {
      const active = modalStack.at(-1);
      if (!active && e.key === "Escape" && $("#sidebar").classList.contains("is-open")) {
        closeSidebar();
        $("#btn-menu").focus();
      }
      if (!active) return;
      if (e.key === "Escape") {
        e.preventDefault();
        if (active.overlay.id === "search-modal-overlay") closeSearchModal();
        else if (active.overlay.id === "job-modal-overlay") closeJobModal();
        else closeProofModal();
      } else if (e.key === "Tab") {
        const controls = $$("button, a[href], input, select, textarea, [tabindex]", active.overlay)
          .filter((el) => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
        const first = controls[0];
        const last = controls.at(-1);
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    });
  }

  function debounce(fn, wait) {
    let t;
    return function (...args) {
      clearTimeout(t);
      t = setTimeout(() => fn.apply(this, args), wait);
    };
  }

  // ── Boot ───────────────────────────────────────────────────────
  async function init() {
    try {
      const me = await get("/api/auth/me");
      state.isAdmin = me?.is_admin === true;
      if ($("#account-logout")) $("#account-logout").hidden = !me?.strict;
      if (me?.strict) loadMailbox();
    } catch (err) {
      if (err.status === 401) return showAuth();
      if (err.status === 502 || err.status === 503 || err.status >= 500) {
        if ($("#engine-mode-summary")) $("#engine-mode-summary").textContent = "Backend offline — execution disabled";
        if ($("#eng-confirmed")) $("#eng-confirmed").textContent = "—";
        if ($("#btn-engine-pause-toggle")) $("#btn-engine-pause-toggle").disabled = true;
        if ($("#btn-engine-mode-toggle")) $("#btn-engine-mode-toggle").disabled = true;
        toast(err.message || "Execution backend is unavailable.", "error");
        return;
      }
    }
    if ($("#account-logout")) {
      $("#account-logout").onclick = async () => { await post("/api/auth/logout", {}); location.reload(); };
    }
    wireEvents();
    if (location.hash === "#mailbox" || location.hash === "#review-queue") {
      if (location.hash === "#mailbox") history.replaceState(null, "", location.pathname);
      switchView("apply-portals");
    }
    initSSE();
    loadStatus();
    loadCandidateStrip();
    loadVectorMeta();
    loadMissionFeatured();
    loadEngineSummary();
    loadOnboarding();
    const statusTimer = setInterval(loadStatus, 10000);
    window.addEventListener("pagehide", (event) => {
      if (event.persisted) return;
      clearInterval(statusTimer);
      reviewCursor = ""; reviewPages = [];
      clearTimeout(reviewTimer);
      clearTimeout(searchTimer);
      state.sseSource?.close();
    }, {once:true});
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
