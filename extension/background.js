const DEFAULT_API_BASE = "http://127.0.0.1:8002";

async function getConfig() {
  const data = await chrome.storage.local.get(["apiBase", "authToken", "userEmail"]);
  return {
    apiBase: (data.apiBase || DEFAULT_API_BASE).replace(/\/+$/, ""),
    authToken: data.authToken || "",
    userEmail: data.userEmail || "",
  };
}

async function apiFetch(path, options = {}) {
  const { apiBase, authToken } = await getConfig();
  const headers = { ...(options.headers || {}) };
  if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
  if (options.body && typeof options.body === "string" && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(`${apiBase}${path}`, {
    ...options,
    headers,
  });
  const ct = resp.headers.get("content-type") || "";
  if (!resp.ok) {
    let errMsg = `HTTP ${resp.status}`;
    if (ct.includes("application/json")) {
      const data = await resp.json().catch(() => ({}));
      errMsg = data.error || data.message || errMsg;
    }
    throw new Error(errMsg);
  }
  return resp;
}

async function fetchResumeBase64() {
  const resp = await apiFetch("/api/v1/extension/resume");
  const filename = resp.headers.get("X-Resume-Filename") || "resume.pdf";
  const sha256 = resp.headers.get("X-Resume-Sha256") || "";
  const mime = resp.headers.get("Content-Type") || "application/pdf";
  const buf = await resp.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return { filename, sha256, mime, base64: btoa(binary) };
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (msg.type === "GET_STATE") {
      const cfg = await getConfig();
      const tabState = msg.tabId ? (await chrome.storage.session.get(`tab_${msg.tabId}`))[`tab_${msg.tabId}`] : null;
      let me = null;
      try {
        const r = await apiFetch("/api/v1/auth/me");
        me = await r.json();
      } catch {
        me = { authenticated: false };
      }
      sendResponse({ ok: true, config: cfg, me, tabState });
      return;
    }

    if (msg.type === "CONNECT_LOCAL") {
      const apiBase = (msg.apiBase || DEFAULT_API_BASE).replace(/\/+$/, "");
      await chrome.storage.local.set({ apiBase });
      const resp = await fetch(`${apiBase}/api/v1/extension/session`, { method: "POST" });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.error || "Sign in with email and password or enable local dashboard session.");
      }
      const data = await resp.json();
      await chrome.storage.local.set({ apiBase, authToken: data.token, userEmail: data.email || "" });
      sendResponse({ ok: true, data });
      return;
    }

    if (msg.type === "LOGIN") {
      const apiBase = (msg.apiBase || DEFAULT_API_BASE).replace(/\/+$/, "");
      const resp = await fetch(`${apiBase}/api/v1/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: msg.email, password: msg.password, browser: false }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok || !data.token) {
        throw new Error(data.error || "Authentication failed.");
      }
      await chrome.storage.local.set({ apiBase, authToken: data.token, userEmail: data.user?.email || msg.email });
      sendResponse({ ok: true, data });
      return;
    }

    if (msg.type === "LOGOUT") {
      await chrome.storage.local.remove(["authToken", "userEmail"]);
      sendResponse({ ok: true });
      return;
    }

    if (msg.type === "LIST_JOBS") {
      const r = await apiFetch("/api/v1/extension/jobs");
      sendResponse({ ok: true, data: await r.json() });
      return;
    }

    if (msg.type === "PREPARE_AND_FILL") {
      const tabId = msg.tabId;
      const inspectRes = await chrome.tabs.sendMessage(tabId, { type: "INSPECT_FORM" });
      if (!inspectRes?.ok) {
        throw new Error(inspectRes?.error || "Could not inspect ATS form in this tab.");
      }
      const prepResp = await apiFetch("/api/v1/extension/prepare", {
        method: "POST",
        body: JSON.stringify({
          url: inspectRes.url,
          fields: inspectRes.fields,
          job_key: msg.jobKey || null,
        }),
      });
      const plan = await prepResp.json();
      const resume = plan.fields.some((f) => f.type === "file") ? await fetchResumeBase64() : null;
      const fillRes = await chrome.tabs.sendMessage(tabId, {
        type: "POPULATE_FORM",
        plan,
        resume,
      });
      const tabState = {
        plan,
        fillRes,
        updatedAt: Date.now(),
      };
      await chrome.storage.session.set({ [`tab_${tabId}`]: tabState });
      sendResponse({ ok: true, tabState });
      return;
    }

    if (msg.type === "SAVE_ANSWER") {
      const r = await apiFetch("/api/v1/extension/answer", {
        method: "POST",
        body: JSON.stringify(msg.payload),
      });
      sendResponse({ ok: true, data: await r.json() });
      return;
    }

    if (msg.type === "SYNC_TAB") {
      const tabId = msg.tabId || sender.tab?.id;
      const stored = (await chrome.storage.session.get(`tab_${tabId}`))[`tab_${tabId}`];
      if (!stored?.plan?.attempt_token) {
        throw new Error("No prepared AutoBot attempt found for this tab.");
      }
      const outcomeRes = msg.outcome || (await chrome.tabs.sendMessage(tabId, { type: "DETECT_OUTCOME" }));
      const syncResp = await apiFetch("/api/v1/extension/sync", {
        method: "POST",
        body: JSON.stringify({
          attempt_token: stored.plan.attempt_token,
          outcome: outcomeRes.outcome,
          receipt: outcomeRes.receipt || "",
          detail: outcomeRes.detail || "",
          current_url: outcomeRes.url || stored.plan.expected_url,
          destination_verified: Boolean(stored.fillRes?.destinationVerified),
          validation_passed: Boolean(stored.fillRes?.validationPassed),
        }),
      });
      const synced = await syncResp.json();
      stored.lastSync = synced;
      await chrome.storage.session.set({ [`tab_${tabId}`]: stored });
      if (synced.state === "confirmed") {
        await chrome.action.setBadgeText({ tabId, text: "OK" });
        await chrome.action.setBadgeBackgroundColor({ tabId, color: "#16a34a" });
      }
      sendResponse({ ok: true, synced, outcome: outcomeRes });
      return;
    }
  })().catch((err) => {
    sendResponse({ ok: false, error: err?.message || String(err) });
  });
  return true;
});
