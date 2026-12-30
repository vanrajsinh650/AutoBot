const $ = (s) => document.querySelector(s);

let activeTabId = null;

async function bg(msg) {
  return chrome.runtime.sendMessage(msg);
}

function setPill(cls, text) {
  const pill = $("#passb-pill");
  pill.className = `pill ${cls}`;
  pill.textContent = text;
}

function renderMissing(missingFields, fieldsList) {
  const panel = $("#missing-panel");
  const box = $("#missing-list");
  if (!missingFields?.length) {
    panel.hidden = true;
    box.replaceChildren();
    return;
  }
  panel.hidden = false;
  box.replaceChildren();
  for (const item of missingFields) {
    const wrap = document.createElement("div");
    wrap.className = "missing-item";
    const lbl = document.createElement("label");
    lbl.textContent = `${item.label} (${item.reason})`;
    const ctrl = document.createElement(item.options?.length ? "select" : "input");
    if (item.options?.length) {
      ctrl.add(new Option("Choose exact option…", ""));
      for (const opt of item.options) ctrl.add(new Option(opt, opt));
    }
    if (item.suggested_answer) ctrl.value = item.suggested_answer;
    const choiceSel = document.createElement("select");
    choiceSel.add(new Option("Remember & answer automatically", "remember_auto"));
    choiceSel.add(new Option("Use for this application only", "once"));
    choiceSel.add(new Option("Ask me every time", "ask_every_time"));
    const saveBtn = document.createElement("button");
    saveBtn.className = "btn-secondary";
    saveBtn.textContent = "Save & Re-populate";
    saveBtn.onclick = async () => {
      const val = ctrl.value.trim();
      if (!val) return;
      saveBtn.disabled = true;
      await bg({
        type: "SAVE_ANSWER",
        payload: {
          label: item.label,
          type: item.type,
          options: item.options,
          scope: item.scope,
          value: val,
          choice: choiceSel.value,
        },
      });
      await runFill();
    };
    wrap.append(lbl, ctrl, choiceSel, saveBtn);
    box.append(wrap);
  }
}

async function loadJobs() {
  const list = $("#jobs-list");
  list.textContent = "Loading verified roles…";
  const res = await bg({ type: "LIST_JOBS" });
  if (!res?.ok) {
    list.textContent = res?.error || "Failed to load roles.";
    return;
  }
  const jobs = res.data.jobs || [];
  if (!jobs.length) {
    list.textContent = "No queued/pending eligible roles right now.";
    return;
  }
  list.replaceChildren();
  for (const j of jobs.slice(0, 15)) {
    const row = document.createElement("div");
    row.className = "job-item";
    row.innerHTML = `<div class="job-item-title">${j.title}</div><div class="job-item-meta">${j.company} · ${j.provider} · ${j.match_score}% fit</div>`;
    const btn = document.createElement("button");
    btn.className = "btn-secondary";
    btn.textContent = "Open Verified Form";
    btn.onclick = () => chrome.tabs.create({ url: j.apply_url });
    row.append(btn);
    list.append(row);
  }
}

async function runFill() {
  if (!activeTabId) return;
  $("#btn-fill").disabled = true;
  setPill("pill-idle", "Inspecting…");
  const res = await bg({ type: "PREPARE_AND_FILL", tabId: activeTabId });
  $("#btn-fill").disabled = false;
  if (!res?.ok) {
    setPill("pill-err", "Blocked");
    $("#tab-status").textContent = res?.error || "Unable to prepare form.";
    return;
  }
  const { plan, fillRes } = res.tabState;
  $("#btn-sync").hidden = false;
  renderMissing(plan.missing_fields, plan.fields);
  if (fillRes.destinationVerified && fillRes.validationPassed) {
    setPill("pill-ok", "Pass B Verified");
    $("#tab-status").textContent =
      `Populated ${plan.company} (${plan.title}) with ${plan.resume.filename}. Review, complete any employer verification on the page, and click Submit.`;
  } else {
    setPill("pill-warn", "Review Required");
    const errs = [...(fillRes.mismatches || []), ...(fillRes.missingRequired || []).map((x) => `Missing: ${x}`)];
    $("#tab-status").textContent = errs.join(" · ") || "Complete missing fields below before submitting.";
  }
}

async function init() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  activeTabId = tab?.id || null;
  const st = await bg({ type: "GET_STATE", tabId: activeTabId });
  if (st?.config?.apiBase) $("#api-base").value = st.config.apiBase;

  if (!st?.me?.authenticated) {
    $("#auth-line").textContent = "Not signed in";
    $("#auth-panel").hidden = false;
    $("#main-panel").hidden = true;
    $("#btn-logout").hidden = true;
  } else {
    $("#auth-line").textContent = `${st.me.email} · uid ${st.me.user_id}`;
    $("#auth-panel").hidden = true;
    $("#main-panel").hidden = false;
    $("#btn-logout").hidden = false;
    if (st.tabState?.lastSync?.state === "confirmed") {
      setPill("pill-ok", "Confirmed");
      $("#tab-status").textContent = "Employer confirmation synced to AutoBot.";
    } else if (st.tabState?.fillRes) {
      $("#btn-sync").hidden = false;
      renderMissing(st.tabState.plan?.missing_fields, st.tabState.plan?.fields);
    }
    await loadJobs();
  }
}

$("#btn-connect-local").onclick = async () => {
  $("#auth-error").textContent = "";
  const res = await bg({ type: "CONNECT_LOCAL", apiBase: $("#api-base").value });
  if (!res?.ok) $("#auth-error").textContent = res?.error || "Connection failed.";
  else await init();
};

$("#btn-login").onclick = async () => {
  $("#auth-error").textContent = "";
  const res = await bg({
    type: "LOGIN",
    apiBase: $("#api-base").value,
    email: $("#login-email").value,
    password: $("#login-pass").value,
  });
  if (!res?.ok) $("#auth-error").textContent = res?.error || "Login failed.";
  else await init();
};

$("#btn-logout").onclick = async () => {
  await bg({ type: "LOGOUT" });
  await init();
};

$("#btn-fill").onclick = runFill;
$("#btn-refresh-jobs").onclick = loadJobs;
$("#btn-sync").onclick = async () => {
  const res = await bg({ type: "SYNC_TAB", tabId: activeTabId });
  if (!res?.ok) {
    setPill("pill-err", "Sync Error");
    $("#tab-status").textContent = res?.error || "Sync failed.";
    return;
  }
  const s = res.synced;
  setPill(s.state === "confirmed" ? "pill-ok" : "pill-warn", s.state);
  $("#tab-status").textContent = s.state === "confirmed"
    ? "Confirmed & synced to AutoBot tracker (Assisted)."
    : `Synced status: ${s.state} (${s.reason || ""}). Not counted as submitted.`;
};

init();
