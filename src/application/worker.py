"""Run with python -m src.application.worker on a private, restricted-egress host."""

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import time
import uuid
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import Error as BrowserError

from src.application import email_code
from src.application.autofill_policy import verified_contact_answer
from src.application.reviewed import (
    auto_preview,
    change,
    claim,
    enabled,
    proof_dir,
    validate_current,
)
from src.browser.backends.chromium_backend import ChromiumBackend
from src.notifications.email_service import EmailNotificationService
from src.storage.db import get_db_connection, init_db
from src.utils.logger import logger


class Manual(Exception):
    pass


CHALLENGE = 'iframe[src*="captcha"],iframe[src*="challenges.cloudflare"],.cf-turnstile,.g-recaptcha,.h-captcha,input[type=password]'
BLOCKED = re.compile(
    r"verify (?:that )?you are human|security check|captcha|sign in to apply|access denied",
    re.IGNORECASE,
)
ERROR = re.compile(
    r"something went wrong|submission failed|already applied|invalid field|please correct|required field is missing|unable to submit",
    re.IGNORECASE,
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
    if await elem.get_attribute("aria-expanded") != "true":
        await elem.click()
    if await elem.get_attribute("aria-expanded") != "true":
        await elem.press("ArrowDown")
    list_id = await elem.get_attribute("aria-controls") or await elem.get_attribute(
        "aria-owns"
    )
    if not list_id:
        await page.wait_for_timeout(500)
        list_id = await elem.get_attribute("aria-controls") or await elem.get_attribute(
            "aria-owns"
        )
    if not list_id or not re.fullmatch(r"[\w:\[\]-]+", list_id):
        raise Manual("Cannot identify the list of choices.")
    menu = page.locator(f'[id="{list_id}"][role=listbox]:visible')
    if (
        await menu.count() != 1
        or await menu.get_attribute("aria-multiselectable") == "true"
    ):
        raise Manual("This list needs manual review.")
    options = menu.locator("[role=option]:visible:not([aria-disabled=true])")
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


async def inspect(page, job):
    if await email_prompt(page):
        raise Manual("Complete email verification directly on the employer site.")
    if await blocked(page):
        raise Manual(
            "Sign-in or human verification required. Continue on the employer site."
        )
    buttons = page.get_by_role(
        "button",
        name=re.compile(
            r"^(submit( (my |your )?application)?|send application|apply now)$",
            re.IGNORECASE,
        ),
    )
    if await buttons.count() != 1:
        raise Manual("No single submit action. Open the employer form to continue.")
    button = buttons.first
    form = button.locator("xpath=ancestor::form[1]")
    if (
        await form.count() != 1
        or await form.locator(
            "[role=combobox]:not(select,input),[contenteditable=true],[role=switch],iframe"
        ).count()
    ):
        raise Manual("Custom or multi-step controls need manual review.")
    endpoint = await button.evaluate(
        """(b, provider) => {
        const form = b.form;
        const action = new URL(b.hasAttribute('formaction') ? b.formAction : form.action);
        const method=(b.getAttribute('formmethod') || form.method).toLowerCase();
        const base=location.href.replace(/[/]$/, "");
        const same = action.href === location.href;
        const ajax = provider === "greenhouse" && form.id === "application-form" && method === "get" && same;
        const allowed = same || [base+"/apply",base+"/applications"].includes(action.href);
        if (allowed && (method === "post" || ajax) && !form.target && !b.formTarget
            && Array.from(form.elements).every(el => form.contains(el))) return action.href;
        return null;
    }""",
        job["ats_provider"],
    )
    if not endpoint:
        raise Manual("This form needs a different submission method or destination.")
    inputs = "input:not([type=hidden]):not([type=submit]):not([type=button])"
    if job["ats_provider"] == "greenhouse":
        # The phone menu has an unnamed search field. React Select renders
        # a separate unnamed validity sentinel beside the actual control.
        inputs += (
            ":not(.iti__search-input[type=search]:not([name]))"
            ':not(.select-shell > input[required][aria-hidden=true][tabindex="-1"]:not([name]):not([id]))'
        )
    controls = form.locator(inputs + ",textarea,select")
    if await form.locator(
        "input[type=hidden][name]:not([name=csrf_token]):not([name=authenticity_token]):not([name=_token])"
    ).count():
        raise Manual("This form has unreviewed hidden fields.")
    if job["ats_provider"] != "greenhouse" and await controls.evaluate_all(
        "els=>els.some(e=>!e.name)"
    ):
        raise Manual("This form has unbound fields.")
    raw = await controls.evaluate_all("""els => els.map(e => ({
        label:(e.getAttribute('aria-label') || (e.labels?.[0]?.innerText) || '').trim(),
        choice:e.type==='radio' || e.type==='checkbox' ? e.value : '',
        values:e.options ? Array.from(e.options).map(x => x.value) : [],
        name:e.name || e.id, type:e.matches('input[role=combobox]')?'combobox':e.type, required:e.required || e.getAttribute('aria-required')==='true'
            || /[*]/.test(e.labels?.[0]?.innerText || ''),
        disabled:e.disabled || e.readOnly || e.multiple,
        group:e.closest('fieldset')?.querySelector('legend')?.innerText.trim() || '',
        options:e.options ? Array.from(e.options).filter(x=>!x.disabled && x.value).map(x=>x.label) : []
    }))""")
    if not raw or len(raw) > 80:
        raise Manual("Unsupported form length.")
    fields = []
    candidate = {
        **job,
        **{k: job[k + "_url"] for k in ("linkedin", "github", "portfolio")},
    }
    names = (job["full_name"] or "").split()
    if len(names) == 2:
        candidate.update(first_name=names[0], last_name=names[1])
    for i, field in enumerate(raw):
        kind = field["type"]
        if (
            job["ats_provider"] == "greenhouse"
            and kind == "file"
            and field["label"] == "Attach"
            and field["name"] in {"resume", "cover_letter"}
        ):
            field["label"] = "Resume" if field["name"] == "resume" else "Cover letter"
        label = field["label"]
        if (
            not label
            or not field["name"]
            or field["disabled"]
            or len(label) > 600
            or (kind != "file" and not await controls.nth(i).is_visible())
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
        if kind == "combobox":
            if field["name"].endswith("[]"):
                raise Manual("This multiple-choice control needs manual review.")
            elem = controls.nth(i)
            field["options"], _ = await combo_options(page, elem)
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
                r"(?:upload (?:your )?)?(?:resume|résumé|cv|resume/cv)[ *:]*",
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
    if len({f["name"] for f in fields}) != len(fields):
        raise Manual("Duplicate form field names require manual review.")
    if sum(f["type"] == "file" for f in fields) != 1 or not any(
        f["type"] == "email" or "email" in f["label"].lower() for f in fields
    ):
        raise Manual("Could not identify a complete application with email and resume.")
    fields[0]["endpoint"] = endpoint
    return fields, controls, button


async def fill_and_check(page, job, task):
    fields, controls, button = await inspect(page, job)
    if fields != json.loads(task["form"])["fields"]:
        raise Manual("Form changed since review.")
    answers = json.loads(task["answers"])
    contents = Path(job["file_path"]).read_bytes()
    if hashlib.sha256(contents).hexdigest() != job["file_hash"]:
        raise Manual("Resume contents changed.")
    for field, value in zip(fields, answers, strict=True):
        elem = controls.nth(field["indices"][0])
        kind = field["type"]
        if kind == "omit-file":
            continue
        if kind == "combobox":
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
            await elem.set_checked(value == "Yes")
        elif kind == "select-one":
            if value:
                await elem.select_option(label=value)
        else:
            await elem.fill(value)
    await page.wait_for_timeout(350)
    if (await inspect(page, job))[0] != fields:
        raise Manual("Additional questions appeared. Review the updated form.")
    expected = {}
    for f, value in zip(fields, answers, strict=True):
        elem = controls.nth(f["indices"][0])
        kind = f["type"]
        if kind == "omit-file":
            ok = not value and await elem.evaluate("e=>!e.files.length")
        elif kind == "combobox":
            current = await elem.evaluate("""e => {
                const label=e.closest('.select__control')?.querySelector('.select__single-value');
                return label ? label.innerText.trim() : e.value;
            }""")
            ok = (
                current == value and await elem.get_attribute("aria-expanded") != "true"
            )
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
        elif kind == "radio":
            ok = all(
                [
                    await controls.nth(index).is_checked() == (value == option)
                    for index, option in zip(f["indices"], f["options"], strict=True)
                ]
            )
        elif kind == "checkbox":
            ok = await elem.is_checked() == (value == "Yes")
        elif kind == "select-one":
            ok = (
                await elem.evaluate("e=>e.value ? e.selectedOptions[0].label : ''")
            ) == value
        else:
            ok = await elem.input_value() == value
        if (
            not ok
            or not await elem.evaluate(
                "e=>e.validity.valid && e.getAttribute('aria-invalid')!=='true'"
            )
            or (
                f["required"] and (not value or (kind == "checkbox" and value != "Yes"))
            )
        ):
            raise Manual(
                "A field did not match the reviewed answer or failed validation."
            )
        name = f["name"]
        if kind == "file":
            expected[name] = (value, job["file_hash"])
        elif kind == "omit-file":
            expected[name] = ("", hashlib.sha256(b"").hexdigest())
        elif kind == "checkbox":
            if value == "Yes":
                expected[name] = f["choice"]
        elif kind == "radio":
            if value:
                expected[name] = f["values"][f["options"].index(value)]
        elif kind == "select-one":
            expected[name] = await elem.input_value()
        else:
            expected[name] = value.replace("\r\n", "\n")
    if not await button.is_enabled() or not await button.evaluate(
        "b=>b.form.checkValidity()"
    ):
        raise Manual("Employer validation did not pass.")
    return button, expected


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
            if not name or name in actual:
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
            actual[name] = (
                payload.decode("utf-8").replace("\r\n", "\n")
                if filename is None
                else (filename, hashlib.sha256(payload).hexdigest())
            )
        return actual == expected
    except (MessageError, TypeError, ValueError, LookupError):
        return False


async def screenshot(page, uid):
    folder = proof_dir(uid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = uuid.uuid4().hex + ".png"
    data = await page.screenshot(full_page=True, timeout=8000)
    with (folder / name).open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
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
    for _ in range(30):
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
            or not all(200 <= status < 400 for status in responses)
            or await page.locator("form input[type=file]").count()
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
                if re.fullmatch(
                    CONFIRM.get(job["ats_provider"], GENERIC_CONFIRM),
                    line.strip(),
                    re.IGNORECASE,
                )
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
        if confirmation and (changed or (ref and ref[1] not in old_text)):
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
    if job["ats_provider"] in ("ashby", "lever"):
        suffix = "/apply" if job["ats_provider"] == "lever" else "/application"
        if not url.rstrip("/").endswith(suffix):
            url = url.rstrip("/") + suffix
    origin = urlsplit(url).netloc
    sent = []
    verification = {}
    endpoint = None
    expected = {}
    refused = False
    responses = []
    asset_host = {
        "greenhouse": "job-boards.cdn.greenhouse.io",
        "ashby": "cdn.ashbyprd.com",
    }.get(job["ats_provider"])

    async def restrict(route):
        nonlocal refused
        request = route.request
        u = urlsplit(request.url)
        if (
            asset_host
            and u.scheme == "https"
            and u.netloc == asset_host
            and request.method == "GET"
            and (
                request.resource_type in ("script", "stylesheet")
                or (
                    job["ats_provider"] == "greenhouse"
                    and request.resource_type == "fetch"
                    and re.fullmatch(
                        r"/locales/[A-Za-z-]{2,12}/(?:job_post|common)\.[a-zA-Z0-9_-]{8,128}\.json",
                        u.path,
                    )
                )
            )
            and not u.query
            and not sent
        ):
            return await route.fallback()
        if u.scheme != "https" or u.netloc != origin:
            return await route.abort()
        if request.method in ("GET", "HEAD"):
            if request.is_navigation_request() and (
                request.frame != page.main_frame
                or (not sent and request.url != url)
                or (sent and u.query and request.url != url)
            ):
                return await route.abort()
            return await route.fallback()
        if (
            task["state"] == "sending"
            and not sent
            and request.method == "POST"
            and request.frame == page.main_frame
            and request.url == endpoint
            and page.url == url
        ):
            if refused or not matches_payload(
                request.headers.get("content-type", ""),
                request.post_data_buffer,
                expected,
            ):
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
        await route.abort()

    await context.route("**/*", restrict)
    page = await context.new_page()
    page.set_default_timeout(6000)
    page.on(
        "response", lambda r: responses.append(r.status) if r.request in sent else None
    )
    response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    if (
        not response
        or response.status >= 400
        or page.url.rstrip("/") != url.rstrip("/")
    ):
        raise Manual(
            "This link is blocked, closed or redirected. Check the employer site."
        )
    if asset_host:
        from playwright.async_api import TimeoutError as BrowserTimeout

        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except BrowserTimeout:
            raise Manual("The employer page did not finish loading.") from None
    else:
        await page.wait_for_timeout(800)
    if await blocked(page) and os.getenv("AUTOBOT_HEADFUL") == "1":
        for _ in range(90):
            await page.wait_for_timeout(1000)
            if not await blocked(page):
                break
    if page.url.rstrip("/") != url.rstrip("/"):
        raise Manual("The employer redirected this form.")
    if task["state"] == "inspecting":
        fields, _, _ = await inspect(page, job)
        consent = json.loads(task["answers"]).get("automatic")
        form = json.dumps(
            {
                "fields": fields,
                "review": uuid.uuid4().hex,
                "resume": job["version_name"],
            }
        )
        if (
            consent
            and consent == auto_preview(job, task["job_key"])["revision"]
            and all(
                f["type"] in ("text", "email", "tel", "url", "file") and f["value"]
                for f in fields
            )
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
        "automatic" in approved
        and approved["automatic"] != auto_preview(job, task["job_key"])["revision"]
    ):
        raise Manual("Application details changed since authorization.")
    button, expected = await fill_and_check(page, job, task)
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
    if refused and not sent:
        change(
            task,
            "manual",
            "Blocked the request because its contents did not match the reviewed application. Continue on the employer site.",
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
    after = await screenshot(page, uid)
    if proof:
        change(task, "submitted", receipt=proof, after_png=after)
        await asyncio.to_thread(send_receipt, task, job, proof, after)
    else:
        change(
            task,
            "uncertain",
            "No verified receipt. Check with the employer before applying again.",
            after_png=after,
        )


async def work_once(browser):
    row = claim()
    if not row:
        return False
    task = dict(row)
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
            if task["state"] in ("sending", "waiting_email", "waiting_email_code")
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
        if task["state"] in ("sending", "waiting_email", "waiting_email_code"):
            change(
                task,
                "uncertain",
                "Submission could not be verified. Check the employer portal.",
            )
        else:
            detail = (
                str(exc)
                if isinstance(exc, (Manual, ValueError))
                else "Unable to verify the form. Continue manually."
            )
            change(task, "manual", detail)
        logger.warning(
            "Application worker stopped task %s (%s)", task["id"], type(exc).__name__
        )
    finally:
        if context:
            await context.close()
    return True


async def main():
    from src.discovery.sources.external_apis.credentials import load_secure_env

    load_secure_env()
    if not enabled():
        raise SystemExit("Enable strict authentication and reviewed apply first.")
    init_db()
    backend = ChromiumBackend(headless=os.getenv("AUTOBOT_HEADFUL") != "1")
    async with backend.reviewed_browser() as browser:
        while browser.is_connected():
            if not await work_once(browser):
                await asyncio.sleep(2)
        raise SystemExit("Chromium disconnected. Check pending applications.")


if __name__ == "__main__":
    asyncio.run(main())
