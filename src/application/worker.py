"""Run with python -m src.application.worker on a private, restricted-egress host."""

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import time
import uuid
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from src.application import dispatch, email_code, questions
from src.application.autofill_policy import verified_contact_answer
from src.application.preflight import contact, preflight
from src.application.providers import ADAPTERS
from src.application.question_engine import ATTEST_RE, SENSITIVE_RE, resolve_form_fields
from src.application.reviewed import (
    auto_preview,
    change,
    claim,
    enabled,
    proof_dir,
    replenish_all_automatic,
    suggest_screening_answers,
    validate_current,
)
from src.application.screening import valid_city
from src.application.validation import pass_a_expected_values, pass_b_actual_browser_values
from src.browser.backends.provider_factory import get_browser_backend
from src.notifications.email_service import EmailNotificationService
from src.storage.db import get_candidate_profile, get_db_connection, get_profile_facts, init_db
from src.utils.logger import logger


class Manual(Exception):
    pass


CHALLENGE = '.cf-turnstile,.g-recaptcha,.h-captcha,iframe[src*="bframe"]:visible,iframe[src*="hcaptcha"],iframe[src*="challenges.cloudflare"],input[type=password]'
BLOCKED = re.compile(
    r"verify (?:that )?you are human|complete (?:the )?(?:captcha|security check)|sign in to apply",
    re.IGNORECASE,
)
EMPLOYER_BLOCKED = re.compile(
    r"access denied|you have been blocked|sorry, you have been blocked|request blocked|automated (?:requests?|submissions?) (?:are )?not (?:permitted|allowed)",
    re.IGNORECASE,
)
ERROR = re.compile(
    r"something went wrong|submission failed|already applied|invalid field|please correct|required field is missing|unable to submit|error processing your application",
    re.IGNORECASE,
)

LEVER_SAFE_HIDDEN = {
    "selectedLocation",
    "accountId",
    "linkedInData",
    "origin",
    "referer",
    "timezone",
    "socialReferralKey",
    "socialSource",
    "resumeStorageId",
    "h-captcha-response",
    "source",
    "card",
    "resume",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
    "ref",
    "lever-source",
    "consent",
}
ASSET_HOSTS: dict[str, set[str]] = {
    "greenhouse": {"job-boards.cdn.greenhouse.io", "boards.cdn.greenhouse.io"},
    "ashby": {"cdn.ashbyprd.com"},
    "lever": {"cdn.lever.co"},
    "smartrecruiters": {"c.smartrecruiters.com", "static.smartrecruiters.com"},
    "personio": {"assets.cdn.personio.de", "assets.cdn.personio.com"},
    "pinpoint": {"cdn.pinpointhq.com", "assets.pinpointhq.com"},
    "workable": {"dcvxs6ggqztsa.cloudfront.net"},
    "teamtailor": {"assets-aws.teamtailor-cdn.com", "fonts.teamtailor-cdn.com"},
}
GREENHOUSE_API_HOSTS = {
    "boards-api.greenhouse.io",
    "job-boards-api.greenhouse.io",
    "job-boards-api.eu.greenhouse.io",
    "boards-api.eu.greenhouse.io",
    "job-boards.greenhouse.io",
    "job-boards.eu.greenhouse.io",
    "job-boards.anz.greenhouse.io",
    "boards.greenhouse.io",
    "boards.eu.greenhouse.io",
    "boards.anz.greenhouse.io",
}
PINPOINT_SAFE_HIDDEN = re.compile(
    r"^(?:application_form\[linkedin_url\]|application_form\[equality_monitoring_options\]\[\]|application_form\[application\]\[(?:uuid|phone_iso2|country)\]|application_form\[application\]\[answers_attributes\]\[\d+\]\[(?:title|additional_information|question_type|question_id)\]|application\[process_information\])$"
)
CONFIRM = {
    "lever": r"application submitted!?|thanks for applying!?",
    "greenhouse": r"thank you for applying!?|your application has been received[.!]?",
    "ashby": r"application submitted!?|thank you for applying!?",
    "smartrecruiters": r"thank you for your application!?|your application has been sent[.!]?",
    "personio": r"thank you for your application!?|your application has been submitted[.!]?",
}


EMAIL_PROMPT = re.compile(
    r"(?:check|verify|confirm) (?:your )?e-?mail|(?:verification|security|one.time) code|code (?:was )?sent to",
    re.IGNORECASE,
)
CODE_FIELD = 'input[autocomplete=one-time-code],input[name*="verification_code" i],input[name*="security_code" i],input[name=otp i]'
GENERIC_CONFIRM = r"(?:thank you for applying|your application has been (?:submitted|received)|application submitted)[.!]?"


async def email_prompt(page):
    if await page.locator(CODE_FIELD).count():
        return True
    return bool(
        EMAIL_PROMPT.search(await page.locator("body").inner_text())
        and await page.locator("input:not([type=hidden]):visible").count()
    )


async def combo_options(page, elem):
    """Only a single, complete ARIA list with distinct static options is supported."""
    # Server-rendered controls can appear before React attaches its listeners.
    # Reopen only while closed. Never choose an option by position or guess a menu.
    list_id = None
    try:
        await elem.scroll_into_view_if_needed(timeout=1500)
    except BrowserError:
        pass
    ready = elem.locator(
        'xpath=self::*[@aria-expanded="true" and (@aria-controls or @aria-owns)]'
    )
    for delay in (150, 350, 700, 1200, 1900, 2600, 3200):
        if await elem.get_attribute("aria-expanded") != "true":
            await elem.click()
        if await elem.get_attribute("aria-expanded") != "true":
            ctrl = elem.locator(
                'xpath=ancestor::div[contains(@class,"select__control")][1]'
            )
            if await ctrl.count():
                try:
                    ind = ctrl.first.locator(".select__dropdown-indicator")
                    if await ind.count():
                        await ind.first.click(timeout=500)
                    else:
                        await ctrl.first.click(timeout=500)
                except BrowserError:
                    pass
        if await elem.get_attribute("aria-expanded") != "true":
            await elem.press("ArrowDown")
        try:
            await ready.wait_for(state="attached", timeout=delay)
        except BrowserTimeout:
            pass
        if await elem.get_attribute("aria-expanded") == "true":
            list_id = await elem.get_attribute(
                "aria-controls"
            ) or await elem.get_attribute("aria-owns")
            if list_id:
                break
    if list_id and re.fullmatch(r"[\w:\[\]-]+", list_id):
        menu = page.locator(f'[id="{list_id}"][role=listbox]:visible')
    else:
        # Fallback only if exactly one visible listbox exists in the whole DOM while expanded
        if await elem.get_attribute("aria-expanded") != "true":
            raise Manual("Cannot identify the list of choices.")
        menu = page.locator('[role=listbox]:visible')
    try:
        await menu.first.wait_for(state="visible", timeout=1600)
    except BrowserTimeout as exc:
        raise Manual("No visible list of choices appeared.") from exc
    if (
        await menu.count() != 1
        or await menu.get_attribute("aria-multiselectable") == "true"
    ):
        raise Manual("This list needs manual review.")
    options = menu.locator("[role=option]:visible:not([aria-disabled=true])")
    if not await options.count():
        try:
            await options.first.wait_for(state="visible", timeout=1600)
        except BrowserError as exc:
            raise Manual(
                "No selectable choices appeared. Review the list manually."
            ) from exc
    labels = [label.strip() for label in await options.all_inner_texts()]
    if (
        not labels
        or len(labels) > 300
        or len(set(labels)) != len(labels)
        or any(not x or len(x) > 500 for x in labels)
    ):
        raise Manual("Incomplete or ambiguous list of choices.")
    return labels, options


async def blocked(page):
    return await page.locator(CHALLENGE).count() or BLOCKED.search(
        await page.locator("body").inner_text(timeout=4000)
    )


async def employer_blocked(page):
    return bool(
        EMPLOYER_BLOCKED.search(await page.locator("body").inner_text(timeout=4000))
    )


def submit_buttons(page):
    return page.get_by_role(
        "button",
        name=re.compile(
            r"^(submit( (my |your )?application)?|send application|apply now)$",
            re.IGNORECASE,
        ),
    )


async def wait_for_form(page, timeout, provider=""):
    """Wait for visible controls or a verification prompt, even on a busy network."""
    if provider == "personio":
        try:
            trigger = page.locator(
                'a[href*="#apply"], button:has-text("Apply for this job"), button:has-text("Auf diese Stelle bewerben")'
            ).first
            if await trigger.count() and await trigger.is_visible():
                await trigger.click(timeout=2000)
        except BrowserError:
            pass
    ready = (
        submit_buttons(page)
        .or_(page.locator(CHALLENGE + "," + CODE_FIELD))
        .or_(page.get_by_text(BLOCKED))
    )
    try:
        await ready.first.wait_for(state="attached", timeout=timeout)
    except BrowserTimeout:
        raise Manual(
            "No supported application form appeared. Check the employer site."
        ) from None
    try:
        await page.wait_for_load_state("load", timeout=min(timeout, 8000))
    except BrowserTimeout:
        pass


