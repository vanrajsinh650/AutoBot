"""5-layer review & automatic answer reuse, grouped by exact semantics and candidate."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from src.application.dispatch import digest
from src.application.question_engine import ATTEST_RE, SENSITIVE_RE, analyze_question, resolve_form_fields
from src.application.screening import screening_key, valid_city
from src.storage.db import get_candidate_profile, get_profile_facts, invalidate_pending_approvals

ATTEST = ATTEST_RE
SENSITIVE = SENSITIVE_RE


def clean(label):
    return " ".join((label or "").casefold().strip(" *?:.").split())


def scope(uid, field, location, employer, country):
    label = clean(field["label"])
    if (
        ATTEST.search(label)
        or SENSITIVE.search(label)
        or field["type"] in ("file", "checkbox", "omit-file")
    ):
        return None
    intent = screening_key(label, location)
    if label in {
        "expected graduation month",
        "expected graduation year",
        "expected graduation date",
        "when do you expect to graduate",
        "graduation year",
        "year of study",
        "current year of study",
        "university name",
        "college name",
        "school name",
        "degree program",
        "portfolio url",
        "personal website",
        "github profile url",
        "years of full-time professional experience",
        "how many years of full-time work experience do you have",
        "what is your earliest possible start date",
    }:
        intent = label
    if (
        label
        == "this role requires working from our bangalore office. would you be comfortable with that"
    ):
        intent = "bangalore_office"
    if (
        label
        in {"address line 1", "address line 2", "postal code", "preferred first name"}
        and country
        and employer
    ):
        intent = digest([label, employer, country])
    if field["type"] == "city" or label in (
        "current city",
        "current location",
        "please enter your current city, state (or province), and country",
    ):
        intent = "current_city"
    if not intent and not re.fullmatch(
        r"(?:current|expected) (?:annual |monthly )?(?:ctc|salary)(?: \((?:inr|usd)(?: per (?:year|month))?\))?|(?:official )?notice period(?: \(in days\))?|availability to start|preferred city|years of professional experience",
        label,
    ):
        return None
    context = "" if intent else (employer or "")
    return digest(
        [
            uid,
            intent or label,
            label if intent != "current_city" else intent,
            context,
            country or "",
            field["type"],
            field.get("constraints"),
            sorted(clean(v) for v in field.get("options", [])),
        ]
    )


def _has_table(db, name: str) -> bool:
    if getattr(db, "is_postgres", False):
        return bool(
            db.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=?",
                (name,),
            ).fetchone()
        )
    return bool(db.execute("select 1 from sqlite_master where type='table' and name=?", (name,)).fetchone())


def _memory_map(db, uid: int) -> dict[str, dict[str, Any]]:
    if _has_table(db, "review_memory_rules"):
        rows = db.execute(
            """select m.scope,m.answer,m.updated,m.label,m.options,
               coalesce(r.reuse_mode,'remember_auto') as reuse_mode,
               coalesce(r.employer_context,'') as employer_context,
               coalesce(r.country,'') as country,
               coalesce(r.currency,'') as currency,
               coalesce(r.units,'') as units,
               coalesce(r.intent,'') as intent
               from review_memory m
               left join review_memory_rules r on r.user_id=m.user_id and r.scope=m.scope
               where m.user_id=?""",
            (uid,),
        ).fetchall()
    else:
        rows = db.execute(
            "select scope,answer,updated,label,options,'remember_auto' as reuse_mode,'' as employer_context,'' as country,'' as currency,'' as units,'' as intent from review_memory where user_id=?",
            (uid,),
        ).fetchall()
    return {r["scope"]: dict(r) for r in rows}


def list_saved_answers(db, uid: int) -> list[dict[str, Any]]:
    if _has_table(db, "review_memory_rules"):
        rows = db.execute(
            """select m.scope,m.answer,m.updated,m.label,m.options,
               coalesce(r.reuse_mode,'remember_auto') as reuse_mode,
               coalesce(r.employer_context,'') as employer_context,
               coalesce(r.country,'') as country,
               coalesce(r.currency,'') as currency,
               coalesce(r.units,'') as units,
               coalesce(r.intent,'') as intent
               from review_memory m
               left join review_memory_rules r on r.user_id=m.user_id and r.scope=m.scope
               where m.user_id=? order by m.updated desc""",
            (uid,),
        ).fetchall()
    else:
        rows = db.execute(
            "select scope,answer,updated,label,options,'remember_auto' as reuse_mode,'' as employer_context,'' as country,'' as currency,'' as units,'' as intent from review_memory where user_id=? order by updated desc",
            (uid,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["options"] = json.loads(d.get("options") or "[]")
        except Exception:
            d["options"] = []
        out.append(d)
    return out


def reviews(db, uid, answers, suggest):
    groups: dict[str, dict[str, Any]] = {}
    forms: dict[int, dict[str, Any]] = {}
    memory_rows = _memory_map(db, uid)
    taught = list(
        db.execute(
            "select * from learned_qa_rules where user_id=? and is_active=1", (uid,)
        )
    )
    profile_row = db.execute(
        "select * from candidate_profiles where user_id=?", (uid,)
    ).fetchone()
    profile: dict[str, Any] = dict(profile_row) if profile_row else {}
    for k in ("education", "experience", "projects", "technical_skills"):
        if isinstance(profile.get(k), str):
            try:
                profile[k] = json.loads(profile[k])
            except Exception:
                pass
    facts_rows = (
        db.execute(
            "select fact_key,category,value_json,source,supporting_text,verification_status from profile_facts where user_id=?",
            (uid,),
        ).fetchall()
        if _has_table(db, "profile_facts")
        else []
    )
    facts = []
    for fr in facts_rows:
        fd = dict(fr)
        try:
            fd["value"] = json.loads(fd.pop("value_json") or '""')
        except Exception:
            fd["value"] = ""
        facts.append(fd)

    for r in db.execute(
        """select q.id,q.job_key,q.form,c.country,c.location,c.title,
        coalesce(co.canonical_name,c.ats_tenant) as company from application_queue q
        left join canonical_jobs c on c.job_id=substr(q.job_key,3)
        left join companies co on co.id=c.company_id where q.user_id=? and q.state='review' and q.form!='' order by q.id""",
        (uid,),
    ):
        form = json.loads(r["form"])
        forms[r["id"]] = form
        fields = form["fields"]
        # Apply saved per-form drafts before running layered resolution
        drafts = form.get("drafts", {})
        resolve_form_fields(
            fields,
            uid=uid,
            profile=profile,
            facts=facts,
            memory_rows=memory_rows,
            preferences_answers=answers or {},
            scope_fn=scope,
            suggest_fn=suggest,
            location=r["location"] or "",
            company=r["company"] or "",
            country=r["country"] or "",
            allow_groq=False,  # Keep 4s queue poll deterministic and free of LLM latency
        )

        for i, f in enumerate(fields):
            label = f["label"]
            hint = {
                "ciudad actual": "Current city",
                "ville actuelle": "Current city",
                "wohnort": "Residence",
                "plazo de preaviso": "Notice period",
                "salaire souhaité": "Expected salary",
            }.get(clean(label))
            if hint:
                f["translation"] = hint
            if ATTEST.search(label):
                f["attestation"] = True
                f["value"] = ""
                continue
            if SENSITIVE.search(label):
                f["value"] = ""
                continue
            proposal = form.get("proposals", {}).get(str(i))
            if proposal and f["type"] == "textarea" and not f.get("value"):
                f.update(
                    value=proposal,
                    source="Draft for this role only. Edit it to reflect your own views.",
                )
            key = f.get("scope") or scope(uid, f, r["location"], r["company"], r["country"])
            if not key:
                continue
            opts = f.get("options", [])
            draft = drafts.get(key)
            if draft and (not opts or draft in opts):
                f["value"] = draft
                f["source"] = "Saved draft for this application"
            if not f.get("value"):
                for rule in taught:
                    if (
                        clean(rule["question_pattern"]) == clean(label)
                        and rule["source_company"] == r["company"]
                        and rule["field_type"] == f["type"]
                        and json.loads(rule["options_json"] or "[]") == opts
                    ):
                        f["suggestion"] = rule["user_answer"]
            f["scope"] = key
            meta = f.get("question_meta") or analyze_question(
                f, location=r["location"] or "", country=r["country"] or "", company=r["company"] or ""
            )
            mem = memory_rows.get(key)
            g = groups.setdefault(
                key,
                {
                    "scope": key,
                    "label": label,
                    "type": f.get("type", "text"),
                    "required": bool(f.get("required")),
                    "options": opts,
                    "roles": [],
                    "value": f.get("value", ""),
                    "suggestion": f.get("suggestion", ""),
                    "suggestion_evidence": f.get("suggestion_evidence", ""),
                    "reason": f.get("needs_attention_reason") or f"AutoBot needs your verified answer for '{label}'.",
                    "remembered": bool(mem and mem.get("reuse_mode") == "remember_auto"),
                    "reuse_mode": mem.get("reuse_mode") if mem else "",
                    "employer_context": r["company"] or "",
                    "country": r["country"] or "",
                    "currency": meta.get("currency", ""),
                    "units": meta.get("units", ""),
                    "intent": meta.get("intent", ""),
                },
            )
            g["roles"].append(
                {
                    "id": r["id"],
                    "job_key": r["job_key"],
                    "review": form["review"],
                    "company": r["company"],
                    "title": r["title"],
                    "wording": label,
                    "index": i,
                }
            )
    for saved in list_saved_answers(db, uid):
        key = saved["scope"]
        groups.setdefault(
            key,
            {
                "scope": key,
                "label": saved["label"] or "Saved answer",
                "type": "select-one" if saved["options"] else "text",
                "required": False,
                "roles": [],
                "options": saved["options"],
                "value": saved["answer"],
                "suggestion": "",
                "suggestion_evidence": "",
                "reason": "Saved answer rule",
                "remembered": saved["reuse_mode"] == "remember_auto",
                "reuse_mode": saved["reuse_mode"],
                "employer_context": saved["employer_context"],
                "country": saved["country"],
                "currency": saved["currency"],
                "units": saved["units"],
                "intent": saved["intent"],
            },
        )
    for g in groups.values():
        g["count"] = len({r["id"] for r in g["roles"]})
        g["revision"] = digest([g["roles"], memory_rows.get(g["scope"], {}).get("answer"), g["reuse_mode"]])
    ordered = sorted(groups.values(), key=lambda g: (bool(g["value"]) and g["reuse_mode"] != "ask_every_time", -g["count"]))
    return forms, ordered


def _resume_automatic_if_ready(db, uid: int, row: Any, raw_form: dict[str, Any]) -> bool:
    """When in authorized Automatic mode and all required fields are filled without attestations, resume."""
    from src.application import dispatch
    from src.application.reviewed import auto_preview, target

    conf = dispatch.policy(db, uid)
    if conf.get("application_mode") != "automatic" or conf.get("paused") or not conf.get("authorized_at"):
        return False
    fields = raw_form.get("fields") or []
    if not fields:
        return False
    if any(ATTEST.search(f.get("label") or "") or SENSITIVE.search(f.get("label") or "") for f in fields):
        return False
    if any(f.get("required") and not str(f.get("value") or "").strip() for f in fields):
        return False
    try:
        job = target(db, uid, row["job_key"])
    except ValueError:
        return False
    if job["eligibility"] != "eligible":
        return False
    answers_list = [str(f.get("value") or "") for f in fields]
    raw_form["automatic"] = conf.get("scope_revision") or auto_preview(job, row["job_key"])["revision"]
    db.execute(
        """update application_queue set state='approved',lease='',reason='approved',
           form=?,answers=?,updated=unixepoch(),detail='Question resolved; resumed automatic application.'
           where id=? and user_id=?""",
        (json.dumps(raw_form), json.dumps(answers_list), row["id"], uid),
    )
    refreshed = db.execute("select * from application_queue where id=?", (row["id"],)).fetchone()
    dispatch.approve(db, refreshed, job, json.dumps(raw_form), json.dumps(answers_list))
    dispatch.event(db, refreshed, "approved", "Resumed after user answered question")
    return True


def reuse(db, uid, body, suggest):
    key = body.get("scope")
    if not isinstance(key, str):
        raise TypeError("Choose a question.")
    forms, groups = reviews(db, uid, {}, suggest)
    group = next((g for g in groups if g["scope"] == key), None)
    action = body.get("action") or "reuse"
    choice = body.get("choice")
    if choice not in (None, "remember_auto", "ask_every_time", "once", "skip"):
        raise ValueError("Choose Remember, Ask every time, This application only, or Skip.")
    forget = action == "forget"
    if not forget and (not group or (body.get("revision") and group["revision"] != body.get("revision"))):
        raise ValueError("Affected forms changed. Preview them again.")

    value = body.get("value")
    if choice == "skip":
        # Cancel only the affected pending review applications; never stop the whole pipeline.
        role_ids = {r["id"] for r in (group["roles"] if group else [])}
        target_ids = set(body.get("job_ids") or role_ids)
        for qid in target_ids:
            db.execute(
                "update application_queue set state='cancelled',reason='skipped_by_user',detail='Skipped from Needs your attention.',updated=unixepoch() "
                "where id=? and user_id=? and state='review'",
                (qid, uid),
            )
        return

    if forget:
        db.execute("delete from review_memory where user_id=? and scope=?", (uid, key))
        db.execute("delete from review_memory_rules where user_id=? and scope=?", (uid, key))
        invalidate_pending_approvals(db, uid, reason="answer_forgotten", detail="Saved answer removed. Review again.")
    else:
        if choice == "ask_every_time":
            # Mark rule as ask_every_time; if user also provided a value for the current roles, apply it as a one-time draft.
            save_answer(db, uid, key, group, str(value or "").strip(), reuse_mode="ask_every_time")
        else:
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > 500
                or (group["options"] and value not in group["options"])
            ):
                raise ValueError("Enter an exact answer.")
            if any(
                forms[r["id"]]["fields"][r["index"]]["type"] == "city"
                for r in group["roles"]
            ) and not valid_city(value):
                raise ValueError("Include city and country.")
            if choice == "remember_auto" or body.get("remember") is True:
                save_answer(db, uid, key, group, value, reuse_mode="remember_auto")
            elif choice == "once":
                # Do not store in review_memory; apply only to current matching drafts.
                pass
            elif group["remembered"]:
                db.execute("delete from review_memory where user_id=? and scope=?", (uid, key))
                db.execute("delete from review_memory_rules where user_id=? and scope=?", (uid, key))

    # Refresh resolved values across pending forms & invalidate stale approvals if a stored answer changed
    for row in db.execute(
        """select q.*,c.location,c.country,coalesce(co.canonical_name,c.ats_tenant) as company
       from application_queue q left join canonical_jobs c on c.job_id=substr(q.job_key,3)
       left join companies co on co.id=c.company_id where q.user_id=? and q.state in ('review','approved','filling','sending') and q.sent_at is null and q.form!=''""",
        (uid,),
    ).fetchall():
        raw = forms[row["id"]] if row["id"] in forms else json.loads(row["form"])
        matched_indices = [
            i for i, f in enumerate(raw["fields"])
            if scope(uid, f, row["location"], row["company"], row["country"]) == key
        ]
        if not matched_indices:
            continue
        drafts = raw.setdefault("drafts", {})
        if forget:
            drafts.pop(key, None)
            for idx in matched_indices:
                raw["fields"][idx]["value"] = ""
        elif choice == "ask_every_time":
            if isinstance(value, str) and value.strip():
                drafts[key] = value.strip()
                for idx in matched_indices:
                    raw["fields"][idx]["value"] = value.strip()
            else:
                drafts.pop(key, None)
        else:
            drafts[key] = value
            for idx in matched_indices:
                raw["fields"][idx]["value"] = value
        raw["review"] = uuid.uuid4().hex
        if row["state"] in ("approved", "filling", "sending"):
            db.execute(
                """update application_queue set state='review',lease='',approval='',answers='{}',form=?,updated=unixepoch(),detail='Answer updated. Review again.' where id=?""",
                (json.dumps(raw), row["id"]),
            )
            continue
        db.execute(
            "update application_queue set form=?,updated=unixepoch() where id=?",
            (json.dumps(raw), row["id"]),
        )
        if not forget and (isinstance(value, str) and value.strip()):
            _resume_automatic_if_ready(db, uid, row, raw)


def update_saved_answer(db, uid: int, key: str, value: str, reuse_mode: str = "remember_auto") -> int:
    if reuse_mode not in ("remember_auto", "ask_every_time"):
        raise ValueError("Invalid reuse mode.")
    if reuse_mode == "remember_auto" and (not isinstance(value, str) or not value.strip() or len(value) > 500):
        raise ValueError("Provide a valid answer (1-500 characters).")
    row = db.execute(
        "select scope from review_memory where user_id=? and scope=?",
        (uid, key),
    ).fetchone()
    if not row:
        raise ValueError("Saved answer not found.")
    db.execute(
        "update review_memory set answer=?,updated=unixepoch() where user_id=? and scope=?",
        (value.strip(), uid, key),
    )
    db.execute(
        """insert into review_memory_rules(user_id,scope,reuse_mode,updated) values(?,?,?,unixepoch())
           on conflict(user_id,scope) do update set reuse_mode=excluded.reuse_mode,updated=excluded.updated""",
        (uid, key, reuse_mode),
    )
    return invalidate_pending_approvals(
        db, uid, reason="saved_answer_edited", detail="Saved answer changed. Review again."
    )


def delete_saved_answer(db, uid: int, key: str) -> int:
    deleted = db.execute(
        "delete from review_memory where user_id=? and scope=?", (uid, key)
    ).rowcount
    db.execute("delete from review_memory_rules where user_id=? and scope=?", (uid, key))
    if not deleted:
        raise ValueError("Saved answer not found.")
    return invalidate_pending_approvals(
        db, uid, reason="saved_answer_deleted", detail="Saved answer deleted. Review again."
    )


def save_answer(db, uid, key, field, value, *, reuse_mode: str = "remember_auto"):
    if not key:
        raise ValueError("Missing answer scope.")
    if reuse_mode == "remember_auto" and (not value.strip() or len(value) > 500):
        raise ValueError("Only short, reusable answers can be remembered.")
    if len(value) > 500:
        raise ValueError("Answer must be at most 500 characters.")
    db.execute(
        "insert or replace into review_memory(user_id,scope,answer,updated,label,options) values(?,?,?,unixepoch(),?,?)",
        (
            uid,
            key,
            value,
            field.get("label") or "",
            json.dumps(field.get("options", [])),
        ),
    )
    db.execute(
        """insert or replace into review_memory_rules(
            user_id,scope,reuse_mode,employer_context,country,currency,units,intent,updated
        ) values(?,?,?,?,?,?,?,?,unixepoch())""",
        (
            uid,
            key,
            reuse_mode,
            field.get("employer_context") or "",
            field.get("country") or "",
            field.get("currency") or "",
            field.get("units") or "",
            field.get("intent") or "",
        ),
    )
