(() => {
  const SUBMIT_RE = /^(submit( (my |your )?application)?|send application|apply now)$/i;
  const CONFIRM_RE = /(thank you for applying|your application has been (?:received|submitted)|application submitted|thank you for your application|your application has been sent)/i;
  const REF_RE = /(?:application|receipt|confirmation)\s*(?:id|number|reference)[: #\s]+([\w-]{5,80})/i;
  const ERROR_RE = /(something went wrong|submission failed|already applied|invalid field|please correct|required field is missing|unable to submit|error processing your application)/i;
  const BLOCKED_RE = /(verify (?:that )?you are human|complete (?:the )?(?:captcha|security check)|sign in to apply)/i;
  const EMP_BLOCKED_RE = /(access denied|you have been blocked|request blocked|automated requests? not permitted)/i;

  function setNativeValue(el, value) {
    const proto = el.tagName === "TEXTAREA"
      ? HTMLTextAreaElement.prototype
      : el.tagName === "SELECT"
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, "value");
    if (desc && desc.set) {
      desc.set.call(el, value);
    } else {
      el.value = value;
    }
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
  }

  function findSubmitButton() {
    const btns = Array.from(document.querySelectorAll("button, input[type=submit]"));
    return btns.find((b) => SUBMIT_RE.test((b.innerText || b.value || "").trim())) || null;
  }

  function controlLabel(el) {
    if (el.type === "file") {
      const fid = `${el.name || ""} ${el.id || ""}`.toLowerCase();
      if (fid.includes("cover_letter") || fid.includes("cover-letter")) return "Cover letter";
      if (fid.includes("resume") || fid.includes("cv")) return "Resume";
    }
    const lblBy = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
      .map((id) => document.getElementById(id)?.innerText || "").join(" ").trim();
    if (lblBy) return lblBy;
    if (el.getAttribute("aria-label")) return el.getAttribute("aria-label").trim();
    const lbl = el.labels?.[0];
    if (lbl) {
      const clone = lbl.cloneNode(true);
      clone.querySelectorAll("select,input,button,textarea,[role=listbox]").forEach((x) => x.remove());
      const t = clone.textContent.trim();
      if (t) return t;
    }
    return el.getAttribute("placeholder") || el.name || el.id || "";
  }

  function isIgnoredControl(el) {
    if (el.matches(".iti__search-input[type=search]:not([name])") || (el.id?.startsWith("iti-") && el.type === "search")) return true;
    if (el.matches(".select-shell > input[required][aria-hidden=true]:not([name]):not([id])")) return true;
    if (!el.name && !el.id && (el.getAttribute("aria-hidden") === "true" || el.tabIndex === -1)) return true;
    if (el.id?.startsWith("application_form_equality_monitoring_") && !el.name && !el.required) return true;
    return false;
  }

  function getControls() {
    const btn = findSubmitButton();
    const form = btn?.closest("form") || document.querySelector("form") || document.body;
    const raw = Array.from(
      form.querySelectorAll("input:not([type=hidden]):not([type=submit]):not([type=button]), textarea, select")
    ).filter((el) => !el.disabled && !isIgnoredControl(el));
    return { form, raw };
  }

  async function openComboMenu(el, queryText = "") {
    const ctrl = el.closest(".select__control");
    const btn = ctrl?.querySelector(".select__dropdown-indicator, button") || ctrl || el;
    if (el.getAttribute("aria-expanded") !== "true") {
      el.focus();
      for (const ev of ["pointerdown", "mousedown", "mouseup", "click"]) {
        btn.dispatchEvent(new MouseEvent(ev, { bubbles: true, cancelable: true, button: 0, view: window }));
      }
      await new Promise((r) => setTimeout(r, 220));
    }
    if (queryText) {
      setNativeValue(el, queryText);
      await new Promise((r) => setTimeout(r, 850));
    }
    const listId = el.getAttribute("aria-controls") || el.getAttribute("aria-owns");
    return listId ? document.getElementById(listId) : null;
  }

  async function readComboOptions(el) {
    const menu = await openComboMenu(el);
    if (!menu) return [];
    return Array.from(menu.querySelectorAll("[role=option]:not([aria-disabled=true])"))
      .map((o) => o.innerText.trim())
      .filter(Boolean);
  }

  async function selectComboValue(el, targetValue, isAsyncSearch = false) {
    if (!targetValue) return true;
    const menu = await openComboMenu(el, isAsyncSearch ? targetValue.split(",")[0].trim() : "");
    if (!menu) return false;
    const opts = Array.from(menu.querySelectorAll("[role=option]:not([aria-disabled=true])"));
    const opt = opts.find((o) => o.innerText.trim() === targetValue)
      || (isAsyncSearch ? opts.find((o) => o.innerText.trim().toLowerCase().includes(targetValue.split(",")[0].trim().toLowerCase())) : null);
    if (!opt) {
      el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      return false;
    }
    opt.click();
    await new Promise((r) => setTimeout(r, 150));
    return true;
  }

  async function inspectForm() {
    const { raw } = getControls();
    const fields = [];
    for (let i = 0; i < raw.length; i++) {
      const el = raw[i];
      let kind = el.matches("input[role=combobox]") ? "combobox" : (el.type || el.tagName.toLowerCase());
      if (el.id === "candidate-location" && kind === "combobox") kind = "city";
      let options = el.options
        ? Array.from(el.options).filter((o) => !o.disabled && o.value).map((o) => o.label.trim())
        : [];
      if (kind === "combobox" && !el.name.endsWith("[]")) {
        options = await readComboOptions(el);
        el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
        el.blur();
      }
      let label = controlLabel(el);
      if (kind === "file" && label === "Attach" && el.name === "resume") label = "Resume";
      if (kind === "file" && label === "Attach" && el.name === "cover_letter") label = "Cover letter";
      fields.push({
        index: i,
        name: el.name || el.id || "",
        id: el.id || "",
        label,
        type: kind,
        required: Boolean(el.required || el.getAttribute("aria-required") === "true" || /[*]/.test(el.labels?.[0]?.innerText || "")),
        options,
        constraints: ["min", "max", "step", "minlength", "maxlength", "pattern", "autocomplete"].map((k) => el.getAttribute(k)),
      });
    }
    return { url: location.href, fields };
  }

  function findControlByMeta(form, raw, f) {
    if (f.id) {
      const byId = form.querySelector(`#${CSS.escape(f.id)}`);
      if (byId && !byId.disabled) return byId;
    }
    if (f.name) {
      const matches = Array.from(form.querySelectorAll(`[name="${CSS.escape(f.name)}"]`)).filter((e) => !e.disabled);
      if (matches.length === 1) return matches[0];
    }
    return raw[f.index] || null;
  }

  async function populateForm(plan, resume) {
    const destinationVerified =
      location.origin === new URL(plan.expected_url).origin &&
      location.pathname.replace(/\/+$/, "").startsWith(new URL(plan.expected_url).pathname.replace(/\/+$/, "").replace(/\/(apply|applications\/new)$/, ""));
    if (!destinationVerified) {
      return { destinationVerified: false, validationPassed: false, mismatches: ["Destination URL mismatch"] };
    }
    const { form, raw } = getControls();
    const ordered = [
      ...plan.fields.filter((f) => f.type !== "file" && f.type !== "omit-file"),
      ...plan.fields.filter((f) => f.type === "file"),
    ];
    for (const f of ordered) {
      const el = findControlByMeta(form, raw, f);
      if (!el) continue;
      const val = String(f.value || "");
      if (f.type === "file") {
        if (resume?.base64) {
          const bin = atob(resume.base64);
          const bytes = new Uint8Array(bin.length);
          for (let j = 0; j < bin.length; j++) bytes[j] = bin.charCodeAt(j);
          const file = new File([bytes], resume.filename, { type: resume.mime || "application/pdf" });
          const dt = new DataTransfer();
          dt.items.add(file);
          el.files = dt.files;
          el.dispatchEvent(new Event("change", { bubbles: true }));
          el.dispatchEvent(new Event("input", { bubbles: true }));
        }
      } else if (f.type === "combobox" || f.type === "city" || f.type === "search_single") {
        if (val) {
          await selectComboValue(el, val, f.type === "city" || f.type === "search_single");
        }
      } else if (f.type === "select-one") {
        if (val) {
          const opt = Array.from(el.options).find((o) => o.label.trim() === val || o.value === val);
          if (opt) setNativeValue(el, opt.value);
        }
      } else if (f.type === "checkbox") {
        const want = val === "Yes";
        if (el.checked !== want) el.click();
      } else if (f.type === "radio") {
        if (val && (el.value === val || controlLabel(el) === val)) {
          if (!el.checked) el.click();
        }
      } else if (val) {
        setNativeValue(el, val);
      }
    }

    // Poll up to 7s for async S3 resume upload / conditional DOM updates to settle
    const fileExpected = (plan.fields.find((f) => f.type === "file") || {}).value || "";
    const deadline = Date.now() + 7000;
    while (Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 300));
      if (!fileExpected || (form.innerText || "").includes(fileExpected)) break;
      const fMeta = plan.fields.find((f) => f.type === "file");
      const fEl = fMeta ? findControlByMeta(form, raw, fMeta) : null;
      if (fEl?.files?.length && fEl.files[0].name === fileExpected) {
        // Give async S3 upload 1.2s if input hasn't switched to uploaded state yet
        if (Date.now() + 1200 < deadline) continue;
        break;
      }
    }
    const mismatches = [];
    const { form: afterForm, raw: afterRaw } = getControls();
    for (const f of plan.fields) {
      const expected = String(f.value || "");
      if (!expected || f.type === "omit-file") continue;
      if (f.type === "file") {
        const el = findControlByMeta(afterForm, afterRaw, f);
        const hasDirect = Boolean(el?.files?.length && el.files[0].name === expected);
        const hasText = (afterForm.innerText || "").includes(expected);
        if (!hasDirect && !hasText) {
          mismatches.push(`${f.label}: resume not attached`);
        }
        continue;
      }
      const el = findControlByMeta(afterForm, afterRaw, f);
      if (!el) continue;
      if (f.type === "combobox" || f.type === "city" || f.type === "search_single") {
        const single = el.closest(".select__control")?.querySelector(".select__single-value")?.innerText?.trim() || el.value;
        const token = (f.type === "city" ? expected.split(",")[0] : expected.split(" ")[0]).trim().toLowerCase();
        const dialMatch = /^\+\d{1,4}$/.test(single) && expected.endsWith(single);
        if (!single || (!single.toLowerCase().includes(token) && !dialMatch)) {
          mismatches.push(`${f.label}: expected "${expected}", got "${single}"`);
        }
      } else if (f.type === "select-one") {
        const lbl = el.selectedOptions?.[0]?.label?.trim() || "";
        if (lbl !== expected) mismatches.push(`${f.label}: expected "${expected}", got "${lbl}"`);
      } else if (f.type === "checkbox") {
        if (el.checked !== (expected === "Yes")) mismatches.push(`${f.label}: checkbox mismatch`);
      } else if (f.type !== "radio") {
        const norm = (s) => f.type === "tel" ? s.replace(/[\s().-]/g, "") : s.trim();
        if (norm(el.value) !== norm(expected)) {
          mismatches.push(`${f.label}: expected "${expected}", got "${el.value}"`);
        }
      }
    }
    const missingRequired = plan.fields.filter((f) => f.required && !String(f.value || "").trim()).map((f) => f.label);
    return {
      destinationVerified: true,
      validationPassed: mismatches.length === 0 && missingRequired.length === 0,
      mismatches,
      missingRequired,
    };
  }

  function detectOutcome() {
    const text = document.body?.innerText || "";
    if (EMP_BLOCKED_RE.test(text)) {
      return { outcome: "employer_blocked", detail: "Employer page shows access block.", url: location.href };
    }
    const hasVisibleCaptcha = Boolean(
      document.querySelector(".cf-turnstile, .g-recaptcha, .h-captcha, iframe[src*='bframe']")
    );
    if (hasVisibleCaptcha || BLOCKED_RE.test(text)) {
      return { outcome: "verification_required", detail: "Employer interactive verification prompt is visible.", url: location.href };
    }
    const invalidCount = document.querySelectorAll("[aria-invalid='true'], .error").length;
    if (ERROR_RE.test(text) || invalidCount > 0) {
      return { outcome: "validation_error", detail: "Validation error visible on form.", url: location.href };
    }
    const confirmMatch = text.match(CONFIRM_RE);
    const hasUploadForm = document.querySelectorAll("form input[type=file]").length > 0;
    const refMatch = text.match(REF_RE);
    const pathThanks = /\/(thanks|thank-you|confirmation|success|submitted)\/?$/i.test(location.pathname);
    if (confirmMatch && !hasUploadForm && (refMatch || pathThanks || !findSubmitButton())) {
      const receipt = `${confirmMatch[0]} · ${refMatch ? refMatch[1] : location.pathname}`;
      return { outcome: "confirmed", receipt, detail: "Employer confirmation observed in DOM.", url: location.href };
    }
    return { outcome: "uncertain", detail: "No confirmation screen detected yet.", url: location.href };
  }

  // Watch DOM transitions and confirmation redirects after user-initiated submission
  let observerTimer = null;
  let syncedOnce = false;
  function maybeSyncConfirmed() {
    if (syncedOnce) return;
    const res = detectOutcome();
    if (res.outcome === "confirmed") {
      syncedOnce = true;
      chrome.runtime.sendMessage({ type: "SYNC_TAB", outcome: res }).catch(() => {
        syncedOnce = false;
      });
    }
  }
  const observer = new MutationObserver(() => {
    clearTimeout(observerTimer);
    observerTimer = setTimeout(maybeSyncConfirmed, 600);
  });
  if (document.body) {
    observer.observe(document.body, { childList: true, subtree: true });
    setTimeout(maybeSyncConfirmed, 700);
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    (async () => {
      if (msg.type === "INSPECT_FORM") {
        const res = await inspectForm();
        sendResponse({ ok: true, ...res });
      } else if (msg.type === "POPULATE_FORM") {
        const res = await populateForm(msg.plan, msg.resume);
        sendResponse({ ok: true, ...res });
      } else if (msg.type === "DETECT_OUTCOME") {
        sendResponse(detectOutcome());
      }
    })().catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));
    return true;
  });
})();