async def disclosure(form):
    # Exclude mutable widget text, aria-live counters, and Ashby's resume dropzone,
    # while binding terms, links, legends and prose.
    context = await form.evaluate("""e=>{
      const root=e.cloneNode(true);
      root.querySelectorAll('input[type=file]').forEach(f=>{
        const drop=f.closest('.ashby-application-form-autofill-input-container,[class*="upload"],[class*="dropzone"],[class*="FileInput"]');
        if(drop && drop !== root) drop.remove();
        else if(!f.name && !f.id){
          const wrap=f.closest('div,section');
          if(wrap && wrap !== root && (wrap.innerText||'').toLowerCase().includes('autofill')) wrap.remove();
        }
      });
      root.querySelectorAll('input,textarea,select,button,[role=listbox],[role=status],[aria-live],.iti__a11y-text,.select__control,.select__menu,.file-upload,.ashby-application-form-input-file').forEach(x=>x.remove());
      const text=root.textContent.trim(), links=Array.from(root.querySelectorAll('a')).map(a=>a.getAttribute('href'));
      root.querySelectorAll('label,legend,script,style').forEach(el=>el.remove());
      return [text,links,root.textContent.trim()];
    }""")
    notice = " ".join(context[2].split())
    if not context[1] and re.fullmatch(r"(?:\d+\s*results?\s*found\s*)?(?:No results found)?|Education", notice, re.IGNORECASE):
        notice = ""
    if context[1]:
        notice += " Review the linked terms on the employer form."
    if len(notice) > 16000:
        raise Manual("Review the full disclosures on the employer site.")
    return dispatch.digest(context), notice.strip()


async def inspect(page, job):
    if await email_prompt(page):
        raise Manual("Complete email verification directly on the employer site.")
    if await employer_blocked(page):
        raise Manual(
            "Employer explicitly rejected automated access (access block). Complete via Browser-Assisted extension."
        )
    if await blocked(page):
        if await page.locator("input[type=password]").count():
            raise Manual("Sign-in required. Continue on the employer site.")
        raise Manual(
            "Interactive human verification required. Continue via Browser-Assisted extension or on the employer site."
        )
    buttons = submit_buttons(page)
    if await buttons.count() != 1:
        raise Manual("No single submit action. Open the employer form to continue.")
    button = buttons.first
    form = button.locator("xpath=ancestor::form[1]")
    is_formless_spa = False
    if await form.count() == 0:
        # React ATS portals such as Ashby render application fields inside a container without <form>.
        form = button.locator(
            "xpath=ancestor::*[self::main or @role='main' or (.//input[@type='file'] and .//input[@type='email'])][1]"
        )
        if await form.count() == 1:
            is_formless_spa = True
    if await form.count() != 1 or await form.locator(
        "[role=combobox]:not(select,input),[contenteditable=true],[role=switch]"
    ).count():
        raise Manual("Custom or multi-step controls need manual review.")
    bad_iframes = await form.locator("iframe").evaluate_all("""frames => frames.filter(f => {
        const src = (f.getAttribute('src') || '').toLowerCase();
        if (!src || src === 'about:blank' || src.startsWith('https://content.googleapis.com/')) return false;
        if (src.includes('recaptcha') && src.includes('size=invisible')) return false;
        if (f.getAttribute('aria-hidden') === 'true') return false;
        const r = f.getBoundingClientRect();
        return r.width > 10 && r.height > 10;
    }).length""")
    if bad_iframes:
        raise Manual("Custom or multi-step controls need manual review.")
    if is_formless_spa:
        endpoint = urlsplit(page.url)._replace(fragment="").geturl()
    else:
        endpoint = await button.evaluate(
            """(b, provider) => {
            const form = b.form;
            if (!form) return null;
            const action = new URL(b.hasAttribute('formaction') ? b.formAction : form.action);
            const method=(b.getAttribute('formmethod') || form.method).toLowerCase();
            const base=(provider === "pinpoint" ? location.href.replace(/[/]applications[/]new[/]?$/, "") : location.href).replace(/[/]$/, "");
            const same = action.href === location.href;
            const ajax = provider === "greenhouse" && form.id === "application-form" && method === "get" && same;
            const ghApi = provider === "greenhouse" && /^https:\\/\\/(?:boards|job-boards)(?:-api)?(?:\\.(?:eu|anz))?\\.greenhouse\\.io\\//.test(action.href);
            const allowed = same || [base+"/apply",base+"/applications"].includes(action.href) || ghApi;
            if (allowed && (method === "post" || ajax) && !form.target && !b.formTarget
                && Array.from(form.elements).every(el => form.contains(el))) return action.href;
            return null;
        }""",
            job["ats_provider"],
        )
    if not endpoint:
        raise Manual("This form needs a different submission method or destination.")
    inputs = "input:not([type=hidden]):not([type=submit]):not([type=button])"
    selects = "select"
    if job["ats_provider"] == "greenhouse":
        # The phone menu has an unnamed search field. React Select renders
        # a separate unnamed validity sentinel beside the actual control.
        inputs += (
            ":not(.iti__search-input[type=search]:not([name]))"
            ':not(.select-shell > input[required][aria-hidden=true][tabindex="-1"]:not([name]):not([id]))'
        )
    elif job["ats_provider"] == "ashby":
        # Ashby renders an unnamed "Autofill from resume" dropzone before _systemfield_resume.
        inputs += ":not(input[type=file]:not([name]):not([id]))"
    elif job["ats_provider"] == "pinpoint":
        # Pinpoint pairs React-Select inputs and responsive mirror <select>s with hidden inputs.
        inputs += (
            ':not([id^="application_form_equality_monitoring_"]:not([name]):not([required]))'
            ':not(.react-select__input:not([name]):not([required]))'
            ':not(.css-1hac4vs-dummyInput:not([name]):not([required]))'
        )
        selects += ':not(.hide-at-sm-block:not([name]):not([required]))'
    controls = form.locator(
        f"{inputs},textarea:not(.g-recaptcha-response):not([name=\"g-recaptcha-response\"]):not([name=\"h-captcha-response\"]),{selects}"
    )
    extra_hidden = await form.locator(
        "input[type=hidden][name]:not([name=csrf_token]):not([name=authenticity_token]):not([name=_token])"
    ).evaluate_all("els => els.map(e => [e.name, e.value])")
    hidden_defaults = {}
    if extra_hidden:
        prov = job["ats_provider"]
        allowed_hidden = False
        if prov == "lever":
            allowed_hidden = all(
                name in LEVER_SAFE_HIDDEN and (name != "h-captcha-response" or val == "")
                for name, val in extra_hidden
            )
        elif prov == "pinpoint":
            allowed_hidden = all(
                bool(PINPOINT_SAFE_HIDDEN.match(name)) for name, _val in extra_hidden
            )
        if not allowed_hidden:
            raise Manual("This form has unreviewed hidden fields.")
        for name, val in extra_hidden:
            hidden_defaults.setdefault(name, []).append(val)
    if job["ats_provider"] not in ("greenhouse", "ashby") and await controls.evaluate_all(
        "els=>els.some(e=>!e.name)"
    ):
        raise Manual("This form has unbound fields.")
    raw = await controls.evaluate_all("""els => els.map(e => {
        const esc = s => (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(s) : s.replace(/[^\\w-]/g, '\\\\$&');
        const labelEl = e.labels?.[0] || (e.name ? document.querySelector(`label[for="${esc(e.name)}"]`) : null);
        const rawLabel = (e.getAttribute('aria-labelledby')||'').split(/ +/).map(id=>document.getElementById(id)?.innerText||'').join(' ').trim() || e.getAttribute('aria-label') || ((label)=>{if(!label)return '';
          const copy=label.cloneNode(true);
          copy.querySelectorAll('select,input,button,textarea,[role=listbox]').forEach(x=>x.remove());
          return copy.textContent;})(labelEl) || '';
        const yesNoGroup = e.type === 'checkbox' ? e.closest('.ashby-application-form-input-yesno') : null;
        return {
        label: rawLabel.trim(),
        constraints:['min','max','step','minlength','maxlength','pattern','autocomplete'].map(k=>e.getAttribute(k)),
        autocompleteMode:e.getAttribute("aria-autocomplete"),
        choice:e.type==='radio' || e.type==='checkbox' ? e.value : '',
        values:e.options ? Array.from(e.options).map(x => x.value) : [],
        name:e.name || e.id, type:e.matches('input[role=combobox]')?'combobox':e.type, required:e.required || e.getAttribute('aria-required')==='true'
            || /[*]/.test(labelEl?.innerText || '') || /_required/.test((labelEl?.className || '').toString()),
        disabled:e.disabled || e.readOnly || e.multiple,
        ashby_yesno: Boolean(yesNoGroup && yesNoGroup.offsetParent !== null),
        group:e.closest('fieldset')?.querySelector('legend')?.innerText.trim() || '',
        options:e.options ? Array.from(e.options).filter(x=>!x.disabled && x.value).map(x=>x.label) : []
    };})""")
    if not raw or len(raw) > 80:
        raise Manual("Unsupported form length.")
    fields = []
    candidate = contact(job)
    for i, field in enumerate(raw):
        kind = field["type"]
        if (
            job["ats_provider"] == "greenhouse"
            and kind == "file"
            and field["label"] == "Attach"
            and field["name"] in {"resume", "cover_letter"}
        ):
            field["label"] = "Resume" if field["name"] == "resume" else "Cover letter"
        field["label"] = ADAPTERS[job["ats_provider"]].normalize(field["label"])
        label = field["label"]
        if (
            not label
            or not field["name"]
            or field["disabled"]
            or len(label) > 600
            or (
                kind != "file"
                and not field.get("ashby_yesno")
                and not await controls.nth(i).is_visible()
            )
        ):
            raise Manual(
                "An unlabeled, hidden or disabled control needs manual review."
            )
        if re.search(
            r"\b(?:otp|passcode|password|security code|verification code|one.time code)\b",
            label,
            re.IGNORECASE,
        ):
            raise Manual("Complete verification directly on the employer site.")
        field["indices"] = [i]
        field["value"] = ""
        if (
            kind == "combobox"
            and job["ats_provider"] == "greenhouse"
            and field["name"] == "candidate-location"
            and re.fullmatch(r"Location \(City\)\s*\*?", label, re.IGNORECASE)
        ):
            # This list is empty until a city is typed. Never disclose a
            # location while inspecting. Search only after explicit review.
            field["type"] = "city"
        elif (
            kind == "combobox"
            and job["ats_provider"] == "greenhouse"
            and field["autocompleteMode"] == "list"
            and not field["name"].endswith("[]")
            and re.fullmatch(
                r"(?:school|university|college)(?: name)?[ *:]*", label, re.IGNORECASE
            )
        ):
            # Empty until typed. This is a draft string, never a guessed option.
            # Only DOM-local search is supported after a separate approval.
            field["type"] = "search_single"
        elif kind == "combobox":
            if field["name"].endswith("[]"):
                raise Manual("This multiple-choice control needs manual review.")
            elem = controls.nth(i)
            try:
                field["options"], _ = await combo_options(page, elem)
            except Manual as exc:
                category = "dropdown"
                if re.fullmatch(r"Country\s*\*?", label, re.IGNORECASE):
                    category = "country"
                elif re.match(
                    r"Location\b|Current (city|location)\b", label, re.IGNORECASE
                ):
                    category = "location"
                raise Manual(f"Field {i + 1} ({category}): {exc}") from exc
            await elem.press("Escape")
            await elem.blur()
        elif kind == "radio":
            if not field["group"] or not field["name"]:
                raise Manual("Ambiguous radio group.")
            group = next(
                (
                    f
                    for f in fields
                    if f["type"] == "radio" and f["name"] == field["name"]
                ),
                None,
            )
            if group:
                if group["group"] != field["group"] or label in group["options"]:
                    raise Manual("Ambiguous choices.")
                group["values"].append(field["choice"])
                group["options"].append(label)
                group["indices"].append(i)
                group["required"] |= field["required"]
                continue
            field.update(
                label=field["group"], options=[label], values=[field["choice"]]
            )
        elif kind == "checkbox":
            field["options"] = ["Yes", "No"]
        elif kind == "file":
            if not field["required"] and re.fullmatch(
                r"cover letter[ :]*", label, re.IGNORECASE
            ):
                field["type"] = "omit-file"
            elif not re.fullmatch(
                r"(?:upload (?:your )?|attach )?(?:resume|résumé|cv|resume\s*/\s*cv|résumé\s*/\s*cv)[ *:]*",
                label,
                re.IGNORECASE,
            ):
                raise Manual("An additional document is required.")
            else:
                field["value"] = job["version_name"]
        elif kind in (
            "text",
            "tel",
            "email",
            "url",
            "textarea",
            "number",
            "date",
            "select-one",
        ):
            field["value"] = verified_contact_answer(label, candidate, field_type=kind)
            if kind == "select-one" and (
                not field["options"]
                or len(set(field["options"])) != len(field["options"])
            ):
                raise Manual("Ambiguous select choices.")
        else:
            raise Manual("Unsupported input type. Complete this form yourself.")
        fields.append(field)
    by_name = {}
    for field in fields:
        by_name.setdefault(field["name"], []).append(field)
    for peers in by_name.values():
        if len(peers) < 2:
            continue
        if (
            any(
                f["type"] != "checkbox" or not f["group"] or not f["choice"]
                for f in peers
            )
            or len({f["group"] for f in peers}) != 1
            or len({f["label"] for f in peers}) != len(peers)
            or len({f["choice"] for f in peers}) != len(peers)
        ):
            raise Manual("Duplicate form field names require manual review.")
        for field in peers:
            field["checkbox_group"] = True
            field["label"] = field["group"] + " — " + field["label"]
    if sum(f["type"] == "file" for f in fields) != 1 or not any(
        f["type"] == "email" or "email" in f["label"].lower() for f in fields
    ):
        raise Manual("Could not identify a complete application with email and resume.")
    fields[0]["endpoint"] = endpoint
    if hidden_defaults:
        fields[0]["hidden_defaults"] = hidden_defaults
    fields[0]["disclosure"], fields[0]["notice"] = await disclosure(form)
    if len(fields[0]["notice"]) > 4000:
        fields[0]["extended_notice"] = True
    return fields, controls, button


def _structural_fields(field_list):
    keys = (
        "label", "constraints", "autocompleteMode", "choice", "values",
        "name", "type", "required", "disabled", "group", "options",
        "indices", "checkbox_group", "endpoint", "hidden_defaults",
        "disclosure", "notice", "extended_notice",
    )
    out = []
    for f in field_list:
        item = {k: f.get(k) for k in keys if k in f}
        c = item.get("constraints")
        if isinstance(c, list) and len(c) >= 7 and c[6] in (None, "", "off", "on"):
            c = list(c)
            c[6] = None
            item["constraints"] = c
        out.append(item)
    return out


async def fill_and_check(page, job, task, *, on_start_filling=None):
    fields, controls, button = await inspect(page, job)
    if _structural_fields(fields) != _structural_fields(json.loads(task["form"])["fields"]):
        raise Manual("Form changed since review.")
    answers = json.loads(task["answers"])
    pass_a = pass_a_expected_values(job, fields, answers, authorized=True)
    if not pass_a.passed:
        raise Manual(pass_a.errors[0])
    from src.storage.object_store import materialize_object

    try:
        with materialize_object(
            local_path=job["file_path"],
            object_key=job.get("object_key", ""),
            expected_sha256=job["file_hash"],
        ) as resume_file:
            contents = resume_file.read_bytes()
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise Manual("Resume contents changed or missing.") from exc
    if on_start_filling is not None:
        on_start_filling()
    for field, value in zip(fields, answers, strict=True):
        elem = controls.nth(field["indices"][0])
        kind = field["type"]
        if not ADAPTERS[job["ats_provider"]].fill(field):
            raise Manual("Unsupported widget.")
        if kind == "omit-file":
            continue
        if kind in ("city", "search_single"):
            if value:
                if kind == "city" and not valid_city(value):
                    raise Manual("Review a full city and country before sending.")
                await elem.fill(value)
                choices, options = await combo_options(page, elem)
                if value not in choices:
                    raise Manual(
                        "No exact match. Select the option on the employer site."
                    )
                await options.nth(choices.index(value)).click()
        elif kind == "combobox":
            if value:
                choices, options = await combo_options(page, elem)
                if choices != field["options"]:
                    raise Manual("List of options changed.")
                await options.nth(choices.index(value)).click()
        elif kind == "file":
            await elem.set_input_files(
                {
                    "name": value,
                    "mimeType": mimetypes.guess_type(value)[0]
                    or "application/octet-stream",
                    "buffer": contents,
                }
            )
        elif kind == "radio":
            if value:
                await controls.nth(
                    field["indices"][field["options"].index(value)]
                ).check()
        elif kind == "checkbox":
            if field.get("ashby_yesno"):
                opt = "yes" if value == "Yes" else "no"
                btn = elem.locator(
                    f'xpath=ancestor::*[contains(@class,"ashby-application-form-input-yesno")][1]//button[@data-option="{opt}"]'
                )
                await btn.click()
            else:
                await elem.set_checked(value == "Yes")
        elif kind == "select-one":
            if value:
                await elem.select_option(label=value)
        else:
            await elem.fill(value)
    # Wait for two consecutive rendered frames without a DOM mutation.
    await page.evaluate("""async () => {
      let quiet=0; const observer=new MutationObserver(()=>{quiet=0});
      observer.observe(document.body,{childList:true,subtree:true,attributes:true});
      try { for(let i=0;i<12 && quiet<2;i++) {
          await new Promise(r=>requestAnimationFrame(r)); quiet++;
      } } finally {observer.disconnect()}
    }""")
    form_changed = _structural_fields((await inspect(page, job))[0]) != _structural_fields(fields)
    if form_changed:
        raise Manual("Additional questions appeared. Review the updated form.")
    expected = {}
    readback_values = []
    validity_ok = []
    file_ok = True
    for position, (f, value) in enumerate(zip(fields, answers, strict=True), start=1):
        elem = controls.nth(f["indices"][0])
        kind = f["type"]
        actual_val = value
        if kind == "omit-file":
            actual_val = "" if await elem.evaluate("e=>!e.files.length") else "__attached__"
            ok = actual_val == "" and not value
        elif kind in ("combobox", "city", "search_single"):
            current = await elem.evaluate("""e => {
                const label=e.closest('.select__control')?.querySelector('.select__single-value');
                return label ? label.innerText.trim() : e.value;
            }""")
            actual_val = current
            ok = current == value
            if (
                not ok
                and value
                and kind == "combobox"
                and job["ats_provider"] == "greenhouse"
            ):
                # Phone widgets may render only a flag and calling code when
                # closed. Require the full reviewed option in the live menu.
                choices, options = await combo_options(page, elem)
                selected = await options.evaluate_all(
                    "els => els.filter(e=>e.getAttribute('aria-selected')==='true').map(e=>e.innerText.trim())"
                )
                await elem.press("Escape")
                await elem.blur()
                ok = choices == f["options"] and selected == [value]
                if ok:
                    actual_val = value
            ok = ok and await elem.get_attribute("aria-expanded") != "true"
        elif kind == "file":
            ok = await elem.evaluate(
                """async (e,[name,digest]) => {
                    if (e.files.length!==1 || e.files[0].name!==name) return false;
                    const bytes = await e.files[0].arrayBuffer();
                    const hash = await crypto.subtle.digest("SHA-256",bytes);
                    return Array.from(new Uint8Array(hash), x=>x.toString(16).padStart(2,"0")).join("")===digest;
                }""",
                [value, job["file_hash"]],
            )
            file_ok = file_ok and ok
        elif kind == "radio":
            ok = all(
                [
                    await controls.nth(index).is_checked() == (value == option)
                    for index, option in zip(f["indices"], f["options"], strict=True)
                ]
            )
            actual_val = value if ok else "__mismatch__"
        elif kind == "checkbox":
            checked = await elem.is_checked()
            if f.get("ashby_yesno"):
                yn_group = elem.locator(
                    'xpath=ancestor::*[contains(@class,"ashby-application-form-input-yesno")][1]'
                )
                yes_pressed = await yn_group.locator('button[data-option="yes"]').get_attribute("aria-pressed") == "true"
                no_pressed = await yn_group.locator('button[data-option="no"]').get_attribute("aria-pressed") == "true"
                if checked and yes_pressed:
                    actual_val = "Yes"
                elif not checked and no_pressed:
                    actual_val = "No"
                else:
                    actual_val = ""
                ok = actual_val == value
            else:
                actual_val = "Yes" if checked else ("No" if value == "No" else "")
                ok = checked == (value == "Yes")
        elif kind == "select-one":
            actual_val = await elem.evaluate("e=>e.value ? e.selectedOptions[0].label : ''")
            ok = actual_val == value
        elif kind == "tel":
            rendered = await elem.input_value()
            # Accept presentation separators only. Never drop digits, change
            # the international prefix, or allow extensions and dial commands.
            ok = rendered == value or (
                bool(re.fullmatch(r"\+?[(]?[0-9][0-9 ().-]*", value))
                and bool(re.fullmatch(r"\+?[(]?[0-9][0-9 ().-]*", rendered))
                and re.sub(r"[ ().-]", "", rendered) == re.sub(r"[ ().-]", "", value)
            )
            actual_val = rendered
            value = rendered
        else:
            actual_val = await elem.input_value()
            ok = actual_val == value
        field_valid = bool(
            await elem.evaluate(
                "e=>e.validity.valid && e.getAttribute('aria-invalid')!=='true'"
            )
        )
        readback_values.append(actual_val)
        validity_ok.append(field_valid)
        field_id = f"Field {position} ({kind})"
        if not ok:
            raise Manual(f"{field_id} did not match the reviewed answer.")
        if not field_valid:
            raise Manual(f"{field_id} failed employer validation.")
        if f["required"] and (not value or (kind == "checkbox" and not f.get("ashby_yesno") and value != "Yes")):
            raise Manual(f"{field_id} requires an answer.")
        name = f["name"]
        if kind == "file":
            expected[name] = (value, job["file_hash"])
        elif kind == "omit-file":
            expected[name] = ("", hashlib.sha256(b"").hexdigest())
        elif kind == "checkbox":
            if value == "Yes":
                if f.get("checkbox_group"):
                    expected.setdefault(name, []).append(f["choice"])
                else:
                    expected[name] = f["choice"]
        elif kind == "radio":
            if value:
                expected[name] = f["values"][f["options"].index(value)]
        elif kind == "select-one":
            expected[name] = await elem.input_value()
        else:
            expected[name] = value.replace("\r\n", "\n")
    hidden_defaults = fields[0].get("hidden_defaults") or {}
    for h_name, h_vals in hidden_defaults.items():
        norm_vals = [v.replace("\r\n", "\n") for v in h_vals]
        if h_name in expected:
            cur = expected[h_name]
            expected[h_name] = [*norm_vals, *(cur if isinstance(cur, list) else [cur])]
        else:
            expected[h_name] = norm_vals[0] if len(norm_vals) == 1 else norm_vals
    try:
        ADAPTERS[job["ats_provider"]].validate({**job, "apply_url": page.url})
    except ValueError as exc:
        raise Manual(str(exc)) from exc
    expected_target = urlsplit(ADAPTERS[job["ats_provider"]].inspect_url(job["apply_url"]))._replace(fragment="").geturl()
    pass_b = pass_b_actual_browser_values(
        fields=fields,
        answers=answers,
        readback_values=readback_values,
        validity_ok=validity_ok,
        file_ok=file_ok,
        current_url=page.url,
        expected_url=expected_target,
        form_changed=form_changed,
    )
    if not pass_b.passed:
        raise Manual(pass_b.errors[0])
    if not await button.is_enabled() or not await button.evaluate(
        "b => !b.form || b.form.checkValidity()"
    ):
        raise Manual("Employer validation did not pass.")
    return button, expected


def matches_s3_resume_upload(content_type, body, expected_hash):
    """Allow only presigned S3 multipart uploads carrying the exact reviewed resume SHA-256."""
    if (
        not body
        or not expected_hash
        or len(body) > 20 * 1024 * 1024
        or not re.fullmatch(
            r"multipart/form-data; *boundary=[a-zA-Z0-9_-]{1,100}", content_type
        )
    ):
        return False
    try:
        message = BytesParser(policy=policy.strict).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body
        )
    except (UnicodeEncodeError, MessageError, ValueError):
        return False
    saw_resume = False
    for part in message.iter_parts():
        if part.is_multipart() or part.get_content_disposition() != "form-data":
            return False
        name = (part.get_param("name", header="content-disposition") or "").strip()
        filename = part.get_filename()
        low = name.casefold()
        if filename is not None or low == "file":
            payload = part.get_payload(decode=True) or b""
            if hashlib.sha256(payload).hexdigest() != expected_hash:
                return False
            saw_resume = True
        elif not (
            low in {"key", "policy", "acl", "bucket", "signature", "content-type", "success_action_status", "awsaccesskeyid", "cache-control", "content-disposition"}
            or low.startswith(("x-amz-", "x-ignore-"))
        ):
            return False
    return saw_resume


def matches_json_payload(body, expected, candidate_email=""):
    """Verify JSON/GraphQL application payloads contain reviewed values and no unexpected tampering."""
    if not body or len(body) > 20 * 1024 * 1024 or not expected:
        return False
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return False
    if not isinstance(parsed, dict):
        return False
    blob = json.dumps(parsed, ensure_ascii=False).casefold()
    email = (candidate_email or "").strip().casefold()
    if email and email not in blob:
        return False
    for key, val in expected.items():
        if isinstance(val, tuple):
            fname = str(val[0] or "").strip().casefold()
            if fname and fname not in blob and "resume" not in blob:
                return False
        elif isinstance(val, str) and val.strip() and "@" in val and val.strip().casefold() not in blob:
            return False
    return True


def matches_payload(content_type, body, expected):
    """Check the actual multipart upload before releasing the one authorized POST."""
    if (
        not body
        or len(body) > 20 * 1024 * 1024
        or not expected
        or not re.fullmatch(
            r"multipart/form-data; *boundary=[a-zA-Z0-9_-]{1,100}", content_type
        )
    ):
        return False
    try:
        message = BytesParser(policy=policy.strict).parsebytes(
            b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body
        )
        actual = {}
        for part in message.iter_parts():
            if (
                part.is_multipart()
                or part.get_content_disposition() != "form-data"
                or len(part.get_all("Content-Disposition", [])) != 1
                or part.get("Content-Transfer-Encoding")
            ):
                return False
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            if not name or (
                name in actual and not isinstance(expected.get(name), list)
            ):
                return False
            if (
                name in {"csrf_token", "authenticity_token", "_token"}
                and name not in expected
                and filename is None
            ):
                continue
            if name not in expected:
                return False
            payload = part.get_payload(decode=True)
            value = (
                payload.decode("utf-8").replace("\r\n", "\n")
                if filename is None
                else (filename, hashlib.sha256(payload).hexdigest())
            )
            if isinstance(expected[name], list):
                actual.setdefault(name, []).append(value)
            else:
                actual[name] = value
        return actual == expected
    except (MessageError, TypeError, ValueError, LookupError):
        return False


async def screenshot(page, uid):
    folder = proof_dir(uid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = uuid.uuid4().hex + ".png"
    folder.chmod(0o700)
    data = await page.screenshot(
        full_page=True,
        timeout=8000,
        mask=[
            page.locator(
                "input,textarea,select,[contenteditable],[role=combobox],[role=listbox],.file-upload"
            )
        ],
    )
    with (folder / name).open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
    try:
        from src.storage.object_store import get_object_store

        get_object_store().put_bytes(f"proofs/{uid}/{name}", data, content_type="image/png")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to mirror proof to object storage (%s)", type(exc).__name__)
    return name


async def verify_application(page, job, task, verification, since):
    """Allow one separate code-only form on the approved Greenhouse job."""
    if job["ats_provider"] != "greenhouse" or await blocked(page):
        return False
    target = job["apply_url"]
    base = target.split("?")[0].rstrip("/")
    allowed = {base + "/verify", base + "/verification"}
    if page.url not in allowed | {target}:
        return False
    field = page.locator(CODE_FIELD).filter(visible=True)
    if await field.count() != 1:
        return False
    form = field.locator("xpath=ancestor::form[1]")
    if await form.count() != 1:
        return False
    text = await page.locator("body").inner_text()
    if not re.search(
        r"\b(?:security|verification) code\b", text, re.IGNORECASE
    ) or re.search(
        r"\b(?:sign[ -]?in|log[ -]?in|password|account recovery)\b", text, re.IGNORECASE
    ):
        return False
    button = form.get_by_role(
        "button",
        name=re.compile(
            r"^(?:verify|confirm|submit)(?: (?:code|application|email))?$",
            re.IGNORECASE,
        ),
    )
    if await button.count() != 1:
        return False
    action = await form.evaluate("""f => f.method==='post' && !f.target &&
        [...f.elements].every(e=>f.contains(e) && (e.matches("button:not([name]),input[type=submit]:not([name])")
        || e.matches("input[type=hidden][name=csrf_token],input[type=hidden][name=authenticity_token],input[type=hidden][name=_token]")
        || (e.tagName==="INPUT" && ["text","tel","number"].includes(e.type) && !e.disabled && !e.readOnly)))
        && f.querySelectorAll("input:not([type=hidden]):not([type=submit])").length===1 ? f.action : null""")
    name = await field.get_attribute("name")
    if action not in allowed or name not in {
        "security_code",
        "verification_code",
        "otp",
        "code",
    }:
        return False
    fields = json.loads(task["form"])["fields"]
    addresses = [
        answer.strip().casefold()
        for field_info, answer in zip(fields, json.loads(task["answers"]), strict=True)
        if field_info["type"] == "email" or field_info["name"] == "email"
    ]
    if addresses != [(job["email"] or "").strip().casefold()]:
        return False
    account = email_code.imap_account(task, job)
    if not account and os.getenv("AUTOBOT_DESKTOP_CODES") != "1":
        return False
    with email_code.pending_code(task["user_id"], task["job_key"]) as future:
        change(
            task,
            "waiting_email_code",
            "Check your Greenhouse application email. Verification expires in three minutes. Do not reapply.",
        )
        poll = (
            asyncio.create_task(email_code.watch_inbox(account, job, since, future))
            if account
            else None
        )
        try:
            code = await asyncio.wait_for(future, timeout=email_code.WAIT_SECONDS)
        finally:
            if poll:
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)
    if (
        page.url not in allowed | {target}
        or await blocked(page)
        or await form.evaluate("f=>f.action") != action
    ):
        return False
    verification.update(action=action, name=name, code=code)
    await field.fill(code)
    if await field.input_value() != code:
        return False
    await button.click(timeout=6000)
    return True


def code_payload(request, verification):
    if request.url != verification.get("action"):
        return False
    body = request.post_data_buffer
    if not body or len(body) > 16384:
        return False
    content_type = request.headers.get("content-type", "")
    expected = {verification["name"]: verification["code"]}
    if content_type.split(";")[0] == "application/x-www-form-urlencoded":
        try:
            items = parse_qsl(
                body.decode("ascii"),
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=4,
            )
        except ValueError:
            return False
        return (
            len(dict(items)) == len(items)
            and {
                k: v
                for k, v in items
                if k not in {"csrf_token", "authenticity_token", "_token"}
            }
            == expected
        )
    return matches_payload(content_type, body, expected)


async def receipt(page, job, old_text, responses, task, verification, since):
    for poll in range(31):
        if poll:
            await page.wait_for_timeout(400)
        if await email_prompt(page):
            if task["state"] == "waiting_email_code":
                continue
            if (
                task["state"] != "sending"
                or not responses
                or not 200 <= responses[0] < 400
            ):
                return ""
            if await verify_application(page, job, task, verification, since):
                continue
            if task["state"] != "sending":
                return ""
            change(
                task,
                "waiting_email",
                "Finish email verification in the employer window within 3 minutes. Do not reapply.",
            )
            if os.getenv("AUTOBOT_HEADFUL") != "1":
                return ""
            deadline = time.monotonic() + 180
            while await email_prompt(page):
                if time.monotonic() >= deadline or await blocked(page):
                    return ""
                await page.wait_for_timeout(800)
            continue
        text = await page.locator("body").inner_text(timeout=4000)
        if responses and responses[-1] == 202 and "pending" in text.lower():
            return ""
        if (
            responses
            and re.search(
                r"(?im)^(?:application rejected|your application has been rejected)[.!]?$",
                text,
            )
            and "rejected" not in old_text.lower()
            and not re.search(r"(?i)submitted|received|thank you", text)
        ):
            change(
                task, "rejected", "The employer explicitly rejected the application."
            )
            return ""
        if (
            await blocked(page)
            or ERROR.search(text)
            or await page.locator("[aria-invalid=true]:visible,.error:visible").count()
        ):
            return ""
        if (
            not responses
            or (
                task["state"] in ("waiting_email_code", "waiting_email")
                and len(responses) != 2
            )
            or not all(200 <= status < 300 for status in responses)
            or await page.locator("input[type=file]").count()
        ):
            continue
        if (
            urlsplit(page.url).scheme != "https"
            or urlsplit(page.url).netloc != urlsplit(job["apply_url"]).netloc
        ):
            return ""
        confirmation = next(
            (
                line.strip()
                for line in text.splitlines()
                if ADAPTERS[job["ats_provider"]].parse_receipt(line)
                and line.strip().lower() not in old_text.lower()
            ),
            None,
        )
        ref = re.search(
            r"(?:application|receipt|confirmation) (?:id|number|reference)[: #]+([\w-]{5,80})",
            text,
            re.IGNORECASE,
        )
        changed = urlsplit(page.url).path != urlsplit(
            job["apply_url"]
        ).path and re.search(
            r"/(thanks|thank-you|confirmation|success|submitted)/?$",
            urlsplit(page.url).path,
        )
        spa_cleared = (
            job["ats_provider"] in ("ashby", "greenhouse")
            and await page.locator("input[type=file]").count() == 0
            and await submit_buttons(page).count() == 0
        )
        if confirmation and (
            changed
            or spa_cleared
            or (ref and ref[1].casefold() not in old_text.casefold())
        ):
            return confirmation + " · " + (ref[1] if ref else urlsplit(page.url).path)
    return ""


def send_receipt(task, job, proof, screenshot_name):
    """Send only committed receipts to the account matching the reviewed contact."""
    try:
        service = EmailNotificationService()
        if not service.config.enabled:
            return
        with get_db_connection() as conn:
            row = conn.execute(
                """SELECT u.email,a.applied_at FROM applications a JOIN users u ON u.id=a.user_id
                WHERE a.user_id=? AND a.job_id=? AND a.status='submitted'
                AND a.proof_screenshot=? AND u.is_active=1""",
                (task["user_id"], task["job_key"], screenshot_name),
            ).fetchone()
        fields = json.loads(task["form"])["fields"]
        answers = json.loads(task["answers"])
        pairs = list(zip(fields, answers, strict=True))
        addresses = [
            v.strip().casefold()
            for f, v in pairs
            if f["type"] == "email" or f["name"] == "email"
        ]
        if (
            not row
            or addresses != [row["email"].strip().casefold()]
            or addresses != [(job["email"] or "").strip().casefold()]
        ):
            detail = "Receipt email skipped. Account and application emails must match."
        else:
            result = service.send_application_confirmation(
                to_email=row["email"],
                job_title=job["title"],
                company=job["company"],
                apply_url=job["apply_url"],
                submitted_at=row["applied_at"] + " UTC",
                submitted_fields={
                    "Receipt": proof,
                    **{
                        f"{i}. {f['label']}": value
                        for i, (f, value) in enumerate(pairs, 1)
                        if f["type"] != "omit-file"
                    },
                },
                proof_path=str(proof_dir(task["user_id"]) / screenshot_name),
            )
            detail = (
                "Receipt accepted by mail server."
                if result["sent"]
                else "Receipt email failed. Check SMTP settings."
            )
    except Exception as exc:  # noqa: BLE001 - external mail cannot invalidate a submission
        logger.warning("Receipt notification failed (%s)", type(exc).__name__)
        detail = "Receipt email failed. Check SMTP settings."
    with get_db_connection() as conn:
        conn.execute(
            """UPDATE application_queue SET detail=? WHERE id=? AND user_id=?
                     AND state='submitted' AND after_png=?""",
            (detail, task["id"], task["user_id"], screenshot_name),
        )


async def execute(context, task):
    with get_db_connection() as conn:
        job = validate_current(conn, task)
    uid = task["user_id"]
    url = task["target"]
    adapter = ADAPTERS[job["ats_provider"]]
    url = adapter.inspect_url(url)
    if task["state"] == "filling":
        adapter.before_send()
        dispatch.check_approval(task, job)
        if not dispatch.transport_enabled():
            raise Manual("Dispatch disabled.")
    origin = urlsplit(url).netloc
    sent = []
    verification = {}
    endpoint = None
    expected = {}
    pre_expected = {}
    refused = False
    filling = False
    blocked_writes = set()
    security_scripts = set()
    responses = []
    asset_hosts = ASSET_HOSTS.get(job["ats_provider"], set())

    async def restrict(route):
        nonlocal refused
        request = route.request
        u = urlsplit(request.url)
        if (
            asset_hosts
            and u.scheme == "https"
            and u.netloc in asset_hosts
            and request.method == "GET"
            and (
                request.resource_type in ("script", "stylesheet", "font")
                or (
                    job["ats_provider"] == "greenhouse"
                    and request.resource_type == "fetch"
                    and re.fullmatch(
                        r"/locales/[A-Za-z-]{2,12}/(?:job_post|common)\.[a-zA-Z0-9_-]{8,128}\.json",
                        u.path,
                    )
                )
                or (
                    job["ats_provider"] == "ashby"
                    and request.resource_type in ("fetch", "other")
                    and u.path.endswith(".json")
                )
            )
            and not u.query
            and not sent
            and not filling
        ):
            return await route.fallback()
        is_s3_resume_host = (
            (job["ats_provider"] == "greenhouse" and bool(re.fullmatch(r"grnhse-[a-z0-9-]+\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com", u.netloc)))
            or (job["ats_provider"] == "ashby" and bool(re.fullmatch(r"ashbyhq-[a-z0-9-]+\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com", u.netloc)))
        )
        if (
            is_s3_resume_host
            and u.scheme == "https"
            and request.method == "POST"
            and (filling or task["state"] == "sending")
            and not sent
            and page.url.rstrip("/") == url.rstrip("/")
        ):
            if matches_s3_resume_upload(
                request.headers.get("content-type", ""),
                request.post_data_buffer,
                job.get("file_hash") or "",
            ):
                return await route.fallback()
            refused = True
            return await route.abort()
        is_allowed_cross_submit = (
            task["state"] == "sending"
            and not sent
            and request.method == "POST"
            and u.scheme == "https"
            and page.url.rstrip("/") == url.rstrip("/")
            and job["ats_provider"] == "greenhouse"
            and u.netloc in GREENHOUSE_API_HOSTS
        )
        if (
            u.scheme != "https"
            or (u.netloc != origin and not is_allowed_cross_submit)
            or request.resource_type == "media"
        ):
            if (
                u.netloc.endswith(("recaptcha.net", "hcaptcha.com", "captcha-delivery.com", "arkoselabs.com"))
                or (u.netloc == "challenges.cloudflare.com" and "/turnstile/" in u.path)
                or (u.netloc in ("www.google.com", "www.gstatic.com") and "/recaptcha/" in u.path)
            ):
                security_scripts.add(u.netloc)
            if request.method == "POST":
                # Distinguish the ATS from third parties without storing
                # URLs, query strings, user-supplied hosts or form contents.
                if u.netloc.endswith(".greenhouse.io"):
                    category = "different Greenhouse host"
                    if u.netloc in {
                        "boards-api.greenhouse.io",
                        "job-boards-api.greenhouse.io",
                        "job-boards-api.eu.greenhouse.io",
                        "boards-api.eu.greenhouse.io",
                        "job-boards.greenhouse.io",
                        "api.greenhouse.io",
                    }:
                        category = u.netloc
                    media = request.headers.get("content-type", "").split(";")[0]
                    if media in {
                        "application/json",
                        "multipart/form-data",
                        "text/plain",
                    }:
                        category += f" ({media})"
                elif u.netloc.endswith((".sentry.io", ".datadoghq.com")):
                    category = "telemetry"
                elif "captcha" in u.path.lower() or u.netloc.endswith(".hcaptcha.com"):
                    category = "verification service"
                else:
                    category = "external service"
                blocked_writes.add(f"blocked {category} POST")
            return await route.abort()
        if request.method in ("GET", "HEAD"):
            if filling and not sent:
                # Even a same-origin search or autosave can disclose an answer.
                return await route.abort()
            if request.is_navigation_request() and (
                request.frame != page.main_frame
                or (not sent and request.url != url)
                or (sent and u.query and request.url != url)
            ):
                return await route.abort()
            return await route.fallback()
        is_ashby_graphql_read = False
        if (
            job["ats_provider"] == "ashby"
            and u.netloc == "jobs.ashbyhq.com"
            and u.path == "/api/non-user-graphql"
            and request.method == "POST"
            and not filling
            and not sent
        ):
            op = dict(parse_qsl(u.query)).get("op", "")
            if op in {
                "ApiJobPosting",
                "ApiOrganizationFromHostedJobsPageName",
                "ApiJobPostingWithBoard",
                "ApiJobBoardWithTeams",
            } and (request.post_data or "").lstrip().startswith("{"):
                try:
                    gql = json.loads(request.post_data)
                    if isinstance(gql, dict) and gql.get("operationName") == op and "mutation" not in (gql.get("query") or "").lower():
                        is_ashby_graphql_read = True
                except ValueError:
                    pass
        if is_ashby_graphql_read:
            return await route.fallback()
        if (
            (filling or task["state"] == "sending")
            and job["ats_provider"] == "ashby"
            and u.netloc == "jobs.ashbyhq.com"
            and u.path == "/api/non-user-graphql"
            and request.method == "POST"
            and page.url.rstrip("/") == url.rstrip("/")
        ):
            op = dict(parse_qsl(u.query)).get("op", "")
            check_map = expected or pre_expected
            if op == "ApiSetFormValue" and not sent:
                try:
                    gql = json.loads(request.post_data or "{}")
                    v = gql.get("variables") or {}
                    p_key = v.get("path")
                    if p_key in check_map and str(v.get("value") or "") == str(check_map[p_key] or ""):
                        return await route.fallback()
                except (ValueError, TypeError):
                    pass
                refused = True
                return await route.abort()
            if op == "ApiCreateFileUploadHandle" and not sent:
                try:
                    gql = json.loads(request.post_data or "{}")
                    v = gql.get("variables") or {}
                    if (
                        gql.get("operationName") == "ApiCreateFileUploadHandle"
                        and v.get("filename") == job.get("version_name")
                    ):
                        return await route.fallback()
                except (ValueError, TypeError):
                    pass
                refused = True
                return await route.abort()
            if op == "ApiSetFormValueToFile" and not sent:
                try:
                    gql = json.loads(request.post_data or "{}")
                    v = gql.get("variables") or {}
                    p_key = v.get("path")
                    exp_file = check_map.get(p_key)
                    if (
                        p_key in check_map
                        and (isinstance(exp_file, tuple) or exp_file == job.get("version_name"))
                        and v.get("fileHandle")
                    ):
                        return await route.fallback()
                except (ValueError, TypeError):
                    pass
                refused = True
                return await route.abort()
        is_spa_api_submit = (
            (job["ats_provider"] == "ashby" and u.netloc == "jobs.ashbyhq.com" and u.path.startswith("/api/non-user-graphql"))
            or (job["ats_provider"] == "greenhouse" and u.netloc in GREENHOUSE_API_HOSTS)
        )
        if (
            task["state"] == "sending"
            and not sent
            and request.method == "POST"
            and request.frame == page.main_frame
            and (request.url == endpoint or is_spa_api_submit)
            and page.url.rstrip("/") == url.rstrip("/")
        ):
            ctype = request.headers.get("content-type", "")
            payload_ok = (
                matches_payload(ctype, request.post_data_buffer, expected)
                if ctype.startswith("multipart/form-data")
                else (
                    is_spa_api_submit
                    and ctype.split(";")[0].strip().lower() == "application/json"
                    and matches_json_payload(request.post_data_buffer, expected, job.get("email") or "")
                )
            )
            if refused or not payload_ok:
                refused = True
                return await route.abort()
            try:
                dispatch.reserve(task)
            except (ValueError, OSError):
                refused = True
                return await route.abort()
            sent.append(request)
            return await route.fallback()
        if (
            task["state"] == "waiting_email_code"
            and len(sent) == 1
            and request.method == "POST"
            and request.frame == page.main_frame
            and request.url != endpoint
            and code_payload(request, verification)
        ):
            verification.pop("action")
            sent.append(request)
            return await route.fallback()
        # Unsupported prompts remain manual on the visible desktop.
        if (
            task["state"] == "waiting_email"
            and len(sent) == 1
            and request.method == "POST"
            and request.frame == page.main_frame
            and request.is_navigation_request()
            and request.url
            in {url.rstrip("/") + "/verify", url.rstrip("/") + "/verification"}
            and request.url != endpoint
            and os.getenv("AUTOBOT_HEADFUL") == "1"
        ):
            sent.append(request)
            return await route.fallback()
        if request.method == "POST":
            blocked_writes.add("unreviewed form destination")
        await route.abort()

    await context.route("**/*", restrict)
    page = await context.new_page()
    page.set_default_timeout(6000)
    page.on(
        "response", lambda r: responses.append(r.status) if r.request in sent else None
    )
    response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    if (
        task["state"] == "inspecting"
        and response
        and response.status in (502, 503, 504)
        and not response.headers.get("retry-after")
        and page.url == url
    ):
        await asyncio.sleep(0.5)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    if response and response.status == 429:
        from src.discovery.adapters.throttle import defer

        defer(url, response.headers.get("retry-after"), 60)
        raise Manual(
            "HTTP 429. Wait for the employer cooldown before inspecting again."
        )
    if response and response.status in (401, 403):
        raise Manual(
            f"Employer explicitly rejected automated access (HTTP {response.status}). Complete via Browser-Assisted extension."
        )
    if (
        not response
        or response.status >= 400
        or page.url.rstrip("/") != url.rstrip("/")
    ):
        raise Manual(
            "This link is blocked, closed or redirected. Check the employer site."
        )
    await wait_for_form(page, 15000 if asset_hosts else 6000, provider=job["ats_provider"])
    if page.url.rstrip("/") != url.rstrip("/"):
        raise Manual("The employer redirected this form.")
    if task["state"] == "inspecting":
        fields, _, _ = await inspect(page, job)
        parsed_answers = json.loads(task["answers"] or "{}")
        parsed_form = json.loads(task["form"] or "{}")
        consent = (
            parsed_answers.get("automatic")
            if isinstance(parsed_answers, dict)
            else parsed_form.get("automatic")
            if isinstance(parsed_form, dict)
            else None
        )
        with get_db_connection() as db:
            conf = dispatch.policy(db, uid)
            memory_rows = questions._memory_map(db, uid)
        profile_data = get_candidate_profile(uid) or {}
        facts_data = get_profile_facts(uid)
        pref_answers = json.loads(job.get("screening_answers") or "{}")
        resolved = resolve_form_fields(
            fields,
            uid=uid,
            profile=profile_data,
            facts=facts_data,
            memory_rows=memory_rows,
            preferences_answers=pref_answers,
            scope_fn=questions.scope,
            suggest_fn=suggest_screening_answers,
            location=job.get("location") or "",
            company=job.get("company") or "",
            country=job.get("country") or "",
            allow_groq=bool(consent),
        )
        form = json.dumps(
            {
                "fields": fields,
                "review": uuid.uuid4().hex,
                "resume": job["version_name"],
            }
        )
        per_job_rev = auto_preview(job, task["job_key"])["revision"]
        global_ok = (
            conf.get("application_mode") == "automatic"
            and bool(conf.get("authorized_at"))
            and consent == conf.get("scope_revision")
        )
        has_attest_or_sens = any(
            ATTEST_RE.search(f.get("label") or "") or SENSITIVE_RE.search(f.get("label") or "")
            for f in fields
        )
        all_supported = all(
            f["type"] in ("text", "email", "tel", "url", "textarea", "file", "select-one", "radio", "checkbox", "combobox", "city", "number", "date")
            or not f.get("required")
            for f in fields
        )
        if (
            consent
            and not fields[0].get("notice")
            and job["eligibility"] == "eligible"
            and (consent == per_job_rev or global_ok)
            and not has_attest_or_sens
            and resolved["all_resolved"]
            and all_supported
            and all((not f.get("required")) or str(f.get("value") or "") for f in fields)
        ):
            change(
                task,
                "approved",
                form=json.dumps({**json.loads(form), "automatic": consent}),
                answers=json.dumps([f["value"] for f in fields]),
            )
        else:
            change(
                task,
                "review",
                form=form,
                answers="{}",
                detail="Additional questions or changed details need your review."
                if consent
                else "",
            )
        return
    approved = json.loads(task["form"])
    if (
        approved["fields"][0].get("extended_notice")
        and approved.get("read_notice") is not True
    ):
        raise Manual("Review the full disclosure before sending.")
    if "automatic" in approved:
        with get_db_connection() as db:
            conf = dispatch.policy(db, uid)
        per_job_rev = auto_preview(job, task["job_key"])["revision"]
        global_ok = (
            conf.get("application_mode") == "automatic"
            and bool(conf.get("authorized_at"))
            and approved["automatic"] == conf.get("scope_revision")
        )
        if approved["automatic"] != per_job_rev and not global_ok:
            raise Manual("Application details changed since authorization.")
    pre_expected = {
        f["name"]: v
        for f, v in zip(approved["fields"], json.loads(task["answers"]), strict=True)
        if f.get("name")
    }
    def _start_filling():
        nonlocal filling
        filling = True

    button, expected = await fill_and_check(page, job, task, on_start_filling=_start_filling)
    filling = True
    endpoint = approved["fields"][0]["endpoint"]
    before = await screenshot(page, uid)
    old_text = await page.locator("body").inner_text()
    if await blocked(page) or page.url.rstrip("/") != url.rstrip("/"):
        raise Manual("Verification required or destination changed.")
    change(task, "sending", before_png=before)
    try:
        since = time.time()
        await button.click(timeout=6000)
        proof = (
            ""
            if refused
            else await receipt(
                page, job, old_text, responses, task, verification, since
            )
        )
    except BrowserError:
        if not refused or sent:
            raise
    if task["state"] == "rejected":
        return
    if refused and not sent:
        change(
            task,
            "manual",
            "Blocked the request because its contents did not match the reviewed application. Continue on the employer site.",
        )
        return
    if not sent and not proof:
        refused = True  # Prevent a delayed POST during evidence capture.
        after_shot = await screenshot(page, uid)
        if await employer_blocked(page):
            change(
                task,
                "manual",
                "Employer explicitly rejected automation. Complete via Browser-Assisted extension.",
                after_png=after_shot,
            )
            return
        if await blocked(page):
            change(
                task,
                "manual",
                "Interactive human verification required. Continue via Browser-Assisted extension or on the employer site.",
                after_png=after_shot,
            )
            return
        if security_scripts:
            change(
                task,
                "manual",
                f"Interactive human verification required ({', '.join(sorted(security_scripts))} prevented unattended submit). Complete via Browser-Assisted extension.",
                after_png=after_shot,
            )
            return
        body_after = await page.locator("body").inner_text(timeout=4000)
        if (
            ERROR.search(body_after)
            or await page.locator("[aria-invalid=true]:visible,.error:visible").count()
        ):
            change(
                task,
                "manual",
                "Employer form validation failed. Review required fields and formats.",
                after_png=after_shot,
            )
            return
        reason = ", ".join(sorted(blocked_writes)) or (
            "security script prevented headless submit"
            if security_scripts
            else "no outbound submission detected"
        )
        change(
            task,
            "manual",
            f"Unsupported headless submission workflow ({reason}). Complete via Browser-Assisted extension.",
            after_png=after_shot,
        )
        return
    if task["state"] in ("waiting_email", "waiting_email_code") and not proof:
        change(
            task,
            "uncertain",
            "Email verification requested. Check the employer portal and your inbox before taking further action.",
        )
        return
    if task["state"] == "waiting_email_code" and (
        await page.locator(CODE_FIELD).count()
        or "action" in verification
        or verification["code"] in await page.locator("body").inner_text()
        or verification["code"] in proof
    ):
        change(
            task, "uncertain", "Verification still visible. Check the employer portal."
        )
        return
    if proof:
        change(task, "submitted", receipt=proof, after_png="")
        after = await screenshot(page, uid)
        with get_db_connection() as db:
            db.execute(
                "update application_queue set after_png=? where user_id=? and attempt=? and state='submitted'",
                (after, uid, task["attempt"]),
            )
            db.execute(
                "update applications set proof_screenshot=? where user_id=? and job_id=? and status='submitted'",
                (after, uid, task["job_key"]),
            )
        await asyncio.to_thread(send_receipt, task, job, proof, after)
    else:
        change(
            task,
            "uncertain",
            "No verified receipt. Check with the employer before applying again.",
            after_png=await screenshot(page, uid),
        )


async def work_once(browser, *, parallel_inspection=False):
    row = claim()
    if not row:
        return False
    if (
        parallel_inspection
        and row["state"] == "inspecting"
        and os.getenv("AUTOBOT_HEADFUL") != "1"
    ):
        origin = "https://" + urlsplit(row["target"]).netloc.lower() + "/"
        other = claim(inspect_other_than=origin)
        if other:
            # Both claims are inspection-only. Wait for both contexts to close
            # before advancing to any submission or another inspection pair.
            async with asyncio.TaskGroup() as group:
                group.create_task(process_claim(browser, row))
                group.create_task(process_claim(browser, other))
            return True
    return await process_claim(browser, row)


async def process_claim(browser, row):
    task = dict(row)
    started = time.monotonic()
    task["_started"] = started
    context = None
    try:
        context = await browser.new_context(
            service_workers="block", accept_downloads=False
        )
        await execute(context, task)
    except asyncio.CancelledError:
        if task["state"] == "submitted":
            raise
        state = (
            "uncertain"
            if task.get("sent_at")
            or task["state"] in ("waiting_email", "waiting_email_code")
            else "manual"
        )
        change(
            task,
            state,
            "Worker stopped. Check the employer site before taking further action.",
        )
        raise
    except Exception as exc:  # noqa: BLE001 - never retry a possible submission
        if task["state"] == "submitted":
            logger.warning("Receipt status update failed (%s)", type(exc).__name__)
            return True
        if task.get("sent_at") or task["state"] in (
            "waiting_email",
            "waiting_email_code",
        ):
            change(
                task,
                "uncertain",
                "Submission could not be verified. Check the employer portal.",
            )
        else:
            detail = (
                str(exc)
                if isinstance(exc, (Manual, ValueError))
                else "Timeout before sending. Inspect the form again."
                if isinstance(exc, BrowserTimeout)
                else "Unable to verify the form. Continue manually."
            )
            change(task, "manual", detail)
        logger.warning(
            "Application worker stopped task %s (%s)", task["id"], type(exc).__name__
        )
    finally:
        if context:
            await context.close()
        logger.info(
            "Application task %s: %s -> %s in %.1fs",
            task["id"],
            row["state"],
            task["state"],
            time.monotonic() - started,
        )
    return True


def write_worker_heartbeat(
    worker_id: str,
    *,
    lane: str = "all",
    provider: str = "chromium",
    active_claims: int = 0,
    status: str = "running",
    detail: str = "",
) -> None:
    try:
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO worker_heartbeats(
                    worker_id, lane, provider, status, active_claims, last_seen_at, detail
                ) VALUES (?, ?, ?, ?, ?, unixepoch(), ?)
                """,
                (worker_id, lane, provider, status, active_claims, detail[:200]),
            )
    except Exception:  # noqa: BLE001
        pass


async def run_lanes(browser, *, worker_id: str | None = None):
    """Run sender, inspector, heartbeat, and continuous automatic queue replenishment lanes."""
    wid = worker_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    provider = getattr(browser, "provider_name", os.getenv("AUTOBOT_BROWSER_PROVIDER", "chromium"))
    active_claims = 0

    async def run(lane):
        nonlocal active_claims
        while browser.is_connected():
            try:
                row = claim(lane=lane)
                if row:
                    active_claims += 1
                    try:
                        await process_claim(browser, row)
                    finally:
                        active_claims = max(0, active_claims - 1)
                    continue
            except Exception as exc:
                msg = str(exc).lower()
                if "locked" in msg or "deadlock" in msg or "serialization" in msg:
                    await asyncio.sleep(0.5)
                    continue
                if isinstance(exc, ValueError) and str(exc) == "Application no longer active.":
                    continue
                raise
            await asyncio.sleep(2)

    async def heartbeat_loop():
        while browser.is_connected():
            write_worker_heartbeat(wid, lane="all", provider=provider, active_claims=active_claims, status="running")
            await asyncio.sleep(15)

    async def replenish_loop():
        while browser.is_connected():
            try:
                await asyncio.to_thread(replenish_all_automatic)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Automatic queue replenishment error (%s)", type(exc).__name__)
            await asyncio.sleep(15)

    write_worker_heartbeat(wid, lane="all", provider=provider, active_claims=0, status="running")
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run("sender"))
            for _ in range(1 if os.getenv("AUTOBOT_HEADFUL") == "1" else 2):
                tasks.create_task(run("inspector"))
            tasks.create_task(heartbeat_loop())
            tasks.create_task(replenish_loop())
    finally:
        write_worker_heartbeat(wid, lane="all", provider=provider, active_claims=0, status="stopped")


async def main():
    from src.discovery.sources.external_apis.credentials import load_secure_env

    load_secure_env()
    if not enabled():
        raise SystemExit("Enable strict authentication and reviewed apply first.")
    init_db()
    provider_name = os.getenv("AUTOBOT_BROWSER_PROVIDER", "chromium")
    attempts = 0
    while attempts < 5:
        backend = get_browser_backend(provider_name, headless=os.getenv("AUTOBOT_HEADFUL") != "1")
        try:
            async with backend.reviewed_browser() as browser:
                attempts = 0
                await run_lanes(browser)
        except Exception as exc:  # noqa: BLE001
            attempts += 1
            logger.warning("Browser session interrupted (%s); recovery attempt %d/5", type(exc).__name__, attempts)
            await asyncio.sleep(min(10, attempts * 2))
            continue
        attempts += 1
        logger.warning("Browser disconnected (%s); recovery attempt %d/5", provider_name, attempts)
        await asyncio.sleep(min(10, attempts * 2))
    raise SystemExit("Browser disconnected repeatedly. Check provider connectivity and pending applications.")


if __name__ == "__main__":
    asyncio.run(main())
