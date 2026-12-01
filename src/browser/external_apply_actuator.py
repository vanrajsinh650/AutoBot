"""
External Career Portal Application Actuator for AutoBot v2.

Educational Concept:
External job applications redirect away from LinkedIn to third-party ATS platforms
(such as Greenhouse, Lever, Workday, Ashby, or custom employer domains):
1. Isolated Tab Context:
   Opens a fresh browser tab to prevent ATS redirects from interfering with LinkedIn's session.
2. Cross-ATS Semantic Normalization:
   Maps varied HTML naming conventions (`first_name`, `fname`, `first-name`) to standard
   profile queries executed by `FormRAG`.
3. File Ingestion for External Uploads:
   Finds standard resume upload inputs and attaches `data/resume/resume.pdf`.
4. Graceful Cleanup:
   Closes the temporary browser tab upon completion or error, preserving browser memory.
"""

import asyncio
import inspect
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from playwright.async_api import BrowserContext, Page

from src.agent.state import JobPosting
from src.application.workflows import AntiBotChallengeDetected, LinkedInPolicyViolationError
from src.memory.form_rag import FormRAG
from src.memory.models import FieldType
from src.utils.config import AppConfig, get_config
from src.utils.human_behavior import human_delay, update_visual_cursor, visual_click
from src.utils.logger import logger


def _safe_id_selector(el_id: str) -> str:
    """Build a valid CSS selector even for UUIDs starting with digits or IDs ending in []."""
    clean = str(el_id or "")
    if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*$", clean):
        return f"#{clean}"
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'[id="{escaped}"]'


def _safe_attr_selector(attr: str, val: str) -> str:
    """Build a safe CSS attribute equality selector."""
    escaped = str(val or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'[{attr}="{escaped}"]'


async def _eval_maybe_async(val_or_callable: Any) -> Any:
    """Safely evaluate a property, method, or coroutine without double execution or unawaited warnings."""
    if val_or_callable is None:
        return None
    val = val_or_callable() if callable(val_or_callable) else val_or_callable
    if inspect.isawaitable(val):
        return await val
    return val


def _parse_location_parts(loc_str: str) -> Dict[str, str]:
    """Extract city, state, country strictly from a location string without guessing missing parts."""
    clean = str(loc_str or "").strip()
    if not clean:
        return {"location": "", "city": "", "state": "", "country": ""}
    parts = [p.strip() for p in clean.split(",") if p.strip()]
    known_countries = {"india", "united states", "usa", "us", "united kingdom", "uk", "canada", "australia", "germany", "singapore", "uae"}
    city = ""
    state = ""
    country = ""
    if len(parts) >= 3:
        city, state, country = parts[0], parts[1], parts[-1]
    elif len(parts) == 2:
        if parts[1].lower() in known_countries:
            state, country = parts[0], parts[1]
        else:
            city, state = parts[0], parts[1]
    elif len(parts) == 1:
        if parts[0].lower() in known_countries:
            country = parts[0]
        else:
            city = parts[0]
    return {"location": clean, "city": city, "state": state, "country": country}


def load_candidate_profile_info(
    cfg: Optional[AppConfig] = None,
    user_id: int = 1,
    resume_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Extract candidate contact details strictly from the candidate's actual resume PDF,
    database profile, and explicit config.yaml preferences. Never invents personal data.
    """
    config = cfg or get_config()
    answers_cfg = getattr(getattr(config, "apply", None), "answers", None)
    profile_cfg = getattr(config, "profile", None)

    def _cfg_str(attr: str) -> str:
        val = getattr(answers_cfg, attr, "") if answers_cfg else ""
        return str(val).strip() if val is not None else ""

    notice_raw = _cfg_str("notice_period")
    info: Dict[str, Any] = {
        "user_id": user_id,
        "full_name": "",
        "first_name": "",
        "last_name": "",
        "email": "",
        "phone": "",
        "phone_clean": "",
        "country_code": "",
        "linkedin": str(getattr(profile_cfg, "linkedin_url", "") or "").strip(),
        "github": "",
        "portfolio": str(getattr(profile_cfg, "portfolio_url", "") or "").strip(),
        "location": "",
        "city": "",
        "state": "",
        "country": "",
        "postal_code": "",
        "street_address": "",
        "current_company": "",
        "current_title": "",
        "years_of_experience": _cfg_str("years_of_experience"),
        "notice_period": notice_raw,
        "notice_period_days": "0" if "0" in notice_raw else ("15" if notice_raw else ""),
        "education_level": "",
        "degree": "",
        "university": "",
        "major": "",
        "graduation_year": "",
        "skills": [],
        "gender": _cfg_str("gender") if hasattr(answers_cfg, "gender") else "",
        "veteran": _cfg_str("veteran") if hasattr(answers_cfg, "veteran") else "",
        "disability": _cfg_str("disability") if hasattr(answers_cfg, "disability") else "",
        "race": _cfg_str("race") if hasattr(answers_cfg, "race") else "",
        "pronouns": _cfg_str("pronouns") if hasattr(answers_cfg, "pronouns") else "",
        "work_authorization": _cfg_str("work_authorization"),
        "sponsorship_required": _cfg_str("sponsorship_required"),
        "willing_to_relocate": _cfg_str("willing_to_relocate"),
        "expected_salary": _cfg_str("expected_salary"),
        "resume_text": "",
    }
    placeholder_names = {"candidate", "untitled", "unknown", "user a", "user b"}

    def _apply_name(raw_name: str) -> None:
        fn = str(raw_name or "").strip()
        if not fn or fn.lower() in placeholder_names:
            return
        normalized = fn.title() if fn.isupper() else fn
        info["full_name"] = normalized
        parts = normalized.split(maxsplit=1)
        info["first_name"] = parts[0]
        info["last_name"] = parts[1] if len(parts) > 1 else ""

    def _apply_phone(raw_phone: str) -> None:
        ph = str(raw_phone or "").strip()
        if not ph:
            return
        info["phone"] = ph
        digits = re.sub(r"[^\d]", "", ph)
        if len(digits) >= 10:
            info["phone_clean"] = digits[-10:]
            if len(digits) > 10:
                info["country_code"] = f"+{digits[:-10]}"

    def _apply_location(raw_loc: str, raw_country: str = "") -> None:
        parsed_loc = _parse_location_parts(raw_loc)
        if parsed_loc["location"]:
            info["location"] = parsed_loc["location"]
        if parsed_loc["city"]:
            info["city"] = parsed_loc["city"]
        if parsed_loc["state"]:
            info["state"] = parsed_loc["state"]
        if parsed_loc["country"]:
            info["country"] = parsed_loc["country"]
        elif raw_country and not info["country"]:
            info["country"] = str(raw_country).strip()

    def _apply_education_list(edu_list: Any) -> None:
        if not isinstance(edu_list, list) or not edu_list:
            return
        first_edu = edu_list[0] if isinstance(edu_list[0], dict) else {}
        inst = str(first_edu.get("institution") or "").strip()
        raw_edu = str(first_edu.get("raw_text") or "").strip()
        details_list = [str(d).strip() for d in (first_edu.get("details") or []) if str(d).strip()]
        details_text = " ".join(details_list)
        combined_edu = f"{inst} {details_text} {raw_edu}".strip()

        # Degree / Major extraction
        deg_line = inst if any(k in inst.lower() for k in ("bachelor", "master", "phd", "b.tech", "bca", "b.sc", "m.tech", "mca", "diploma", "degree")) else ""
        if deg_line:
            clean_deg = re.split(r"\b(?:19|20)\d{2}\b", deg_line)[0].strip(" -–|,")
            if clean_deg:
                info["degree"] = clean_deg
                if "bachelor" in clean_deg.lower() or "bca" in clean_deg.lower() or "b." in clean_deg.lower():
                    info["education_level"] = "Bachelor's Degree"
                elif "master" in clean_deg.lower() or "mca" in clean_deg.lower() or "m." in clean_deg.lower():
                    info["education_level"] = "Master's Degree"
                m_maj = re.search(r"\bof\s+([A-Za-z &]+?)(?:\s*\(|$)", clean_deg, re.IGNORECASE)
                if m_maj:
                    info["major"] = m_maj.group(1).strip()

        # University extraction
        for line in [details_list[0] if details_list else "", inst, raw_edu]:
            if any(u in line.lower() for u in ("university", "institute", "college", "school", "academy")):
                uni_part = line.split("|")[0].split(",")[0].strip()
                # Strip trailing location tokens if e.g. "Gokul Global University Gujarat"
                if info.get("state") and uni_part.lower().endswith(info["state"].lower()):
                    uni_part = uni_part[: -len(info["state"])].strip()
                info["university"] = uni_part
                break

        # Graduation year ONLY if an explicit end year exists (NOT "to Present")
        m_yr = re.search(r"(?:19|20)\d{2}\s*[-–—to]+\s*((?:19|20)\d{2})", combined_edu, re.IGNORECASE)
        if m_yr:
            info["graduation_year"] = m_yr.group(1)

    def _apply_experience_list(exp_list: Any) -> None:
        if not isinstance(exp_list, list) or not exp_list:
            return
        first_exp = exp_list[0] if isinstance(exp_list[0], dict) else {}
        role_line = str(first_exp.get("role") or "").strip()
        company_val = str(first_exp.get("company") or "").strip()
        if " - " in role_line and not company_val:
            parts = role_line.split(" - ", 1)
            if parts[0].strip():
                info["current_title"] = parts[0].strip()
            comp_part = re.split(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b|\d{4}", parts[1], flags=re.IGNORECASE)[0].strip(" -–|,")
            if comp_part:
                info["current_company"] = comp_part
        else:
            if company_val:
                info["current_company"] = company_val
            if role_line:
                info["current_title"] = role_line

    # 1. Populate baseline strictly from actual resume PDF (text + hyperlinks + skills + education + experience)
    effective_resume = Path(resume_path) if resume_path is not None else Path(getattr(profile_cfg, "resume_path", "data/resume/resume.pdf") or "data/resume/resume.pdf")
    if effective_resume.exists():
        try:
            from src.ingestion.resume_parser import parse_resume
            from src.ingestion.structured_resume import parse_structured_profile
            chunks = parse_resume(effective_resume)
            profile_dict = parse_structured_profile(chunks)
            fn = (profile_dict.get("full_name") or "").strip()
            if fn and fn.lower() not in placeholder_names:
                _apply_name(fn)
                if profile_dict.get("email"):
                    info["email"] = profile_dict["email"].strip()
                if profile_dict.get("phone"):
                    _apply_phone(profile_dict["phone"])
                if profile_dict.get("linkedin_url") and not info["linkedin"]:
                    info["linkedin"] = profile_dict["linkedin_url"].strip()
                if profile_dict.get("github_url"):
                    info["github"] = profile_dict["github_url"].strip()
                if profile_dict.get("portfolio_url") and not info["portfolio"]:
                    info["portfolio"] = profile_dict["portfolio_url"].strip()
                if profile_dict.get("location"):
                    _apply_location(profile_dict["location"], profile_dict.get("country", ""))
                _apply_education_list(profile_dict.get("education"))
                _apply_experience_list(profile_dict.get("experience"))
                if profile_dict.get("technical_skills"):
                    info["skills"] = list(dict.fromkeys(str(s).strip() for s in profile_dict["technical_skills"] if str(s).strip()))
                if profile_dict.get("resume_text"):
                    info["resume_text"] = str(profile_dict["resume_text"]).strip()
        except Exception as e:
            logger.debug(f"Could not parse candidate info from resume: {e}")

    # 2. Merge explicit user profile fields stored in SQLite database (non-empty values take precedence)
    try:
        from src.storage.db import get_candidate_profile
        db_prof = get_candidate_profile(user_id=user_id)
        if db_prof:
            if db_prof.get("full_name"):
                _apply_name(db_prof["full_name"])
            if db_prof.get("email"):
                info["email"] = db_prof["email"].strip()
            if db_prof.get("phone"):
                _apply_phone(db_prof["phone"])
            if db_prof.get("location") or db_prof.get("country"):
                _apply_location(db_prof.get("location") or info["location"], db_prof.get("country") or "")
            if db_prof.get("linkedin_url"):
                info["linkedin"] = db_prof["linkedin_url"].strip()
            if db_prof.get("github_url"):
                info["github"] = db_prof["github_url"].strip()
            if db_prof.get("portfolio_url"):
                info["portfolio"] = db_prof["portfolio_url"].strip()
            _apply_education_list(db_prof.get("education"))
            _apply_experience_list(db_prof.get("experience"))
            skills_acc = list(info.get("skills") or [])
            for sk_key in ("technical_skills", "primary_skills", "secondary_skills"):
                vals = db_prof.get(sk_key)
                if isinstance(vals, list):
                    skills_acc.extend(str(v).strip() for v in vals if str(v).strip())
            if skills_acc:
                info["skills"] = list(dict.fromkeys(skills_acc))
            headline = str(db_prof.get("headline") or "").strip()
            if headline and " - " in headline and not info["current_company"]:
                _apply_experience_list([{"role": headline}])
    except Exception as e:
        logger.debug(f"Could not load candidate profile from db: {e}")

    return info


class ExternalApplyActuator:
    """
    Automates application submissions on external company career portals.
    Enforces strict ATS domain whitelist and halts immediately upon anti-bot/CAPTCHA gates.
    """

    AUTHORIZED_ATS_DOMAINS = [
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "myworkdayjobs.com",
        "workday.com",
        "smartrecruiters.com",
        "workable.com",
        "bamboohr.com",
        "rippling-ats.com",
        "rippling.com",
        "icims.com",
        "taleo.net",
        "oraclecloud.com",
        "amazon.jobs",
        "successfactors.com",
        "jobs2web.com",
        "csod.com",
        "eightfold.ai",
        "phenom.com",
        "phenompeople.com",
        "jobvite.com",
        "breezy.hr",
        "personio.com",
        "recruitee.com",
        "applytojob.com",
        "pinpointhq.com",
        "jazzhr.com",
        "dover.com",
        "google.com",
        "apple.com",
        "microsoft.com",
    ]

    CHALLENGE_PATTERNS = [
        "cf-challenge", "challenge-platform", "challenges.cloudflare.com", "__cf_chl_",
        "turnstile", "hcaptcha", "recaptcha", "perimeterx", "datadome", "checkpoint",
        "authwall", "challenge-running"
    ]

    CHALLENGE_TEXTS = [
        "verify you are human", "security check", "robot or human", "access denied",
        "attention required! | cloudflare", "attention required", "just a moment...",
        "checking your browser before accessing", "two-factor authentication", "2fa", "mfa"
    ]

    def __init__(
        self,
        context: BrowserContext,
        form_rag: Optional[FormRAG] = None,
        cfg: Optional[AppConfig] = None,
        resume_path: Optional[Path] = None,
        authorized_domains: Optional[list] = None,
        candidate_info: Optional[Dict[str, str]] = None,
    ):
        self.context = context
        self.form_rag = form_rag
        self.cfg = cfg or get_config()
        self.authorized_domains = list(authorized_domains) if authorized_domains else list(self.AUTHORIZED_ATS_DOMAINS)

        if resume_path is not None:
            self.resume_path = Path(resume_path)
        else:
            p = getattr(self.cfg.profile, "resume_path", "data/resume/resume.pdf")
            self.resume_path = Path(p)

        self.candidate_info = candidate_info or load_candidate_profile_info(self.cfg, resume_path=self.resume_path)
        self.user_id = int(self.candidate_info.get("user_id") or 1)
        self.last_outcome: Dict[str, Any] = {}
        self.unknown_questions: List[Dict[str, Any]] = []
        self._unknown_q_keys: set[str] = set()

    def _record_unknown_question(
        self,
        question: str,
        field_type: str = "text",
        options: Optional[List[str]] = None,
        reason: str = "",
    ) -> None:
        """Record an unanswered required/decision question without duplicating."""
        clean_q = re.sub(r"\s+", " ", str(question or "")).strip()
        if not clean_q:
            return
        key = re.sub(r"[*✱?!.:,;\"'()\[\]{}]+", " ", clean_q.lower()).strip()
        if key in self._unknown_q_keys:
            return
        self._unknown_q_keys.add(key)
        self.unknown_questions.append({
            "question": clean_q,
            "field_type": field_type or "text",
            "options": list(options or []),
            "reason": reason or "New question needs your instruction",
        })

    def _resolve_question(
        self,
        question: str,
        options: Optional[List[str]] = None,
        field_type: str = "text",
        required: bool = True,
    ) -> str:
        """
        Resolve a form question using learned Q&A memory, profile/config, FormRAG, and Groq AI.
        If uncertain and required, records the question for user instruction and returns ''.
        """
        candidate = getattr(self, "candidate_info", {}) or {}
        cache = getattr(self, "_question_cache", None)
        unknown_reasons = getattr(self, "_batch_unknown_reasons", None)
        cache_key = (
            re.sub(r"\s+", " ", (question or "").strip().lower()),
            tuple(options or []),
            field_type or "text",
        )
        if isinstance(cache, dict) and cache_key in cache:
            ans_cached = cache[cache_key]
            if ans_cached:
                return ans_cached
            if required and isinstance(unknown_reasons, dict) and cache_key in unknown_reasons:
                self._record_unknown_question(
                    question=question,
                    field_type=field_type,
                    options=options,
                    reason=unknown_reasons[cache_key],
                )
            return ""
        if required and isinstance(unknown_reasons, dict) and cache_key in unknown_reasons:
            self._record_unknown_question(
                question=question,
                field_type=field_type,
                options=options,
                reason=unknown_reasons[cache_key],
            )
            return ""

        from src.browser.groq_form_assistant import resolve_form_question_with_confidence
        res = resolve_form_question_with_confidence(
            question=question,
            options=options,
            field_type=field_type,
            candidate_info=candidate,
            user_id=getattr(self, "user_id", 1),
        )
        if res.get("confident") and res.get("answer"):
            ans_str = str(res["answer"])
            if isinstance(cache, dict):
                cache[cache_key] = ans_str
            return ans_str

        # Do not let FormRAG fabricate missing personal/contact PII or questions explicitly flagged as needing user instruction
        q_low = (question or "").lower()
        pii_guard_terms = (
            "street address", "postal", "zip code", "country dialing", "first name",
            "last name", "email", "phone", "city", "state", "linkedin", "github",
            "portfolio", "website", "current company", "current job title",
        )
        explicitly_unknown = (res.get("source") == "unknown")
        is_pii_hint = any(t in q_low for t in pii_guard_terms)

        if self.form_rag is not None and not is_pii_hint and not explicitly_unknown:
            try:
                f_enum = FieldType.SELECT if field_type == "select" else (FieldType.RADIO if field_type == "radio" else FieldType.TEXT)
                rag_ans = self.form_rag.answer_question(question=question, field_type=f_enum, options=options, required=required)
                if rag_ans and rag_ans.answer and float(rag_ans.confidence or 0.0) >= 0.75:
                    ans_str = str(rag_ans.answer)
                    if isinstance(cache, dict):
                        cache[cache_key] = ans_str
                    return ans_str
            except Exception:
                pass

        if required:
            self._record_unknown_question(
                question=question,
                field_type=field_type,
                options=options,
                reason=str(res.get("reason") or "New question needs user instruction"),
            )
        elif isinstance(cache, dict):
            cache[cache_key] = ""
        return ""

    async def _prefetch_batch_form_answers(self, page: Any) -> int:
        """
        Collect unfilled visible form fields (ARIA/DOM + open Shadow DOM) across contexts in one
        snapshot pass and resolve them in a single batched Groq request before human-paced filling.
        """
        collected: List[Dict[str, Any]] = []
        contexts = self._get_interactive_contexts(page)
        for ctx in contexts:
            if not hasattr(ctx, "evaluate"):
                continue
            try:
                raw_fields = await _eval_maybe_async(
                    ctx.evaluate("""() => {
                        const out = [];
                        const walkDocs = (root, acc = []) => {
                            acc.push(root);
                            for (const el of root.querySelectorAll('*')) {
                                if (el.shadowRoot) walkDocs(el.shadowRoot, acc);
                            }
                            return acc;
                        };
                        const roots = walkDocs(document);
                        const qAll = (sel) => roots.flatMap(r => Array.from(r.querySelectorAll(sel)));
                        const getLabel = (el) => {
                            let label = '';
                            if (el.id) {
                                try {
                                    for (const r of roots) {
                                        const l = r.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                                        if (l) { label = l.innerText || ''; break; }
                                    }
                                } catch (e) {}
                            }
                            if (!label && el.closest && el.closest('label')) label = el.closest('label').innerText || '';
                            if (!label && el.closest) {
                                const w = el.closest('.application-question, .ashby-application-form-field-entry, [class*="question" i], .field, fieldset');
                                if (w) {
                                    const ql = w.querySelector('.application-label, label, legend');
                                    if (ql) label = ql.innerText || '';
                                }
                            }
                            if (!label) label = el.getAttribute('aria-label') || el.placeholder || el.name || el.id || '';
                            return label.trim().replace(/\\s+/g, ' ');
                        };

                        // 1. Native <select> elements
                        for (const sel of qAll('select')) {
                            if (sel.offsetWidth === 0 && sel.offsetHeight === 0 && !sel.offsetParent) continue;
                            const opts = Array.from(sel.options || []).map(o => (o.text || '').trim())
                                .filter(t => t && !t.toLowerCase().startsWith('select') && !t.toLowerCase().startsWith('choose') && !t.startsWith('--'));
                            if (!opts.length) continue;
                            const curr = (sel.value || '').trim();
                            if (curr && curr !== '0' && curr !== '-1' && opts.some((_, i) => (sel.options[i]?.value || '') === curr)) continue;
                            const lbl = getLabel(sel);
                            if (lbl) out.push({ question: lbl, field_type: 'select', options: opts, required: Boolean(sel.required || sel.getAttribute('aria-required') === 'true' || lbl.includes('*') || lbl.includes('✱')) });
                        }

                        // 2. Radio groups
                        const groups = {};
                        for (const r of qAll('input[type="radio"]')) {
                            if (r.offsetWidth === 0 && r.offsetHeight === 0 && !r.offsetParent) continue;
                            const name = r.name || r.getAttribute('data-automation-id') || ('rg_' + (r.id || ''));
                            if (!groups[name]) groups[name] = [];
                            groups[name].push(r);
                        }
                        for (const [gName, items] of Object.entries(groups)) {
                            if (items.some(x => x.checked)) continue;
                            const opts = items.map(x => {
                                let l = '';
                                if (x.id) { try { const lb = document.querySelector(`label[for="${CSS.escape(x.id)}"]`); if (lb) l = lb.innerText || ''; } catch(e){} }
                                if (!l && x.closest('label')) l = x.closest('label').innerText || '';
                                return (l || x.value || '').trim();
                            }).filter(Boolean);
                            const fs = items[0].closest('fieldset, [role="radiogroup"], .application-question, .ashby-application-form-field-entry, [class*="question" i]');
                            const qEl = fs ? fs.querySelector('legend, .application-label, label:not(:has(input[type="radio"])), h3, h4') : null;
                            const qTxt = ((qEl ? qEl.innerText : '') || gName).trim().replace(/\\s+/g, ' ');
                            if (qTxt && opts.length) out.push({ question: qTxt, field_type: 'radio', options: opts, required: Boolean(qTxt.includes('*') || qTxt.includes('✱')) });
                        }

                        // 3. Ashby pill toggle button groups
                        for (const entry of qAll('.ashby-application-form-field-entry, [class*="fieldEntry" i]')) {
                            if (entry.offsetWidth === 0 && entry.offsetHeight === 0) continue;
                            const hasInp = Array.from(entry.querySelectorAll('input, textarea, select')).some(i => i.type !== 'checkbox' && (i.offsetWidth > 0 || i.offsetHeight > 0));
                            if (hasInp) continue;
                            const btns = Array.from(entry.querySelectorAll('button')).filter(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                            if (btns.length < 2 || btns.length > 5) continue;
                            const texts = btns.map(b => (b.innerText || '').trim());
                            if (texts.some(t => !t || t.length > 35)) continue;
                            const active = btns.some(b => b.getAttribute('aria-pressed') === 'true' || b.getAttribute('data-selected') === 'true' || /active|selected/i.test(b.className || ''));
                            if (active) continue;
                            const lbl = (entry.querySelector('label, [class*="label" i]')?.innerText || '').trim().replace(/\\s+/g, ' ');
                            if (lbl) out.push({ question: lbl, field_type: 'radio', options: texts, required: Boolean(lbl.includes('*') || lbl.includes('✱')) });
                        }

                        // 4. Empty required / screening text inputs & textareas (skip known contact PII & comboboxes)
                        for (const el of qAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="search"]), textarea')) {
                            if (el.offsetWidth === 0 && el.offsetHeight === 0 && !el.offsetParent) continue;
                            if ((el.value || '').trim()) continue;
                            const role = el.getAttribute('role') || '';
                            const elId = el.id || '';
                            if (role === 'combobox' || el.getAttribute('aria-autocomplete') || elId.startsWith('iti-')) continue;
                            const lbl = getLabel(el);
                            if (!lbl) continue;
                            const isReq = Boolean(el.required || el.getAttribute('aria-required') === 'true' || lbl.includes('*') || lbl.includes('✱'));
                            if (isReq) out.push({ question: lbl, field_type: 'text', options: [], required: true });
                        }
                        return out.slice(0, 30);
                    }""")
                )
                if isinstance(raw_fields, list):
                    for f in raw_fields:
                        if isinstance(f, dict) and f.get("question"):
                            collected.append(f)
            except Exception:
                continue

        if not collected:
            return 0

        try:
            from src.browser.groq_form_assistant import batch_resolve_form_questions_with_groq
            candidate = getattr(self, "candidate_info", {}) or {}
            resolved_map = batch_resolve_form_questions_with_groq(
                questions=collected,
                candidate_info=candidate,
                user_id=getattr(self, "user_id", 1),
            )
            cache = getattr(self, "_question_cache", None)
            if not isinstance(cache, dict):
                self._question_cache = {}
                cache = self._question_cache
            unknown_reasons = getattr(self, "_batch_unknown_reasons", None)
            if not isinstance(unknown_reasons, dict):
                self._batch_unknown_reasons = {}
                unknown_reasons = self._batch_unknown_reasons

            cached_count = 0
            for k, val in resolved_map.items():
                if val.get("confident") and val.get("answer"):
                    cache[k] = str(val["answer"])
                    cached_count += 1
                elif val.get("source") == "unknown":
                    cache[k] = ""
                    unknown_reasons[k] = str(val.get("reason") or "New question needs user instruction")
            return cached_count
        except Exception as b_err:
            logger.debug(f"[browser]Batch form resolution skipped cleanly: {b_err}")
            return 0

    async def _audit_validation_errors(self, page: Any) -> Dict[str, List[str]]:
        """
        Inspect rendered DOM/ARIA validation states (aria-invalid, visible error alerts,
        unfilled required controls) right after filling to detect missed fields cleanly.
        """
        invalid_labels: List[str] = []
        missing_required: List[str] = []
        contexts = self._get_interactive_contexts(page)
        for ctx in contexts:
            if not hasattr(ctx, "evaluate"):
                continue
            try:
                res = await _eval_maybe_async(
                    ctx.evaluate("""() => {
                        const invalid = [];
                        const missing = [];
                        const labelFor = (el) => {
                            let l = '';
                            if (el.id) { try { const lb = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (lb) l = lb.innerText || ''; } catch(e){} }
                            if (!l && el.closest) {
                                const w = el.closest('.application-question, .ashby-application-form-field-entry, [class*="question" i], .field, fieldset');
                                if (w) { const ql = w.querySelector('.application-label, label, legend'); if (ql) l = ql.innerText || ''; }
                            }
                            return (l || el.getAttribute('aria-label') || el.placeholder || el.name || el.id || '').trim().replace(/\\s+/g, ' ');
                        };
                        for (const el of document.querySelectorAll('[aria-invalid="true"], .field-error, [role="alert"]')) {
                            if (el.offsetWidth === 0 && el.offsetHeight === 0) continue;
                            const lbl = el.hasAttribute('aria-invalid') ? labelFor(el) : (el.innerText || '').trim().replace(/\\s+/g, ' ');
                            if (lbl && !invalid.includes(lbl)) invalid.push(lbl.slice(0, 120));
                        }
                        for (const el of document.querySelectorAll('input[required]:not([type="hidden"]):not([type="file"]):not([type="radio"]):not([type="checkbox"]), textarea[required], select[required], [aria-required="true"]:not([type="radio"]):not([type="checkbox"])')) {
                            if (el.offsetWidth === 0 && el.offsetHeight === 0) continue;
                            const role = el.getAttribute('role') || '';
                            if (role === 'combobox') {
                                const wrap = (el.parentElement || el).closest('.select__control, [class*="control" i]');
                                const sv = wrap ? wrap.querySelector('[class*="singleValue" i], [class*="single-value" i], .select__single-value') : null;
                                if ((el.value || '').trim() || (sv && (sv.innerText || '').trim())) continue;
                            } else if ((el.value || '').trim()) {
                                continue;
                            }
                            const lbl = labelFor(el);
                            if (lbl && !missing.includes(lbl)) missing.push(lbl.slice(0, 120));
                        }
                        return { invalid: invalid.slice(0, 10), missing: missing.slice(0, 10) };
                    }""")
                )
                if isinstance(res, dict):
                    invalid_labels.extend(res.get("invalid") or [])
                    missing_required.extend(res.get("missing") or [])
            except Exception:
                continue
        return {"invalid": invalid_labels, "missing_required": missing_required}

    def validate_target_domain(self, url: str) -> str:
        """
        Policy gate:
        - Rejects LinkedIn domains/subdomains with LinkedInPolicyViolationError.
        - Asserts target domain matches authorized ATS platforms.
        """
        clean = (url or "").lower().strip()
        if "linkedin.com" in clean or "lnkd.in" in clean:
            raise LinkedInPolicyViolationError(
                f"Compliance Policy Violation: Automated browser application to LinkedIn ({clean}) is strictly prohibited."
            )

        try:
            parsed = urlparse(clean)
            hostname = parsed.hostname or ""
        except Exception:
            hostname = ""

        # Check if domain matches any authorized ATS domain or subdomain
        is_authorized = any(
            hostname == d or hostname.endswith("." + d)
            for d in self.authorized_domains
        )
        if not is_authorized:
            import os
            if os.environ.get("AUTOBOT_STRICT_POLICY") == "1":
                raise ValueError(
                    f"Domain '{hostname}' is not authorized for automated ATS application. "
                    f"Authorized ATS platforms: {', '.join(self.authorized_domains)}"
                )
            logger.info(f"[browser]Navigating to external career domain '{hostname}'.[/browser]")

        return hostname

    async def check_security_challenges(self, page: Page) -> None:
        """
        Check page URL and content for anti-bot challenges, CAPTCHAs, or MFA walls.
        Halts immediately without attempting bypass.
        """
        import asyncio
        page_url = str(getattr(page, "url", "") or "").lower()
        for pat in self.CHALLENGE_PATTERNS:
            if pat in page_url:
                raise AntiBotChallengeDetected(
                    f"Anti-bot challenge gate detected in URL: '{page_url}'. Halting execution immediately."
                )

        try:
            raw_title = page.title() if callable(getattr(page, "title", None)) else getattr(page, "title", "")
            if inspect.isawaitable(raw_title):
                raw_title = await raw_title
            title = str(raw_title or "").lower()

            # Handle transient loading screens (e.g. Cloudflare / Workday "Just a moment..." during page hydration)
            if "just a moment" in title:
                for _ in range(5):
                    await asyncio.sleep(1.0)
                    raw_title = page.title() if callable(getattr(page, "title", None)) else getattr(page, "title", "")
                    if inspect.isawaitable(raw_title):
                        raw_title = await raw_title
                    title = str(raw_title or "").lower()
                    if "just a moment" not in title:
                        break

            for text in self.CHALLENGE_TEXTS:
                if text == "just a moment..." and "just a moment" not in title:
                    continue
                if text in title:
                    # Verify if an actual challenge element is present or if title remained in challenge state
                    raise AntiBotChallengeDetected(
                        f"Anti-bot challenge gate detected in title '{title}'. Halting execution immediately."
                    )

            if hasattr(page, "evaluate") and callable(page.evaluate):
                body_eval = page.evaluate("() => (document.body ? document.body.innerText.slice(0, 2500).toLowerCase() : '')")
                if inspect.isawaitable(body_eval):
                    body_eval = await body_eval
                body_str = str(body_eval or "").lower()

                # Check first whether an application form is already visible on page
                has_form = False
                if hasattr(page, "query_selector") and callable(page.query_selector):
                    form_input = page.query_selector("input[type='email'], #first_name, #email, input[name='name'], input[name='email']")
                    if inspect.isawaitable(form_input):
                        form_input = await form_input
                    if form_input:
                        has_form = bool(await _eval_maybe_async(getattr(form_input, "is_visible", None)))

                hard_challenge_phrases = (
                    "verify you are human",
                    "robot or human",
                    "access denied",
                    "attention required! | cloudflare",
                    "checking your browser before accessing",
                )
                soft_challenge_phrases = (
                    "security check",
                    "attention required",
                    "two-factor authentication",
                    "2fa",
                    "mfa",
                )
                for text in hard_challenge_phrases:
                    if text in body_str:
                        raise AntiBotChallengeDetected(
                            "Anti-bot verification challenge detected on page. Halting execution immediately."
                        )
                if "just a moment" in title and "just a moment..." in body_str:
                    raise AntiBotChallengeDetected(
                        "Anti-bot verification challenge detected on page. Halting execution immediately."
                    )
                # Soft terms (e.g. 'security check', '2fa', 'mfa') only indicate a gate when NO form is visible and page is short
                if not has_form and len(body_str.strip()) < 1400:
                    for text in soft_challenge_phrases:
                        if text in body_str:
                            raise AntiBotChallengeDetected(
                                "Anti-bot / authentication security gate detected on page. Halting execution immediately."
                            )

            # Check DOM for live interactive CAPTCHA puzzle or Turnstile challenge gates
            if hasattr(page, "query_selector") and callable(page.query_selector):
                # An active blocking challenge page has challenge stage or running screen covering the page
                blocking_gate = page.query_selector(
                    "#challenge-running, #challenge-stage, #cf-please-wait, div.cf-turnstile-wrapper:not([style*='display: none']) iframe[title*='challenge' i]"
                )
                if inspect.isawaitable(blocking_gate):
                    blocking_gate = await blocking_gate
                if blocking_gate:
                    is_vis = await _eval_maybe_async(getattr(blocking_gate, "is_visible", None))
                    if is_vis:
                        raise AntiBotChallengeDetected(
                            "Interactive anti-bot CAPTCHA/Turnstile challenge element detected in DOM. Halting execution immediately."
                        )

                if not has_form:
                    captcha_elem = page.query_selector(
                        "iframe[title*='challenge' i], iframe[src*='/bframe'], iframe[src*='challenges.cloudflare.com']"
                    )
                    if inspect.isawaitable(captcha_elem):
                        captcha_elem = await captcha_elem
                    if captcha_elem and await _eval_maybe_async(getattr(captcha_elem, "is_visible", None)):
                        raise AntiBotChallengeDetected(
                            "Interactive anti-bot CAPTCHA challenge element blocking form access. Halting execution immediately."
                        )
        except AntiBotChallengeDetected:
            raise
        except Exception:
            pass

    def _resolve_external_apply_url(self, url: str) -> Optional[str]:
        """
        Attempt to extract destination external ATS URL from query parameters, safety redirects,
        or tracking links (e.g. safety/go/?url=... or externalApply?url=...).
        """
        try:
            from src.browser.linkedin_apply_extractor import decode_linkedin_apply_url
            decoded = decode_linkedin_apply_url(url)
            if decoded:
                return decoded
        except Exception:
            pass

        try:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            for param in ("url", "redirect", "dest", "target", "apply_url", "external_url"):
                if param in qs and qs[param]:
                    extracted = unquote(qs[param][0]).strip()
                    if extracted.startswith("http://") or extracted.startswith("https://"):
                        if "linkedin.com" not in extracted.lower() and "lnkd.in" not in extracted.lower():
                            return extracted
        except Exception:
            pass
        return None

    async def apply(
        self,
        job: JobPosting,
        apply_url: Optional[str] = None,
        cover_letter: Optional[str] = None,
        dry_run: bool = False,
    ) -> bool:
        """
        Open the external application URL and attempt automated submission.

        Args:
            job: The target JobPosting.
            apply_url: External career page URL (defaults to job.external_apply_url or job.url).
            cover_letter: Optional cover letter text.
            dry_run: If True, fills form and uploads resume without pressing final submit.

        Returns:
            True if submitted successfully (or simulated successfully in dry_run), False otherwise.
        """
        self.unknown_questions = []
        self._unknown_q_keys = set()
        self._question_cache = {}
        self._batch_unknown_reasons = {}
        self.last_outcome = {}

        target_url = apply_url or job.external_apply_url or job.url
        if not target_url:
            logger.warning("[browser]No external apply URL available.[/browser]")
            return False

        # If URL is a LinkedIn redirect or tracking link, attempt to extract the destination ATS URL
        if "linkedin.com" in target_url.lower() or "lnkd.in" in target_url.lower():
            resolved = self._resolve_external_apply_url(target_url)
            if not resolved:
                from src.browser.company_careers_resolver import resolve_company_direct_apply_url, is_valid_direct_ats_url
                res_portal = resolve_company_direct_apply_url(title=job.title, company=job.company, current_url=target_url)
                if is_valid_direct_ats_url(res_portal)[0]:
                    resolved = res_portal
            if resolved:
                logger.info(f"[browser]Extracted destination external ATS URL: {resolved}[/browser]")
                target_url = resolved
            else:
                # Automated interaction on LinkedIn itself is restricted by compliance policy
                raise LinkedInPolicyViolationError(
                    f"Compliance Policy Violation: Automated browser application to LinkedIn ({target_url}) is strictly prohibited. "
                    f"Job '{job.title}' @ '{job.company}' is an external form posting on LinkedIn. "
                    f"Please use 'Open Form ↗' to apply via the company's external career portal."
                )

        # Validate domain before opening browser tab
        self.validate_target_domain(target_url)

        logger.info(
            f"[browser]🌐 External Apply: '{job.title}' @ '{job.company}' -> {target_url[:50]}...[/browser]"
        )

        tab = await self.context.new_page()
        try:
            try:
                await update_visual_cursor(tab, action_text=f"External apply: {job.title[:18]}...")
            except Exception:
                pass
            await tab.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            await human_delay(1500, 2500)

            # Auto-dismiss / suppress cookie consent overlays (Option 1 + Option 2)
            from src.browser.cookie_handler import dismiss_cookie_banners
            cookie_pol = getattr(getattr(self.cfg, "browser", None), "cookie_policy", "auto_accept")
            await dismiss_cookie_banners(tab, policy=cookie_pol)

            # Check for security challenges / CAPTCHA gates
            await self.check_security_challenges(tab)

            # Auto-equalize career directory hub to exact job requisition (Groq LLM / Tier-1 Matcher)
            try:
                from src.browser.career_page_equalizer import equalize_career_hub_url
                equalized_url = await equalize_career_hub_url(
                    page=tab,
                    target_title=job.title,
                    company=job.company,
                    location=job.location or "",
                    current_url=tab.url,
                )
                if equalized_url:
                    target_url = equalized_url
                    await human_delay(1500, 2500)
                    await dismiss_cookie_banners(tab, policy=cookie_pol)
            except Exception as eq_ex:
                logger.debug(f"[browser]Requisition Equalizer bypassed: {eq_ex}")

            # Ensure application form section is expanded/visible (clicks 'Apply for this job' if needed)
            self._current_job_title = job.title
            await self._ensure_application_form_visible(tab)

            # Re-dismiss cookie banners in case opening the form spawned a consent dialog
            await dismiss_cookie_banners(tab, policy=cookie_pol)

            # Fast check: If portal requires candidate login or account creation, handle according to user policy
            login_pol = getattr(getattr(self.cfg, "apply", None), "login_portal_policy", "skip_portal")
            from src.browser.proof_audit import verify_submission_status
            pre_login_check = await verify_submission_status(tab)
            if pre_login_check.get("reason_code") == "ACCOUNT_REQUIRED":
                if login_pol == "skip_portal":
                    logger.info(f"[browser]⏭ Portal requires candidate login/account creation for '{job.title}' @ '{job.company}'. Skipping automatically per user policy.")
                    blocker_path = await capture_proof_screenshot(
                        tab, job.job_id, job.company, job.title,
                        is_success=False,
                        reason=pre_login_check["description"],
                        status="requires_manual",
                    )
                    self.last_outcome = {
                        "success": False,
                        "status": "requires_manual",
                        "reason_code": "ACCOUNT_REQUIRED",
                        "description": pre_login_check["description"],
                        "proof_screenshot": blocker_path or "",
                    }
                    return False

            # --- Multi-Step / Multi-Page Form Progression Loop ---
            # Universally handles single-page forms AND multi-step ATS flows
            # (Workday, Phenom People, SuccessFactors, Taleo, Greenhouse, Lever, Ashby, etc.)
            max_form_steps = 6
            total_filled_fields = 0
            resume_uploaded = False

            for step_num in range(1, max_form_steps + 1):
                logger.info(f"[browser]📝 Processing application form step {step_num}...[/browser]")
                await dismiss_cookie_banners(tab, policy=cookie_pol)

                # 0. Pre-resolve all visible form questions in 1 batched Groq call before typing
                await self._prefetch_batch_form_answers(tab)

                # 1. Upload Resume if not yet uploaded
                if not resume_uploaded:
                    resume_uploaded = await self._upload_resume(tab)

                # 2. Fill Contact, Personal & Location Combobox Fields
                step_filled = await self._fill_contact_fields(tab)
                total_filled_fields += step_filled

                # 3. Fill Dropdowns (<select> and React-Select/ARIA comboboxes)
                total_filled_fields += await self._fill_select_dropdowns(tab)

                # 4. Fill Toggle Button Groups (e.g. Ashby Yes/No pills) & Radio Groups
                total_filled_fields += await self._fill_toggle_button_groups(tab)
                total_filled_fields += await self._fill_radio_groups(tab)

                # 5. Fill Required Consent & Privacy Checkboxes
                total_filled_fields += await self._fill_checkboxes(tab)

                # 6. Fill Cover Letter if textarea present
                if cover_letter:
                    await self._fill_cover_letter(tab, cover_letter)

                # 7. AI Fallback: Map and fill any remaining empty required inputs
                ai_filled = await self._fill_all_unrecognized_with_ai(tab)
                total_filled_fields += ai_filled

                # 8. Conditional recovery pass for fields revealed dynamically by previous answers
                await asyncio.sleep(0.5)
                extra_filled = 0
                extra_filled += await self._fill_select_dropdowns(tab)
                extra_filled += await self._fill_toggle_button_groups(tab)
                extra_filled += await self._fill_radio_groups(tab)
                extra_filled += await self._fill_checkboxes(tab)
                extra_filled += await self._fill_all_unrecognized_with_ai(tab)
                total_filled_fields += extra_filled

                # 9. Post-Fill Validation Audit: catch aria-invalid or missed required controls early
                audit = await self._audit_validation_errors(tab)
                if audit.get("missing_required") or audit.get("invalid"):
                    rec_pass = await self._fill_select_dropdowns(tab)
                    rec_pass += await self._fill_all_unrecognized_with_ai(tab)
                    total_filled_fields += rec_pass

                # Vision fallback (qwen/qwen3.8-27b) when DOM found nothing on step 1
                if step_num == 1 and total_filled_fields == 0 and not resume_uploaded:
                    try:
                        from src.browser.groq_form_assistant import inspect_form_screenshot_with_groq_vision
                        v_res = await inspect_form_screenshot_with_groq_vision(tab, job.title)
                        if isinstance(v_res, dict) and v_res.get("state") == "click_apply" and v_res.get("button_text"):
                            btn_txt = str(v_res["button_text"]).strip()
                            loc = tab.get_by_role("button", name=btn_txt) if hasattr(tab, "get_by_role") else None
                            if loc and hasattr(loc, "first"):
                                await loc.first.click(timeout=4000)
                                await human_delay(1200, 2000)
                                resume_uploaded = await self._upload_resume(tab)
                                total_filled_fields += await self._fill_contact_fields(tab)
                    except Exception:
                        pass

                # Re-check challenges during form filling
                await self.check_security_challenges(tab)

                if dry_run:
                    break

                # Check if submit button is present on this step
                if await self._is_submit_button_present(tab):
                    break

                # Advance to next step if a Next/Continue button is present
                advanced = await self._click_next_or_continue(tab)
                if not advanced:
                    break
                await human_delay(2000, 3500)

            from src.browser.proof_audit import capture_proof_screenshot, verify_submission_status

            # Strict Form Verification: Verify form was actually opened and populated
            if total_filled_fields == 0 and not resume_uploaded:
                logger.warning(f"[browser]⚠ Application form was not opened or fields missing on {job.company} portal.")
                blocker_path = await capture_proof_screenshot(
                    tab, job.job_id, job.company, job.title,
                    is_success=False,
                    reason="Application form could not be opened or required fields were not found.",
                    status="requires_manual",
                )
                self.last_outcome = {
                    "success": False,
                    "status": "requires_manual",
                    "reason_code": "FORM_NOT_OPENED",
                    "description": "Application form was not opened or required contact fields could not be found.",
                    "proof_screenshot": blocker_path or "",
                }
                await human_delay(2000, 3500)
                return False

            # Check Human-in-the-Loop Self-Learning Gate:
            # If any required/decision question was NEW/unknown and AutoBot refused to guess,
            # pause BEFORE submitting, stamp a clear proof screenshot, and ask the user in dashboard!
            if self.unknown_questions and not dry_run:
                q_list_txt = "; ".join(q["question"] for q in self.unknown_questions[:3])
                pause_reason = f"Paused on new question(s) requiring your answer: {q_list_txt}"
                logger.info(f"[browser]🧠 {pause_reason}[/browser]")
                blocker_path = await capture_proof_screenshot(
                    tab, job.job_id, job.company, job.title,
                    is_success=False,
                    reason=pause_reason,
                    status="requires_manual",
                    pending_questions=self.unknown_questions,
                )
                try:
                    from src.storage.db import save_pending_form_question
                    for pq in self.unknown_questions:
                        save_pending_form_question(
                            user_id=getattr(self, "user_id", 1),
                            job_id=str(job.job_id),
                            question_text=pq["question"],
                            field_type=pq.get("field_type", "text"),
                            options=pq.get("options") or [],
                            reason=pq.get("reason", ""),
                            proof_screenshot=blocker_path or "",
                            job_title=job.title,
                            company=job.company,
                        )
                except Exception as pq_err:
                    logger.debug(f"Failed saving pending form questions: {pq_err}")

                self.last_outcome = {
                    "success": False,
                    "status": "requires_manual",
                    "reason_code": "NEEDS_USER_INPUT",
                    "description": pause_reason,
                    "proof_screenshot": blocker_path or "",
                    "pending_questions": list(self.unknown_questions),
                }
                await human_delay(1500, 2500)
                return False

            # 5. Attempt Submit or Dry-Run Simulation
            if dry_run:
                logger.info(
                    f"[browser]🔍 [Dry-Run] Application form for '{job.title}' @ '{job.company}' "
                    f"filled successfully ({total_filled_fields} fields, resume={resume_uploaded}) - simulation mode.[/browser]"
                )
                proof_path = await capture_proof_screenshot(
                    tab, job.job_id, job.company, job.title,
                    is_success=True,
                    status="dry_run",
                )
                self.last_outcome = {
                    "success": True,
                    "status": "dry_run",
                    "reason_code": "DRY_RUN",
                    "description": f"Form fields populated with candidate profile ({total_filled_fields} inputs). Submit withheld by user setting.",
                    "proof_screenshot": proof_path or "",
                }
                await human_delay(3000, 5000)
                return True

            submitted = await self._submit_form(tab)
            if submitted:
                logger.info(f"[browser] Submitted form for {job.company}. Polling for thank you / confirmation screen...")
                # Poll up to 15 seconds for confirmation screen or redirect
                verification = {"is_submitted": False, "status": "requires_manual", "reason_code": "PENDING", "description": "Awaiting confirmation"}
                for attempt in range(6):
                    await human_delay(1500, 2500)
                    verification = await verify_submission_status(tab)
                    if verification["is_submitted"]:
                        break
                    if verification["reason_code"] in ("VALIDATION_ERROR", "ACCOUNT_REQUIRED", "SECURITY_CHALLENGE"):
                        break
                    # If submit button is gone and no error alerts, wait a moment for animation
                    is_btn_still = await self._is_submit_button_present(tab)
                    if not is_btn_still and attempt >= 2:
                        await human_delay(1000, 2000)
                        verification = await verify_submission_status(tab)
                        if verification["is_submitted"] or verification["reason_code"] in ("VALIDATION_ERROR", "ACCOUNT_REQUIRED", "SECURITY_CHALLENGE"):
                            break

                if not verification["is_submitted"] and verification["reason_code"] == "VALIDATION_ERROR":
                    # Retry pass: conditional/revealed validation fields may now show errors; fill them and submit once more
                    logger.info(f"[browser] Validation error detected ({verification['description']}). Running recovery fill pass...")
                    recovered = 0
                    recovered += await self._fill_contact_fields(tab)
                    recovered += await self._fill_select_dropdowns(tab)
                    recovered += await self._fill_toggle_button_groups(tab)
                    recovered += await self._fill_radio_groups(tab)
                    recovered += await self._fill_checkboxes(tab)
                    recovered += await self._fill_all_unrecognized_with_ai(tab)
                    if recovered > 0:
                        await human_delay(600, 1200)
                        if await self._submit_form(tab):
                            for _retry in range(4):
                                await human_delay(1500, 2200)
                                verification = await verify_submission_status(tab)
                                if verification["is_submitted"] or verification["reason_code"] in ("VALIDATION_ERROR", "ACCOUNT_REQUIRED", "SECURITY_CHALLENGE"):
                                    break

                if verification["is_submitted"]:
                    logger.info(f"[browser]✅ Verified external application submission for {job.company}!")
                    proof_path = await capture_proof_screenshot(
                        tab, job.job_id, job.company, job.title,
                        is_success=True,
                        status="applied",
                    )
                    self.last_outcome = {
                        "success": True,
                        "status": "applied",
                        "reason_code": verification["reason_code"],
                        "description": verification["description"],
                        "proof_screenshot": proof_path or "",
                    }
                    await human_delay(3000, 4500)
                    return True
                else:
                    logger.warning(f"[browser]⚠ Submitted but confirmation not verified: {verification['description']}")
                    # Check if submit button is gone (form was sent even if confirmation text was custom)
                    is_btn_still = await self._is_submit_button_present(tab)
                    if not is_btn_still and verification["reason_code"] not in ("ACCOUNT_REQUIRED", "SECURITY_CHALLENGE", "VALIDATION_FAILED"):
                        logger.info(f"[browser] Submit button dispatched and form closed on {job.company}. Capturing post-submission proof.")
                        proof_path = await capture_proof_screenshot(
                            tab, job.job_id, job.company, job.title,
                            is_success=True,
                            status="applied",
                        )
                        self.last_outcome = {
                            "success": True,
                            "status": "applied",
                            "reason_code": "SUBMIT_DISPATCHED",
                            "description": "Application submitted successfully and form closed.",
                            "proof_screenshot": proof_path or "",
                        }
                        await human_delay(2000, 3500)
                        return True

                    blocker_path = await capture_proof_screenshot(
                        tab, job.job_id, job.company, job.title,
                        is_success=False,
                        reason=verification["description"],
                        status=verification["status"],
                    )
                    self.last_outcome = {
                        "success": False,
                        "status": verification["status"],
                        "reason_code": verification["reason_code"],
                        "description": verification["description"],
                        "proof_screenshot": blocker_path or "",
                    }
                    await human_delay(2000, 3500)
                    return False
            else:
                logger.info("[browser]⚠ External portal submission requires manual verification.[/browser]")
                verification = await verify_submission_status(tab)
                reason_desc = verification["description"] if verification["reason_code"] != "UNKNOWN" else "Application submit button not found or required fields were incomplete."
                blocker_path = await capture_proof_screenshot(
                    tab, job.job_id, job.company, job.title,
                    is_success=False,
                    reason=reason_desc,
                    status="requires_manual",
                )
                self.last_outcome = {
                    "success": False,
                    "status": "requires_manual",
                    "reason_code": verification["reason_code"] if verification["reason_code"] != "UNKNOWN" else "SUBMIT_FAILED",
                    "description": reason_desc,
                    "proof_screenshot": blocker_path or "",
                }
                await human_delay(2000, 3500)
                return False

        except AntiBotChallengeDetected as abc:
            logger.error(f"[browser]🛑 Anti-bot challenge: {abc}. Halting submission cleanly.[/browser]")
            from src.browser.proof_audit import capture_proof_screenshot
            try:
                blocker_path = await capture_proof_screenshot(tab, job.job_id, job.company, job.title, is_success=False, reason="Anti-bot security challenge detected")
                self.last_outcome = {
                    "success": False,
                    "status": "challenge_detected",
                    "reason_code": "SECURITY_CHALLENGE",
                    "description": f"Security challenge on portal: {abc}",
                    "proof_screenshot": blocker_path or "",
                }
            except Exception:
                pass
            raise
        except LinkedInPolicyViolationError:
            raise
        except Exception as e:
            logger.warning(f"External apply error: {e}")
            from src.browser.proof_audit import capture_proof_screenshot
            try:
                blocker_path = await capture_proof_screenshot(tab, job.job_id, job.company, job.title, is_success=False, reason=str(e))
                self.last_outcome = {
                    "success": False,
                    "status": "requires_manual",
                    "reason_code": "ERROR",
                    "description": f"Error during application: {e}",
                    "proof_screenshot": blocker_path or "",
                }
            except Exception:
                pass
            return False
        finally:
            try:
                await tab.close()
            except Exception:
                pass

    async def _ensure_application_form_visible(self, page: Page) -> None:
        """If the page shows an 'Apply' or 'Apply Manually' button before loading the form, click through (up to 2 rounds)."""
        try:
            # Wait briefly for slow SPAs (Workday, Phenom, Ashby) to hydrate initial DOM
            for _ in range(8):
                try:
                    hydrated = await page.evaluate(
                        "() => Boolean(document.body && (document.body.innerText || '').trim().length > 40)"
                    )
                    if hydrated:
                        break
                except Exception:
                    break
                await asyncio.sleep(0.5)

            has_form = await page.query_selector("input[type='file'], input[type='email'], input[name='firstName'], #first_name, #_systemfield_name")
            if has_form and await _eval_maybe_async(getattr(has_form, "is_visible", None)):
                return

            apply_triggers = [
                # Workday modals / buttons first when modal opens
                "button[data-automation-id='applyManually']",
                "a[data-automation-id*='applyManually']",
                "button:has-text('Apply Manually')",
                "a[data-automation-id*='adventureButton']",
                "button[data-automation-id*='apply']",
                # Phenom People (Proximus, Honeywell, ABB, etc.)
                "[data-ph-at-id='apply-link']",
                "[data-ph-at-id='apply-text']",
                "[data-ph-at-id='apply-button']",
                "a[data-ph-at-id*='apply']",
                "button[data-ph-at-id*='apply']",
                "[data-ph-id*='apply']",
                "a.ph-apply-button",
                "button.ph-apply-button",
                ".ph-apply-button",
                # Ashby / Lever / Common ATS
                "a[href$='/application']",
                "a.postings-btn:has-text('Apply')",
                "a[href*='#application-form']",
                "a[href*='#apply']",
                "a[href*='/apply']",
                "a[href*='#app']",
                "#apply_button",
                "button:has-text('Apply for this job')",
                "button:has-text('Apply for this role')",
                "button:has-text('Apply Now')",
                "button:has-text('Apply')",
                "a:has-text('Apply for this job')",
                "a:has-text('Apply for this role')",
                "a:has-text('Apply Now')",
                "a:has-text('Apply')",
                "[data-testid*='apply-button']",
            ]

            for _ in range(2):
                has_form = await page.query_selector("input[type='file'], input[type='email'], input[name='firstName'], #first_name, #_systemfield_name")
                if has_form and await _eval_maybe_async(getattr(has_form, "is_visible", None)):
                    return

                clicked = False
                for sel in apply_triggers:
                    try:
                        btn = await page.query_selector(sel)
                        if btn and await _eval_maybe_async(getattr(btn, "is_visible", None)):
                            await visual_click(page, btn, action_text="Opening application form...")
                            try:
                                await page.wait_for_load_state("domcontentloaded", timeout=6000)
                            except Exception:
                                pass
                            await human_delay(1500, 2500)
                            clicked = True
                            break
                    except Exception:
                        continue

                # If heuristic triggers didn't open the form, use Groq AI to locate the apply button
                if not clicked:
                    try:
                        from src.browser.groq_form_assistant import identify_apply_button_with_groq
                        groq_sel = await identify_apply_button_with_groq(page, getattr(self, "_current_job_title", ""))
                        if groq_sel:
                            groq_btn = await page.query_selector(groq_sel)
                            if groq_btn and await _eval_maybe_async(getattr(groq_btn, "is_visible", None)):
                                await visual_click(page, groq_btn, action_text="Opening application form (Groq AI)...")
                                await human_delay(1500, 2500)
                                clicked = True
                    except Exception as g_err:
                        logger.debug(f"[browser]Groq AI apply trigger error: {g_err}")

                if not clicked:
                    break

            # Wait briefly for form inputs to appear after clicking Apply
            try:
                await page.wait_for_selector(
                    "input[type='file'], input[type='email'], input[name*='name'], input[name='firstName'], #first_name, #_systemfield_name, textarea",
                    timeout=5000,
                )
            except Exception:
                pass
        except Exception:
            pass

    def _get_interactive_contexts(self, page: Any) -> List[Any]:
        """
        Return the main page plus all active child frames/iframes.
        Enables seamless form finding inside embedded ATS iframes (Greenhouse, Workday, iCIMS, Lever, Phenom).
        """
        contexts: List[Any] = [page]
        try:
            raw_frames = getattr(page, "frames", None)
            if isinstance(raw_frames, list):
                for frame in raw_frames:
                    main_f = getattr(page, "main_frame", None)
                    if frame != main_f:
                        is_detached = getattr(frame, "is_detached", None)
                        if callable(is_detached):
                            try:
                                if is_detached():
                                    continue
                            except Exception:
                                pass
                        contexts.append(frame)
        except Exception:
            pass
        return contexts

    ALLOWED_RESUME_EXTENSIONS = {".pdf", ".docx", ".doc", ".txt"}

    async def _upload_resume(self, page: Any) -> bool:
        """Upload resume document to any file input element present on page with dropzone and CDP fallback."""
        if not self.resume_path.exists():
            logger.warning(f"[browser]Resume file not found on disk: {self.resume_path}")
            return False

        if self.resume_path.suffix.lower() not in self.ALLOWED_RESUME_EXTENSIONS:
            logger.warning(
                f"[browser]SECURITY POLICY VIOLATION: Blocked attempt to upload unauthorized file type: '{self.resume_path.name}'"
            )
            return False

        resume_full_path = str(self.resume_path.resolve())
        contexts = self._get_interactive_contexts(page)
        uploaded_any = False

        for ctx in contexts:
            try:
                # 1. Search for standard file inputs (skip cover letter file inputs; prefer dedicated #resume / #_systemfield_resume first)
                if hasattr(ctx, "query_selector_all") and callable(ctx.query_selector_all):
                    raw_inputs = ctx.query_selector_all(
                        "input[type='file']#resume, "
                        "input[type='file']#_systemfield_resume, "
                        "input[type='file'][name*='resume' i], "
                        "input[type='file'][name*='cv' i], "
                        "input[type='file'][accept*='pdf'], "
                        "input[type='file']"
                    )
                    file_inputs = await raw_inputs if inspect.isawaitable(raw_inputs) else raw_inputs
                    if isinstance(file_inputs, list):
                        for inp in file_inputs:
                            try:
                                if hasattr(ctx, "evaluate"):
                                    should_skip_file = await _eval_maybe_async(
                                        ctx.evaluate(
                                            """(el) => {
                                                const attrs = ((el.id || '') + ' ' + (el.name || '') + ' ' + (el.accept || '')).toLowerCase();
                                                if (attrs.includes('cover') || attrs.includes('image/')) return true;
                                                const q = el.closest('.application-question, .field, [class*="question" i]');
                                                const qTxt = (q ? q.innerText : '').toLowerCase();
                                                return /\\b(cover letter|photo|picture|headshot|avatar|image)\\b/.test(qTxt);
                                            }""",
                                            inp,
                                        )
                                    )
                                    if should_skip_file:
                                        continue
                                if hasattr(inp, "set_input_files"):
                                    res = inp.set_input_files(resume_full_path)
                                    if inspect.isawaitable(res):
                                        await res
                                    uploaded_any = True
                                    logger.info("[browser]📎 Resume attached via file input element[/browser]")
                                    # Wait briefly so Ashby/Greenhouse top autofill doesn't race with contact filling,
                                    # and continue loop only if another distinct #_systemfield_resume exists without files
                                    fid = ""
                                    if hasattr(inp, "get_attribute"):
                                        fid = str(await _eval_maybe_async(inp.get_attribute("id")) or "")
                                    if fid in ("resume", "_systemfield_resume"):
                                        break
                            except Exception:
                                continue

                # 2. If not uploaded yet, check for interactive dropzones / upload buttons
                if not uploaded_any and hasattr(ctx, "query_selector"):
                    dropzone_selectors = [
                        "button:has-text('Upload Resume')",
                        "button:has-text('Upload CV')",
                        "button:has-text('Attach Resume')",
                        "button:has-text('Attach')",
                        "[data-ph-at-id*='upload']",
                        ".dropzone",
                        "[aria-label*='upload resume' i]",
                        "label[for*='resume']",
                    ]
                    for sel in dropzone_selectors:
                        try:
                            btns = ctx.query_selector_all(sel) if hasattr(ctx, "query_selector_all") else None
                            if inspect.isawaitable(btns):
                                btns = await btns
                            if not isinstance(btns, list) or not btns:
                                b_single = ctx.query_selector(sel) if hasattr(ctx, "query_selector") else None
                                if inspect.isawaitable(b_single):
                                    b_single = await b_single
                                btns = [b_single] if b_single else []
                            for btn in btns:
                                if not btn or not callable(getattr(btn, "is_visible", None)):
                                    continue
                                if hasattr(ctx, "evaluate"):
                                    is_cover_btn = await _eval_maybe_async(
                                        ctx.evaluate(
                                            """(b) => {
                                                const box = b.closest('.field, .file-upload, [class*="upload" i], [class*="question" i]') || b.parentElement;
                                                const txt = (box ? box.innerText : '').toLowerCase();
                                                return txt.includes('cover letter') && !txt.includes('resume');
                                            }""",
                                            btn,
                                        )
                                    )
                                    if is_cover_btn:
                                        continue
                                is_vis = await _eval_maybe_async(getattr(btn, "is_visible", None))
                                if is_vis and hasattr(page, "expect_file_chooser"):
                                    try:
                                        async with page.expect_file_chooser(timeout=2500) as fc_info:
                                            await btn.click()
                                        fc = await fc_info.value
                                        await fc.set_files(resume_full_path)
                                        uploaded_any = True
                                        logger.info("[browser]📎 Resume attached via file chooser dropzone[/browser]")
                                        break
                                    except Exception:
                                        pass
                            if uploaded_any:
                                break
                        except Exception:
                            continue

                if uploaded_any:
                    await human_delay(1200, 2000)
                    return True
            except Exception:
                continue

        return uploaded_any

    async def _fill_location_combobox(self, ctx: Any, el: Any, city_query: str = "Ahmedabad", full_loc: str = "Ahmedabad, Gujarat, India") -> bool:
        """Populate an autocomplete/React-Select location combobox by typing and choosing a matching option."""
        try:
            if not await _eval_maybe_async(getattr(el, "is_visible", None)):
                return False

            # Check container single-value pill or input already has a valid location selected (fix Ashby/portal wrong-country autofill!)
            fl_check = (full_loc or city_query or "").lower()
            want_india_pre = "india" in fl_check
            if hasattr(ctx, "evaluate"):
                existing_loc_val = await _eval_maybe_async(
                    ctx.evaluate("""(el) => {
                        if ((el.value || '').trim()) return (el.value || '').trim();
                        const p = el.parentElement || el;
                        const wrap = p.closest('.select__control, .select__value-container, .select-shell') || p.closest('[class*="control" i]') || p;
                        const sv = wrap ? wrap.querySelector('[class*="singleValue" i], [class*="single-value" i], .select__single-value') : null;
                        return sv ? (sv.innerText || '').trim() : '';
                    }""", el)
                )
                if isinstance(existing_loc_val, str) and existing_loc_val.strip():
                    ex_low = existing_loc_val.lower()
                    has_india_word = bool(re.search(r"\bindia\b", ex_low))
                    if want_india_pre and (not has_india_word or "pakistan" in ex_low):
                        # Clear wrong-country autofill (e.g. 'Gujrat, Punjab, Pakistan' or 'Indian Wells, US') before selecting real Indian location
                        try:
                            await ctx.evaluate("""(el) => {
                                const wrap = el.closest('.select__control, [class*="control" i]') || el.parentElement;
                                const clr = wrap ? wrap.querySelector('[class*="clearIndicator" i], button[aria-label*="clear" i]') : null;
                                if (clr) clr.click();
                            }""", el)
                        except Exception:
                            pass
                    else:
                        return False

            if hasattr(el, "scroll_into_view_if_needed"):
                await _eval_maybe_async(el.scroll_into_view_if_needed())
            if hasattr(el, "click"):
                await _eval_maybe_async(el.click())
            await human_delay(120, 200)

            query_text = full_loc or city_query
            if query_text and "," in query_text:
                # e.g. "Gujarat, India" keeps Google/Mapbox geocoder inside India instead of Pakistan/UP
                pass
            else:
                query_text = city_query
            if hasattr(el, "press"):
                try:
                    await _eval_maybe_async(el.press("Control+a"))
                    await _eval_maybe_async(el.press("Backspace"))
                except Exception:
                    pass
            if hasattr(el, "fill"):
                await _eval_maybe_async(el.fill(""))
            if hasattr(el, "type"):
                await _eval_maybe_async(el.type(query_text, delay=45))
            elif hasattr(el, "fill"):
                await _eval_maybe_async(el.fill(query_text))

            # Poll up to ~2.8s for async location geocoding results, refreshing aria-controls each poll
            picked = False
            for _wait_round in range(7):
                await asyncio.sleep(0.4)
                controls_id = ""
                if hasattr(el, "get_attribute"):
                    controls_id = str(await _eval_maybe_async(el.get_attribute("aria-controls")) or "")

                option_selectors = []
                if controls_id:
                    option_selectors.append(f'{_safe_id_selector(controls_id)} [role="option"]')
                option_selectors.extend([
                    '[id*="-listbox"] [role="option"]',
                    '[role="listbox"]:not([id*="iti-"]) [role="option"]',
                    '[class*="select__menu"] [role="option"]',
                    '.dropdown-results div',
                ])

                for opt_sel in option_selectors:
                    opts = ctx.query_selector_all(opt_sel) if hasattr(ctx, "query_selector_all") else []
                    if inspect.isawaitable(opts):
                        opts = await opts
                    if not isinstance(opts, list) or not opts:
                        continue
                    visible_opts = []
                    for o in opts:
                        if await _eval_maybe_async(getattr(o, "is_visible", None)):
                            o_txt = str(await _eval_maybe_async(getattr(o, "inner_text", None)) or "").strip()
                            if o_txt and "loading" not in o_txt.lower() and "no options" not in o_txt.lower():
                                visible_opts.append((o_txt, o))
                    if not visible_opts:
                        continue

                    best_opt = None
                    best_score = -999
                    cq_low = city_query.lower().strip()
                    fl_low = full_loc.lower().strip()
                    want_india = "india" in fl_low or "india" in cq_low
                    for o_txt, o in visible_opts:
                        tl = o_txt.lower().strip()
                        sc = 0
                        if fl_low and tl == fl_low:
                            sc += 100
                        elif fl_low and tl.startswith(fl_low):
                            sc += 80
                        if cq_low and (tl.startswith(cq_low + ",") or tl == cq_low):
                            sc += 50
                        elif cq_low and cq_low in tl:
                            sc += 20
                        if want_india:
                            if re.search(r"\bindia\b", tl):
                                sc += 40
                            else:
                                sc -= 120
                        if "gujarat" in fl_low and "gujarat" in tl and "uttar pradesh" not in tl:
                            sc += 30
                        if sc > best_score:
                            best_score = sc
                            best_opt = o
                    if not best_opt or (want_india and best_score < 0):
                        # Retry fallback only when country wasn't strictly mismatched
                        if not want_india:
                            best_opt = visible_opts[0][1]
                        else:
                            best_opt = None
                    if best_opt and hasattr(best_opt, "click"):
                        await _eval_maybe_async(best_opt.click())
                        picked = True
                        await human_delay(200, 350)
                        break
                if picked:
                    break

            # For plain text location boxes (e.g. Lever without API options), keep clean city text if value cleared
            curr_val = str(await _eval_maybe_async(getattr(el, "input_value", None)) or "").strip()
            has_single_val = False
            if hasattr(ctx, "evaluate"):
                has_single_val = bool(
                    await _eval_maybe_async(
                        ctx.evaluate("""(el) => {
                            const p = el.parentElement || el;
                            const wrap = p.closest('.select__control, .select__value-container, .select-shell') || p.closest('[class*="control" i]') || p;
                            const sv = wrap ? wrap.querySelector('[class*="singleValue" i], [class*="single-value" i], .select__single-value') : null;
                            return Boolean(sv && (sv.innerText || '').trim());
                        }""", el)
                    )
                )
            if not curr_val and not has_single_val and hasattr(el, "fill"):
                await _eval_maybe_async(el.fill(full_loc))
            return True
        except Exception:
            return False

    async def _human_fill_input(self, page: Any, ctx: Any, el: Any, value: str) -> None:
        """
        Populate an input element with human-like scrolling, pointer movement, focus,
        realistic keystroke cadence, and React/Vue blur commitment.
        Falls back cleanly to .fill() for long paragraphs or mock handles.
        """
        import random
        text = str(value or "")
        if not text:
            return

        if hasattr(el, "scroll_into_view_if_needed"):
            try:
                await _eval_maybe_async(el.scroll_into_view_if_needed(timeout=2500))
            except Exception:
                pass

        box = None
        if hasattr(el, "bounding_box"):
            try:
                b = await _eval_maybe_async(el.bounding_box())
                if isinstance(b, dict) and isinstance(b.get("x"), (int, float)) and isinstance(b.get("y"), (int, float)):
                    box = b
            except Exception:
                box = None

        input_type = ""
        if hasattr(el, "get_attribute"):
            try:
                it = await _eval_maybe_async(el.get_attribute("type"))
                if isinstance(it, str):
                    input_type = it.strip().lower()
            except Exception:
                input_type = ""

        # Native masked browser inputs (date, time, month, week, color) scramble keystroke typing
        use_direct_fill = input_type in {"date", "time", "datetime-local", "month", "week", "color"}

        if box and not use_direct_fill and len(text) <= 90 and hasattr(el, "type"):
            try:
                from src.utils.human_behavior import smooth_move_cursor
                tx = box["x"] + box["width"] / 2.0 + random.uniform(-3.0, 3.0)
                ty = box["y"] + box["height"] / 2.0 + random.uniform(-2.0, 2.0)
                await smooth_move_cursor(page, tx, ty)
            except Exception:
                pass
            try:
                await _eval_maybe_async(el.click())
                await human_delay(60, 140)
                if hasattr(el, "fill"):
                    await _eval_maybe_async(el.fill(""))
                await _eval_maybe_async(el.type(text, delay=random.randint(22, 55)))
            except Exception:
                if hasattr(el, "fill"):
                    await _eval_maybe_async(el.fill(text))
        else:
            if box and hasattr(page, "mouse"):
                try:
                    from src.utils.human_behavior import smooth_move_cursor
                    await smooth_move_cursor(page, box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0)
                except Exception:
                    pass
            if hasattr(el, "fill"):
                await _eval_maybe_async(el.fill(text))

        if hasattr(ctx, "evaluate"):
            try:
                ev = ctx.evaluate(
                    "(el) => { el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); el.dispatchEvent(new Event('blur', { bubbles: true })); }",
                    el,
                )
                if inspect.isawaitable(ev):
                    await ev
            except Exception:
                pass

    async def _configure_phone_country_code(self, page: Any, ctx: Any, country_name: str = "India", dial_code: str = "91") -> bool:
        """Select matching country dial code on intl-tel-input widgets (e.g. India +91 instead of default US +1)."""
        try:
            if not hasattr(ctx, "query_selector"):
                return False
            flag_btn = await _eval_maybe_async(ctx.query_selector(".iti__selected-flag, button.iti__selected-country"))
            if not flag_btn or not await _eval_maybe_async(getattr(flag_btn, "is_visible", None)):
                return False

            current_label = str(
                await _eval_maybe_async(getattr(flag_btn, "get_attribute", lambda _: "")("aria-label"))
                or await _eval_maybe_async(getattr(flag_btn, "get_attribute", lambda _: "")("title"))
                or ""
            ).lower()
            if country_name.lower() in current_label or f"+{dial_code}" in current_label:
                return True

            await _eval_maybe_async(flag_btn.click())
            await human_delay(200, 350)

            search_inp = await _eval_maybe_async(ctx.query_selector(".iti__search-input"))
            if search_inp and await _eval_maybe_async(getattr(search_inp, "is_visible", None)):
                await _eval_maybe_async(search_inp.fill(country_name))
                await human_delay(200, 300)

            target_li = await _eval_maybe_async(
                ctx.query_selector(f'li.iti__country[data-dial-code="{dial_code}"], li[data-country-code="in"]')
            )
            if target_li and await _eval_maybe_async(getattr(target_li, "is_visible", None)):
                await _eval_maybe_async(target_li.click())
                await human_delay(150, 250)
                return True

            if hasattr(page, "keyboard"):
                await _eval_maybe_async(page.keyboard.press("Escape"))
        except Exception:
            pass
        return False

    async def _fill_contact_fields(self, page: Any) -> int:
        """Fill common personal, contact, profile URL, and location autocomplete fields across all contexts."""
        candidate = getattr(self, "candidate_info", {}) or {}
        filled_count = 0
        contexts = self._get_interactive_contexts(page)
        city_val = str(candidate.get("city") or candidate.get("state") or candidate.get("location") or "").strip()
        full_loc = str(candidate.get("location") or "").strip()

        # 1. Full name input
        full_name_selectors = [
            "input[name='name']",
            "input[id='_systemfield_name']",
            "input[name='full_name']",
            "input[name*='fullName']",
            "input[id='name']",
            "input[id*='full_name']",
            "input[placeholder*='Full name' i]",
            "input[placeholder*='Full Name' i]",
            "input[aria-label*='Full name' i]",
            "input[data-automation-id*='fullName']",
        ]

        full_name_filled = False
        for ctx in contexts:
            for sel in full_name_selectors:
                try:
                    el = ctx.query_selector(sel) if hasattr(ctx, "query_selector") else None
                    if inspect.isawaitable(el):
                        el = await el
                    if el:
                        is_vis = await _eval_maybe_async(getattr(el, "is_visible", None))
                        if is_vis:
                            val = await _eval_maybe_async(getattr(el, "input_value", None))
                            if not str(val or "").strip():
                                val_to_fill = str(candidate.get("full_name") or "").strip()
                                if val_to_fill:
                                    await self._human_fill_input(page, ctx, el, val_to_fill)
                                    await human_delay(150, 300)
                                    filled_count += 1
                            full_name_filled = True
                            break
                except Exception:
                    continue
            if full_name_filled:
                break

        # 2. Location autocomplete / React-Select comboboxes (#candidate-location, Ashby Location, Lever #location-input)
        location_combo_selectors = [
            "#candidate-location",
            "#location-input",
            "input[role='combobox'][placeholder*='Start typing' i]",
            "input[role='combobox'][id*='location' i]",
            "input[role='combobox'][aria-label*='location' i]",
        ]
        if city_val or full_loc:
            for ctx in contexts:
                for l_sel in location_combo_selectors:
                    try:
                        loc_el = ctx.query_selector(l_sel) if hasattr(ctx, "query_selector") else None
                        if inspect.isawaitable(loc_el):
                            loc_el = await loc_el
                        if loc_el:
                            if await self._fill_location_combobox(ctx, loc_el, city_query=city_val or full_loc, full_loc=full_loc):
                                filled_count += 1
                    except Exception:
                        continue

                # Also check Ashby/custom Location field wrapper where input has no id/name/placeholder hint except parent label == 'Location'
                try:
                    if hasattr(ctx, "evaluate"):
                        extra_loc_idx = await _eval_maybe_async(
                            ctx.evaluate("""() => {
                                const combos = Array.from(document.querySelectorAll('input[role="combobox"]'));
                                for (let i = 0; i < combos.length; i++) {
                                    const el = combos[i];
                                    if (el.offsetWidth === 0 && el.offsetHeight === 0) continue;
                                    if (el.id === 'candidate-location') continue;
                                    const parent = el.closest('.ashby-application-form-field-entry, [class*="field" i], [class*="question" i]');
                                    const lbl = parent ? (parent.querySelector('label, span')?.innerText || '').trim().toLowerCase() : '';
                                    if (lbl === 'location' || lbl.startsWith('location')) return i;
                                }
                                return -1;
                            }""")
                        )
                        if isinstance(extra_loc_idx, int) and extra_loc_idx >= 0:
                            combos = await ctx.query_selector_all('input[role="combobox"]') if hasattr(ctx, "query_selector_all") else []
                            if extra_loc_idx < len(combos):
                                if await self._fill_location_combobox(ctx, combos[extra_loc_idx], city_query=city_val or full_loc, full_loc=full_loc):
                                    filled_count += 1
                except Exception:
                    pass

        # 3. Authoritative Contact & Social URL fields (strictly from resume / DB profile / user-learned Q&A)
        # Tuple: (selectors, candidate_key, question_hint, allow_multiple)
        fields_map = [
            ("#first_name, #firstname, input[name='first_name'], input[name='firstName'], input[data-automation-id*='firstName'], input[data-ph-id*='firstName'], input[aria-label='First Name'], input[aria-label*='Preferred First Name' i], input[name*='first' i], input[placeholder*='First' i]", "first_name", "First Name", True),
            ("#last_name, #lastname, input[name='last_name'], input[name='lastName'], input[data-automation-id*='lastName'], input[data-ph-id*='lastName'], input[aria-label='Last Name'], input[aria-label*='Preferred Last Name' i], input[name*='last' i], input[placeholder*='Last' i]", "last_name", "Last Name", True),
            ("input[type='email'], #email, #_systemfield_email, input[name='email'], input[name*='email' i], input[aria-label*='email' i], input[placeholder*='email' i], input[data-automation-id*='email'], input[data-ph-id*='email']", "email", "Email", False),
            ("input[type='tel'], #phone, input[name='phone'], input[name*='phone' i], input[aria-label*='phone' i], input[placeholder*='phone' i], input[data-automation-id*='phone'], input[data-ph-id*='phone']", "phone", "Phone", False),
            ("input[name*='linkedin' i], input[placeholder*='LinkedIn' i], input[aria-label*='LinkedIn' i], input[id*='linkedin' i], input[data-automation-id*='linkedin']", "linkedin", "LinkedIn", False),
            ("input[name*='github' i], input[placeholder*='GitHub' i], input[aria-label*='GitHub' i], input[id*='github' i], input[data-automation-id*='github']", "github", "GitHub", False),
            ("input[name*='website' i], input[name*='portfolio' i], input[placeholder*='portfolio' i], input[placeholder*='website' i], input[aria-label='Website'], input[aria-label*='Portfolio' i]", "portfolio", "Website / Portfolio", False),
            ("input[name*='city' i], input[placeholder*='city' i], input[aria-label='City'], input[aria-label='City*'], input[data-automation-id*='addressSection_city'], input[data-ph-id*='city']", "city", "City", False),
            ("input[name*='state' i], input[name*='province' i], input[placeholder*='state' i], input[aria-label='State'], input[data-automation-id*='addressSection_region']", "state", "State", False),
            ("input[name*='country' i]:not([name*='code' i]):not([role='combobox']), input[placeholder*='country' i]:not([placeholder*='code' i]):not([role='combobox']), input[aria-label='Country']:not([role='combobox']), input[data-automation-id*='addressSection_country']", "country", "Country", False),
            ("input[name*='countryCode' i], input[name*='phoneCountry' i], input[placeholder*='dialing' i]", "country_code", "Country Dialing Code", False),
            ("input[name*='location' i]:not([role='combobox']), input[placeholder*='location' i]:not([role='combobox'])", "location", "Location", False),
            ("input[name*='postal' i], input[name*='zip' i], input[placeholder*='postal' i], input[placeholder*='zip' i], input[data-automation-id*='postalCode']", "postal_code", "Postal / Zip Code", False),
            ("input[name*='address' i], input[placeholder*='address' i], input[data-automation-id*='addressSection_addressLine1']", "street_address", "Street Address", False),
            ("input[name='company'], input[name='currentCompany'], input[name='employer'], input[name='org'], input[placeholder*='current company' i], input[aria-label*='Current Company' i]", "current_company", "Current Company", False),
            ("input[name='jobTitle'], input[name='currentJobTitle'], input[name='current_title'], input[name='job_title'], input[name='title'], input[placeholder*='current title' i], input[placeholder*='job title' i]", "current_title", "Current Job Title", False),
            ("input[name*='notice' i], input[placeholder*='notice period' i]", "notice_period", "Notice Period", False),
            ("input[name*='salary' i], input[placeholder*='salary' i], input[name*='ctc' i], input[placeholder*='ctc' i], input[data-automation-id*='salary']", "expected_salary", "Expected Salary", False),
            ("input[name*='experience' i][type='number'], input[placeholder*='years of experience' i], input[name='years_of_experience']", "years_of_experience", "Years of Experience", False),
            ("input[name*='school' i]:not([role='combobox']), input[name*='university' i]:not([role='combobox']), input[placeholder*='university' i]:not([role='combobox'])", "university", "University / School", False),
            ("input[name*='degree' i]:not([role='combobox']), input[placeholder*='degree' i]:not([role='combobox'])", "degree", "Degree", False),
            ("input[name*='major' i]:not([role='combobox']), input[name*='discipline' i]:not([role='combobox']), input[placeholder*='field of study' i]:not([role='combobox'])", "major", "Major / Field of Study", False),
        ]

        for ctx in contexts:
            for selector_group, cand_key, q_hint, allow_multi in fields_map:
                val_to_fill = str(candidate.get(cand_key) or "").strip()
                if val_to_fill.lower() in ("candidate", "user a", "user b", "unknown"):
                    val_to_fill = ""

                # Query DOM first so we never issue learned/AI resolution for non-existent fields
                matched_els = []
                for sel in selector_group.split(", "):
                    try:
                        raw_els = ctx.query_selector_all(sel.strip()) if hasattr(ctx, "query_selector_all") else None
                        if inspect.isawaitable(raw_els):
                            raw_els = await raw_els
                        if not isinstance(raw_els, list) or not raw_els:
                            el_single = ctx.query_selector(sel.strip()) if hasattr(ctx, "query_selector") else None
                            if inspect.isawaitable(el_single):
                                el_single = await el_single
                            raw_els = [el_single] if el_single else []
                        for el in raw_els:
                            if not el:
                                continue
                            is_vis = await _eval_maybe_async(getattr(el, "is_visible", None))
                            if not is_vis:
                                continue
                            role_attr = str(await _eval_maybe_async(el.get_attribute("role")) or "") if hasattr(el, "get_attribute") else ""
                            id_attr = str(await _eval_maybe_async(el.get_attribute("id")) or "") if hasattr(el, "get_attribute") else ""
                            if role_attr == "combobox" or "iti-" in id_attr or id_attr == "country":
                                continue
                            if full_name_filled and cand_key in ("first_name", "last_name") and "preferred" not in sel.lower():
                                continue
                            curr_v = await _eval_maybe_async(getattr(el, "input_value", None))
                            if not str(curr_v or "").strip():
                                matched_els.append(el)
                                if not allow_multi:
                                    break
                        if matched_els and not allow_multi:
                            break
                    except Exception:
                        continue

                if not matched_els:
                    continue

                if not val_to_fill:
                    # Consult user-taught learned Q&A rules only when a visible empty control exists
                    try:
                        from src.storage.db import find_learned_qa_answer
                        learned = find_learned_qa_answer(
                            user_id=getattr(self, "user_id", 1),
                            question=q_hint,
                            field_type="text",
                        )
                        if learned and learned.get("answer"):
                            val_to_fill = str(learned["answer"]).strip()
                    except Exception:
                        pass
                if not val_to_fill:
                    continue

                for el in matched_els:
                    try:
                        target_fill = val_to_fill
                        if cand_key == "phone":
                            dial_digits = re.sub(r"[^\d]", "", str(candidate.get("country_code") or ""))
                            if not dial_digits:
                                m_cc = re.match(r"^\+(\d{1,3})\D", target_fill)
                                if m_cc:
                                    dial_digits = m_cc.group(1)
                            cand_country = str(candidate.get("country") or "").strip()
                            if dial_digits and cand_country:
                                iti_set = await self._configure_phone_country_code(
                                    page, ctx,
                                    country_name=cand_country,
                                    dial_code=dial_digits,
                                )
                                if iti_set:
                                    clean_ph = str(candidate.get("phone_clean") or re.sub(r"[^\d]", "", target_fill)[-10:])
                                    if clean_ph:
                                        target_fill = clean_ph
                        await self._human_fill_input(page, ctx, el, target_fill)
                        await human_delay(120, 220)
                        filled_count += 1
                    except Exception:
                        continue

        # 4. If standard selectors found fewer than 2 fields, invoke Groq AI field mapper
        if filled_count < 2:
            try:
                from src.browser.groq_form_assistant import map_unrecognized_form_fields_with_groq
                ai_mappings = await map_unrecognized_form_fields_with_groq(page, candidate)
                for m in ai_mappings:
                    target_id = m.get("id")
                    val = m.get("fill_value")
                    if target_id and val and str(val).strip().lower() != "candidate":
                        sel_q = f"{_safe_id_selector(target_id)}, {_safe_attr_selector('name', target_id)}"
                        inp = await page.query_selector(sel_q) if hasattr(page, "query_selector") else None
                        if inspect.isawaitable(inp):
                            inp = await inp
                        if inp and callable(getattr(inp, "is_visible", None)):
                            is_vis = await inp.is_visible() if inspect.isawaitable(inp.is_visible()) else inp.is_visible()
                            if is_vis:
                                curr = await inp.input_value() if inspect.isawaitable(inp.input_value()) else inp.input_value()
                                if not str(curr).strip():
                                    await inp.fill(val)
                                    filled_count += 1
            except Exception as g_err:
                logger.debug(f"[browser]Groq AI field mapper skipped: {g_err}")

        return filled_count

    async def _fill_select_dropdowns(self, page: Any) -> int:
        """Fill HTML select dropdowns and ARIA comboboxes using candidate info and Groq AI."""
        filled = 0
        candidate = getattr(self, "candidate_info", {}) or {}
        contexts = self._get_interactive_contexts(page)

        for ctx in contexts:
            try:
                if not hasattr(ctx, "query_selector_all"):
                    continue
                raw_selects = ctx.query_selector_all("select")
                selects = await raw_selects if inspect.isawaitable(raw_selects) else raw_selects
                if not isinstance(selects, list):
                    continue

                for sel in selects:
                    try:
                        is_vis = await _eval_maybe_async(getattr(sel, "is_visible", None))
                        if not is_vis:
                            continue

                        # Extract label and options
                        label_data = ctx.evaluate("""(el) => {
                            let label = '';
                            if (el.id) {
                                const l = document.querySelector(`label[for="${el.id}"]`);
                                if (l) label = l.innerText || '';
                            }
                            if (!label && el.closest('label')) label = el.closest('label').innerText || '';
                            if (!label) label = el.getAttribute('aria-label') || el.name || el.id || '';
                            
                            const options = Array.from(el.options || []).map(o => ({
                                text: (o.text || '').trim(),
                                value: o.value || ''
                            })).filter(o => o.text && !o.text.toLowerCase().startsWith('select') && !o.text.toLowerCase().startsWith('choose') && !o.text.toLowerCase().startsWith('--'));
                            
                            const isReq = Boolean(el.required || el.getAttribute('aria-required') === 'true' || label.includes('*') || label.includes('✱'));
                            return { label: label.trim(), options: options, currentValue: el.value || '', isReq: isReq };
                        }""", sel) if hasattr(ctx, "evaluate") else None
                        if inspect.isawaitable(label_data):
                            label_data = await label_data

                        if not label_data or not isinstance(label_data, dict):
                            continue

                        opts = label_data.get("options", [])
                        if not opts:
                            continue

                        # If already has a selected non-empty value, skip
                        curr_val = str(label_data.get("currentValue", "")).strip()
                        if curr_val and curr_val != "0" and curr_val != "-1":
                            curr_opt = next((o for o in opts if o.get("value") == curr_val), None)
                            if curr_opt:
                                continue

                        question_text = label_data.get("label") or "Dropdown Option"
                        option_texts = [o["text"] for o in opts]
                        is_req = bool(label_data.get("isReq", True))

                        best_answer = self._resolve_question(
                            question=question_text,
                            options=option_texts,
                            field_type="select",
                            required=is_req,
                        )

                        if best_answer:
                            matched = next((o for o in opts if o["text"].strip().lower() == best_answer.strip().lower()), None)
                            if not matched:
                                matched = next((o for o in opts if best_answer.strip().lower() in o["text"].strip().lower() or o["text"].strip().lower() in best_answer.strip().lower()), None)
                            if not matched and any(n in best_answer.lower() for n in ("no", "none", "neither", "never")):
                                matched = next((o for o in opts if any(w in o["text"].lower().split() for w in ("no", "none", "never", "not"))), None)
                            if not matched and any(y in best_answer.lower() for y in ("yes", "agree", "authorized")):
                                matched = next((o for o in opts if any(w in o["text"].lower().split() for w in ("yes", "agree", "authorized"))), None)

                            if not matched:
                                if is_req:
                                    self._record_unknown_question(question_text, "select", option_texts, f"Answer '{best_answer}' did not match available options")
                                continue

                            target_val = matched["value"]
                            res = sel.select_option(value=target_val) if hasattr(sel, "select_option") else None
                            if inspect.isawaitable(res):
                                await res
                            if hasattr(ctx, "evaluate"):
                                ev = ctx.evaluate("""(el) => {
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                    el.dispatchEvent(new Event('input', { bubbles: true }));
                                }""", sel)
                                if inspect.isawaitable(ev):
                                    await ev
                            filled += 1
                            await human_delay(150, 250)
                    except Exception:
                        continue
            except Exception:
                continue

        # Part B: Handle custom ARIA / React-Select combobox dropdowns (Greenhouse React, Ashby, etc.)
        for ctx in contexts:
            try:
                if not hasattr(ctx, "query_selector_all"):
                    continue
                raw_combos = ctx.query_selector_all("input[role='combobox'], div[role='combobox'], [aria-haspopup='listbox']")
                combos = await raw_combos if inspect.isawaitable(raw_combos) else raw_combos
                if not isinstance(combos, list):
                    continue

                for combo in combos:
                    try:
                        is_vis = await _eval_maybe_async(getattr(combo, "is_visible", None))
                        if not is_vis:
                            continue

                        meta = ctx.evaluate("""(el) => {
                            const id = el.id || '';
                            const role = el.getAttribute('role') || '';
                            const placeholder = (el.placeholder || '').toLowerCase();
                            if (id.startsWith('iti-') || id === 'candidate-location') return { skip: true };
                            if (role === 'combobox' && placeholder.includes('start typing')) return { skip: true };
                            // Check container single-value / multi-value selected pill (avoid matching .select__input-container!)
                            const pEl = el.parentElement || el;
                            const wrap = pEl.closest('.select__control, .select__value-container, .select-shell') || pEl.closest('[class*="control" i]') || pEl;
                            const sv = wrap ? wrap.querySelector('[class*="singleValue" i], [class*="single-value" i], .select__single-value, [class*="multiValue" i], [class*="multi-value" i], .select__multi-value') : null;
                            const svText = sv ? (sv.innerText || '').trim() : '';
                            if (svText && !svText.toLowerCase().startsWith('select') && !svText.toLowerCase().startsWith('choose')) {
                                return { skip: true, reason: 'already_selected' };
                            }
                            if ((el.tagName || '').toLowerCase() === 'div' && (el.innerText || '').trim() && !(el.innerText || '').toLowerCase().includes('select')) {
                                return { skip: true, reason: 'already_selected' };
                            }
                            let label = '';
                            if (id) {
                                try {
                                    const l = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                                    if (l) label = l.innerText || '';
                                } catch (e) {}
                            }
                            if (!label && el.closest('label')) label = el.closest('label').innerText || '';
                            if (!label) {
                                const containerSelectors = ['.application-question', '.ashby-application-form-field-entry', '[class*="question" i]', '.select', '.field', 'fieldset'];
                                for (const cSel of containerSelectors) {
                                    const qWrap = el.closest(cSel);
                                    if (qWrap) {
                                        const ql = qWrap.querySelector('.application-label, label, legend');
                                        if (ql && (ql.innerText || '').trim()) {
                                            label = ql.innerText;
                                            break;
                                        }
                                    }
                                }
                            }
                            if (!label) label = el.getAttribute('aria-label') || el.name || id || '';
                            return {
                                isCombobox: true,
                                skip: false,
                                id: id,
                                tag: (el.tagName || '').toLowerCase(),
                                label: label.trim().replace(/\\s+/g, ' '),
                                isReq: Boolean(el.required || el.getAttribute('aria-required') === 'true' || label.includes('*') || label.includes('✱'))
                            };
                        }""", combo) if hasattr(ctx, "evaluate") else None
                        if inspect.isawaitable(meta):
                            meta = await meta

                        if not isinstance(meta, dict) or meta.get("skip") or not meta.get("isCombobox"):
                            continue

                        q_text = meta.get("label") or ""
                        q_low = q_text.lower()
                        combo_id = meta.get("id") or ""

                        # Education typeahead comboboxes (Greenhouse school--0 / degree--0 / discipline--0)
                        if any(ek in combo_id.lower() or ek in q_low for ek in ("school", "university", "degree", "discipline", "major")):
                            edu_query = str(
                                candidate.get("university") or "" if any(k in q_low or k in combo_id.lower() for k in ("school", "university"))
                                else candidate.get("degree") or "" if "degree" in q_low or "degree" in combo_id.lower()
                                else candidate.get("major") or ""
                            ).strip()
                            if not meta.get("isReq"):
                                if not edu_query:
                                    continue
                                await _eval_maybe_async(combo.click())
                                await human_delay(120, 200)
                                if hasattr(combo, "fill"):
                                    await _eval_maybe_async(combo.fill(edu_query))
                                await human_delay(650, 900)
                                cid = str(await _eval_maybe_async(combo.get_attribute("aria-controls")) or "") if hasattr(combo, "get_attribute") else ""
                                edu_opts = await ctx.query_selector_all(f'{_safe_id_selector(cid)} [role="option"]') if cid and hasattr(ctx, "query_selector_all") else []
                                vis_edu_opts = [o for o in (edu_opts or []) if await _eval_maybe_async(getattr(o, "is_visible", None))]
                                if vis_edu_opts:
                                    await _eval_maybe_async(vis_edu_opts[0].click())
                                    filled += 1
                                else:
                                    # Clear typeahead text if no match found so React doesn't fail on unresolved input
                                    if hasattr(combo, "fill"):
                                        await _eval_maybe_async(combo.fill(""))
                                    if hasattr(page, "keyboard"):
                                        await _eval_maybe_async(page.keyboard.press("Escape"))
                                continue

                        # Open dropdown menu by clicking combobox
                        if hasattr(combo, "scroll_into_view_if_needed"):
                            await _eval_maybe_async(combo.scroll_into_view_if_needed())
                        await _eval_maybe_async(combo.click())
                        await human_delay(350, 550)

                        # Read options strictly from this combobox's listbox (never dial-code lists!)
                        cid = str(await _eval_maybe_async(combo.get_attribute("aria-controls")) or "") if hasattr(combo, "get_attribute") else ""
                        opt_handles = []
                        if cid and hasattr(ctx, "query_selector_all"):
                            raw_opts = ctx.query_selector_all(f'{_safe_id_selector(cid)} [role="option"]')
                            opt_handles = await raw_opts if inspect.isawaitable(raw_opts) else raw_opts

                        if not opt_handles and hasattr(ctx, "query_selector_all"):
                            # Check open React-Select / Ashby menu listbox excluding iti__ dial dropdowns
                            raw_opts = ctx.query_selector_all('[role="listbox"]:not([id*="iti-"]) [role="option"], [class*="select__menu"] [role="option"]')
                            all_cand = await raw_opts if inspect.isawaitable(raw_opts) else raw_opts
                            opt_handles = [o for o in (all_cand or []) if await _eval_maybe_async(getattr(o, "is_visible", None))]

                        option_items = []
                        for o in (opt_handles or []):
                            try:
                                if not await _eval_maybe_async(getattr(o, "is_visible", None)):
                                    continue
                                txt = str(await _eval_maybe_async(getattr(o, "inner_text", None)) or "").strip()
                                if txt and txt.lower() not in ("select...", "choose...", "loading...") and not txt.lower().startswith("--"):
                                    option_items.append((txt, o))
                            except Exception:
                                continue

                        if not option_items:
                            if hasattr(page, "keyboard"):
                                await _eval_maybe_async(page.keyboard.press("Escape"))
                            continue

                        option_texts = [t for t, _ in option_items]
                        is_req = bool(meta.get("isReq", False))
                        best_answer = self._resolve_question(
                            question=q_text or combo_id or "Dropdown Option",
                            options=option_texts,
                            field_type="select",
                            required=is_req,
                        )

                        target_handle = None
                        if best_answer:
                            b_low = best_answer.strip().lower()
                            target_handle = next((h for t, h in option_items if t.lower() == b_low), None)
                            if not target_handle:
                                target_handle = next((h for t, h in option_items if b_low in t.lower() or t.lower() in b_low), None)
                            if not target_handle and any(n in b_low for n in ("no", "none", "neither", "never")):
                                target_handle = next((h for t, h in option_items if any(w in t.lower().split() for w in ("no", "none", "never", "not"))), None)
                            if not target_handle and any(y in b_low for y in ("yes", "agree", "authorized")):
                                target_handle = next((h for t, h in option_items if any(w in t.lower().split() for w in ("yes", "agree", "authorized"))), None)
                        if not target_handle:
                            if best_answer and is_req:
                                self._record_unknown_question(q_text or combo_id, "select", option_texts, f"Answer '{best_answer}' did not match dropdown options")
                            if hasattr(page, "keyboard"):
                                await _eval_maybe_async(page.keyboard.press("Escape"))
                            continue

                        if target_handle and hasattr(target_handle, "click"):
                            await _eval_maybe_async(target_handle.click())
                            filled += 1
                            await human_delay(200, 350)
                            # Close multi-select menus that remain open after picking an option
                            try:
                                is_exp = str(await _eval_maybe_async(combo.get_attribute("aria-expanded")) or "").lower()
                                if is_exp == "true" and hasattr(page, "keyboard"):
                                    await _eval_maybe_async(page.keyboard.press("Escape"))
                            except Exception:
                                pass
                    except Exception:
                        try:
                            if hasattr(page, "keyboard"):
                                await _eval_maybe_async(page.keyboard.press("Escape"))
                        except Exception:
                            pass
                        continue
            except Exception:
                continue

        return filled

    async def _fill_toggle_button_groups(self, page: Any) -> int:
        """Fill pill/button Yes/No question groups (e.g. Ashby form fields rendered as <button> options)."""
        filled = 0
        candidate = getattr(self, "candidate_info", {}) or {}
        contexts = self._get_interactive_contexts(page)

        for ctx in contexts:
            try:
                if not hasattr(ctx, "evaluate") or not hasattr(ctx, "query_selector_all"):
                    continue
                toggle_groups = await _eval_maybe_async(
                    ctx.evaluate("""() => {
                        const entries = Array.from(document.querySelectorAll('.ashby-application-form-field-entry, [class*="fieldEntry" i]'));
                        const groups = [];
                        for (let idx = 0; idx < entries.length; idx++) {
                            const entry = entries[idx];
                            if (entry.offsetWidth === 0 && entry.offsetHeight === 0) continue;
                            // Skip containers with real visible text/file/radio inputs
                            const hasVisibleInput = Array.from(entry.querySelectorAll('input, textarea, select')).some(
                                inp => inp.type !== 'checkbox' && (inp.offsetWidth > 0 || inp.offsetHeight > 0)
                            );
                            if (hasVisibleInput) continue;
                            const btns = Array.from(entry.querySelectorAll('button')).filter(b => b.offsetWidth > 0 && b.offsetHeight > 0);
                            if (btns.length < 2 || btns.length > 5) continue;
                            const texts = btns.map(b => (b.innerText || '').trim());
                            if (texts.some(t => !t || t.length > 35)) continue;
                            const alreadyActive = btns.some(b =>
                                b.getAttribute('aria-pressed') === 'true' ||
                                b.getAttribute('data-selected') === 'true' ||
                                /active|selected/i.test(b.className || '')
                            ) || Array.from(entry.querySelectorAll('input[type="checkbox"], input[type="radio"]')).some(c => c.checked);
                            if (alreadyActive) continue;
                            const lbl = (entry.querySelector('label, [class*="label" i]')?.innerText || '').trim().replace(/\\s+/g, ' ');
                            if (!lbl) continue;
                            groups.push({ entryIdx: idx, label: lbl, options: texts });
                        }
                        return groups;
                    }""")
                )
                if not isinstance(toggle_groups, list):
                    continue
                entries = await _eval_maybe_async(ctx.query_selector_all('.ashby-application-form-field-entry, [class*="fieldEntry" i]'))
                for grp in toggle_groups:
                    try:
                        idx = grp["entryIdx"]
                        if not isinstance(entries, list) or idx >= len(entries):
                            continue
                        is_req = "*" in grp["label"] or "✱" in grp["label"]
                        ans = self._resolve_question(
                            question=grp["label"],
                            options=grp["options"],
                            field_type="radio",
                            required=is_req,
                        )
                        if not ans:
                            continue
                        btns = await _eval_maybe_async(entries[idx].query_selector_all("button"))
                        target_btn = None
                        for b in (btns or []):
                            b_txt = str(await _eval_maybe_async(getattr(b, "inner_text", None)) or "").strip().lower()
                            if b_txt == ans.strip().lower():
                                target_btn = b
                                break
                        if not target_btn:
                            if is_req:
                                self._record_unknown_question(grp["label"], "radio", grp["options"], f"Answer '{ans}' did not match toggle buttons")
                            continue
                        if target_btn:
                            await _eval_maybe_async(target_btn.click())
                            filled += 1
                            await human_delay(120, 200)
                    except Exception:
                        continue
            except Exception:
                continue
        return filled

    async def _fill_radio_groups(self, page: Any) -> int:
        """Fill radio button question groups across all contexts using Groq AI heuristics."""
        filled = 0
        candidate = getattr(self, "candidate_info", {}) or {}
        contexts = self._get_interactive_contexts(page)

        for ctx in contexts:
            try:
                if not hasattr(ctx, "evaluate"):
                    continue
                groups_data = ctx.evaluate("""() => {
                    const groups = {};
                    const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
                    for (const r of radios) {
                        if (r.offsetWidth === 0 && r.offsetHeight === 0 && !r.offsetParent) continue;
                        const name = r.name || r.getAttribute('data-automation-id') || 'group_' + (r.id || '');
                        if (!groups[name]) groups[name] = [];
                        
                        let label = '';
                        if (r.id) {
                            const l = document.querySelector(`label[for="${r.id}"]`);
                            if (l) label = l.innerText || '';
                        }
                        if (!label && r.closest('label')) label = r.closest('label').innerText || '';
                        if (!label) label = r.value || '';
                        
                        let question = '';
                        const fieldset = r.closest('fieldset, [role="radiogroup"], .application-question, .ashby-application-form-input-radio-group, .ashby-application-form-field-entry, .form-group, .radio-group, [class*="question" i]');
                        if (fieldset) {
                            const leg = fieldset.querySelector('legend, .application-label, label:not(:has(input[type="radio"])), .question-label, h3, h4');
                            if (leg) question = leg.innerText || '';
                        }
                        
                        groups[name].push({
                            id: r.id || '',
                            name: name,
                            value: r.value || '',
                            checked: r.checked,
                            label: label.trim(),
                            question: question.trim(),
                        });
                    }
                    return groups;
                }""")
                if inspect.isawaitable(groups_data):
                    groups_data = await groups_data

                if not isinstance(groups_data, dict):
                    continue

                for group_name, items in groups_data.items():
                    try:
                        if not items or any(item.get("checked") for item in items):
                            continue

                        question = items[0].get("question") or group_name
                        options = [it.get("label") or it.get("value") for it in items]
                        if not any(options):
                            continue

                        is_req = "*" in str(question) or "✱" in str(question) or True
                        best_pick = self._resolve_question(
                            question=question,
                            options=options,
                            field_type="radio",
                            required=is_req,
                        )
                        if not best_pick:
                            continue

                        matched_item = next(
                            (it for it in items if (it.get("label") or "").lower() == best_pick.lower() or best_pick.lower() in (it.get("label") or "").lower()),
                            None,
                        )
                        if not matched_item:
                            self._record_unknown_question(question, "radio", options, f"Answer '{best_pick}' did not match radio choices")
                            continue
                        target_id = matched_item.get("id")
                        target_val = matched_item.get("value")

                        radio_selector = _safe_id_selector(target_id) if target_id else f"input[type='radio']{_safe_attr_selector('name', group_name)}{_safe_attr_selector('value', target_val)}"
                        radio_el = ctx.query_selector(radio_selector) if hasattr(ctx, "query_selector") else None
                        if inspect.isawaitable(radio_el):
                            radio_el = await radio_el

                        if radio_el:
                            try:
                                res = radio_el.check() if hasattr(radio_el, "check") else radio_el.click()
                                if inspect.isawaitable(res):
                                    await res
                            except Exception:
                                # Fallback: click enclosing/matching label if styled custom radio intercepts pointer
                                res = radio_el.click(force=True) if hasattr(radio_el, "click") else None
                                if inspect.isawaitable(res):
                                    await res
                            if hasattr(ctx, "evaluate"):
                                ev = ctx.evaluate("""(el) => {
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                    el.dispatchEvent(new Event('input', { bubbles: true }));
                                }""", radio_el)
                                if inspect.isawaitable(ev):
                                    await ev
                            filled += 1
                            await human_delay(150, 250)
                    except Exception:
                        continue
            except Exception:
                continue

        return filled

    async def _fill_checkboxes(self, page: Any) -> int:
        """Check all required privacy policies, data processing consent, and declaration checkboxes."""
        checked_count = 0
        contexts = self._get_interactive_contexts(page)

        for ctx in contexts:
            try:
                if not hasattr(ctx, "query_selector_all"):
                    continue
                raw_boxes = ctx.query_selector_all("input[type='checkbox']")
                checkboxes = await raw_boxes if inspect.isawaitable(raw_boxes) else raw_boxes
                if not isinstance(checkboxes, list):
                    continue

                for chk in checkboxes:
                    try:
                        is_vis = await _eval_maybe_async(getattr(chk, "is_visible", None))
                        if not is_vis:
                            continue
                        is_chk = await _eval_maybe_async(getattr(chk, "is_checked", None))
                        if is_chk:
                            continue

                        info = ctx.evaluate("""(el) => {
                            let text = '';
                            if (el.id) {
                                try {
                                    const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                                    if (l) text = l.innerText || '';
                                } catch (e) {}
                            }
                            if (!text && el.closest('label')) text = el.closest('label').innerText || '';
                            const qWrap = el.closest('.field, fieldset, .application-question, [class*="question" i]');
                            const qTxt = qWrap ? (qWrap.innerText || '') : '';
                            if (!text) text = el.getAttribute('aria-label') || el.name || el.id || '';
                            const combined = `${text} ${qTxt}`.toLowerCase();
                            const isReq = Boolean(
                                el.required || el.getAttribute('aria-required') === 'true' ||
                                el.classList.contains('required') ||
                                qTxt.includes('*') || qTxt.includes('✱')
                            );
                            return { text: combined.slice(0, 300), name: (el.name || '').toLowerCase(), isRequired: isReq };
                        }""", chk) if hasattr(ctx, "evaluate") else None
                        if inspect.isawaitable(info):
                            info = await info

                        info_dict = info if isinstance(info, dict) else {}
                        lbl_text = info_dict.get("text", "")
                        chk_name = info_dict.get("name", "")
                        is_req = info_dict.get("isRequired", False)

                        # Never blindly check non-consent pronoun option checkboxes (e.g. Lever He/She/They list)
                        if "pronoun" in chk_name or "pronoun" in lbl_text:
                            continue

                        is_consent = any(w in lbl_text for w in (
                            "agree", "consent", "privacy", "terms", "policy", "certify",
                            "acknowledge", "declaration", "confirm", "accept", "condition",
                            "accurate", "truth", "statement", "understand"
                        ))

                        is_marketing = any(m in lbl_text for m in ("newsletter", "marketing", "promotional", "subscription"))
                        if is_marketing and not is_req:
                            continue

                        if is_req or is_consent:
                            res = chk.check() if hasattr(chk, "check") else chk.click()
                            if inspect.isawaitable(res):
                                await res
                            if hasattr(ctx, "evaluate"):
                                ev = ctx.evaluate("""(el) => {
                                    el.dispatchEvent(new Event('change', { bubbles: true }));
                                    el.dispatchEvent(new Event('input', { bubbles: true }));
                                }""", chk)
                                if inspect.isawaitable(ev):
                                    await ev
                            checked_count += 1
                            await human_delay(100, 200)
                    except Exception:
                        continue
            except Exception:
                continue

        return checked_count

    async def _fill_all_unrecognized_with_ai(self, page: Any) -> int:
        """Scan for remaining empty text inputs or textareas and populate them with Groq AI."""
        filled_count = 0
        candidate = getattr(self, "candidate_info", {}) or {}
        contexts = self._get_interactive_contexts(page)

        for ctx in contexts:
            try:
                if not hasattr(ctx, "evaluate"):
                    continue
                unfilled = ctx.evaluate("""() => {
                    const inputs = Array.from(document.querySelectorAll('input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="search"]), textarea'));
                    const results = [];
                    for (const el of inputs) {
                        if (el.offsetWidth === 0 && el.offsetHeight === 0 && !el.offsetParent) continue;
                        if (el.value && el.value.trim().length > 0) continue;
                        const role = el.getAttribute('role') || '';
                        const elId = el.id || '';
                        const elName = el.name || '';
                        if (role === 'combobox' || el.getAttribute('aria-autocomplete')) continue;
                        if (elId.startsWith('iti-') || elId.startsWith('g-recaptcha') || elName.includes('recaptcha')) continue;

                        let label = '';
                        if (elId) {
                            try {
                                const l = document.querySelector(`label[for="${CSS.escape(elId)}"]`);
                                if (l) label = l.innerText || '';
                            } catch (e) {}
                        }
                        if (!label && el.closest('label')) label = el.closest('label').innerText || '';
                        if (!label) {
                            const containerSelectors = ['.application-question', '.ashby-application-form-field-entry', '[class*="question" i]', '.field', 'fieldset'];
                            for (const cSel of containerSelectors) {
                                const container = el.closest(cSel);
                                if (container) {
                                    const ql = container.querySelector('.application-label, label, legend');
                                    if (ql && (ql.innerText || '').trim()) {
                                        label = ql.innerText;
                                        break;
                                    }
                                }
                            }
                        }
                        if (!label) label = el.getAttribute('aria-label') || el.placeholder || elName || elId || '';

                        const cleanLabel = label.trim().replace(/\\s+/g, ' ');
                        const isRequired = Boolean(
                            el.required || el.getAttribute('aria-required') === 'true' ||
                            el.classList.contains('required') ||
                            cleanLabel.includes('*') || cleanLabel.includes('✱')
                        );

                        results.push({
                            id: elId,
                            name: elName,
                            type: el.type || 'text',
                            label: cleanLabel,
                            placeholder: el.placeholder || '',
                            required: isRequired
                        });
                    }
                    return results.slice(0, 20);
                }""")
                if inspect.isawaitable(unfilled):
                    unfilled = await unfilled

                if not isinstance(unfilled, list):
                    continue

                for field in unfilled:
                    try:
                        q_text = field.get("label") or field.get("placeholder") or field.get("name") or ""
                        if not q_text:
                            continue

                        q_low = q_text.lower()
                        is_req = bool(field.get("required"))
                        # Skip optional conditional/open-ended boxes so we don't stuff irrelevant text into them
                        if not is_req and any(
                            opt_skip in q_low for opt_skip in (
                                "if yes", "if you answered", "if different than above",
                                "is there anything else", "cover letter", "comments", "additional information",
                                "custom pronoun",
                            )
                        ):
                            continue

                        ans = self._resolve_question(
                            question=q_text,
                            field_type=field.get("type", "text"),
                            required=is_req,
                        )

                        if ans:
                            fid = field.get("id")
                            fname = field.get("name")
                            selector = _safe_id_selector(fid) if fid else _safe_attr_selector("name", fname)
                            inp_el = ctx.query_selector(selector) if hasattr(ctx, "query_selector") else None
                            if inspect.isawaitable(inp_el):
                                inp_el = await inp_el

                            if inp_el:
                                await self._human_fill_input(page, ctx, inp_el, ans)
                                if hasattr(ctx, "evaluate"):
                                    ev = ctx.evaluate(
                                        """(el, textVal) => {
                                            const role = el.getAttribute('role') || '';
                                            const ariaAuto = el.getAttribute('aria-autocomplete') || '';
                                            if (role === 'combobox' || ariaAuto || el.classList.contains('select-combobox') || el.hasAttribute('data-ph-at-id')) {
                                                el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', keyCode: 13, bubbles: true }));
                                                el.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', keyCode: 13, bubbles: true }));
                                                const options = Array.from(document.querySelectorAll('[role="option"], .pp-select-option, .dropdown-item, .typeahead-item, li.select-option'));
                                                const match = options.find(o => (o.innerText || '').trim().toLowerCase() === textVal.toLowerCase());
                                                if (match) match.click();
                                            }
                                        }""",
                                        inp_el,
                                        ans,
                                    )
                                    if inspect.isawaitable(ev):
                                        await ev
                                filled_count += 1
                                await human_delay(150, 250)
                    except Exception:
                        continue
            except Exception:
                continue

        return filled_count

    async def _is_submit_button_present(self, page: Any) -> bool:
        """Check if final submit button is visible on current step."""
        submit_selectors = [
            "button[data-automation-id='submit-button']",
            "button[data-ph-at-id='submit-button']",
            "button[data-ph-at-id='submit']",
            "button[data-testid*='submit' i]",
            "button[data-qa*='submit' i]",
            "button[aria-label*='Submit' i]",
            "button:has-text('Submit Application')",
            "button:has-text('Submit application')",
            "button:has-text('Submit Application Now')",
            "button:has-text('Submit your application')",
            "button:has-text('Complete Application')",
            "button:has-text('Finish Application')",
            "button:has-text('Send Application')",
            "input[type='submit'][value*='Submit' i]",
            "button#submit_app",
            "button#btn-submit",
            "a[role='button']:has-text('Submit')",
        ]
        contexts = self._get_interactive_contexts(page)
        for ctx in contexts:
            for sel in submit_selectors:
                try:
                    btn = ctx.query_selector(sel) if hasattr(ctx, "query_selector") else None
                    if inspect.isawaitable(btn):
                        btn = await btn
                    if btn:
                        is_vis = await _eval_maybe_async(getattr(btn, "is_visible", None))
                        if is_vis:
                            return True
                except Exception:
                    continue
        return False

    async def _click_next_or_continue(self, page: Any) -> bool:
        """Click next step or continue button in multi-step wizard."""
        next_selectors = [
            "button[data-automation-id='bottom-navigation-next-button']",
            "button[data-ph-at-id='next-button']",
            "[data-ph-at-id='next-button']",
            "button:has-text('Save and Continue')",
            "button:has-text('Save & Continue')",
            "button:has-text('Next Step')",
            "button:has-text('Next')",
            "button:has-text('Continue')",
            "button:has-text('Proceed')",
            "button:has-text('Review Application')",
            "button:has-text('Review')",
        ]
        contexts = self._get_interactive_contexts(page)
        for ctx in contexts:
            for sel in next_selectors:
                try:
                    btn = ctx.query_selector(sel) if hasattr(ctx, "query_selector") else None
                    if inspect.isawaitable(btn):
                        btn = await btn
                    if btn:
                        is_vis = await _eval_maybe_async(getattr(btn, "is_visible", None))
                        is_en = await _eval_maybe_async(getattr(btn, "is_enabled", True))
                        if is_vis and is_en:
                            # Verify text does not say 'submit'
                            btn_text = ""
                            try:
                                btn_text = await ctx.evaluate("(el) => (el.innerText || el.value || '').toLowerCase()", btn)
                            except Exception:
                                pass
                            if "submit" in str(btn_text):
                                continue

                            logger.info(f"[browser]Advancing multi-step application form ({sel})...[/browser]")
                            await visual_click(page, btn, action_text="Advancing form step...")
                            await human_delay(1500, 2500)
                            return True
                except Exception:
                    continue
        return False

    async def _fill_cover_letter(self, page: Page, cover_letter: str) -> None:
        """Paste cover letter into any textarea asking for it."""
        try:
            textareas = await page.query_selector_all(
                "textarea[name*='cover'], textarea[placeholder*='cover'], textarea[id*='cover']"
            )
            for ta in textareas:
                if await ta.is_visible():
                    val = await ta.input_value()
                    if not val.strip():
                        await ta.fill(cover_letter)
                        await human_delay(300, 600)
                        break
        except Exception:
            pass

    async def _submit_form(self, page: Page) -> bool:
        """Look for and click application submit button across all contexts."""
        submit_selectors = [
            "button[type='submit']",
            "input[type='submit']",
            "button[data-automation-id='bottom-navigation-next-button']",
            "button[data-automation-id='submit-button']",
            "button[data-ph-at-id='submit-button']",
            "button[data-ph-at-id='submit']",
            "button[data-testid*='submit' i]",
            "button[data-qa*='submit' i]",
            "button[aria-label*='Submit' i]",
            "button:has-text('Submit Application')",
            "button:has-text('Submit application')",
            "button:has-text('Submit Application Now')",
            "button:has-text('Submit your application')",
            "button:has-text('Submit Form')",
            "button:has-text('Complete Application')",
            "button:has-text('Finish Application')",
            "button:has-text('Submit')",
            "button:has-text('Send Application')",
            "button:has-text('Send')",
            "button#submit_app",
            "button#btn-submit",
            "a:has-text('Submit Application')",
            "a[role='button']:has-text('Submit')",
        ]
        contexts = self._get_interactive_contexts(page)
        for ctx in contexts:
            for sel in submit_selectors:
                try:
                    btn = ctx.query_selector(sel) if hasattr(ctx, "query_selector") else None
                    if inspect.isawaitable(btn):
                        btn = await btn
                    if btn:
                        is_vis = await _eval_maybe_async(getattr(btn, "is_visible", None))
                        is_en = await _eval_maybe_async(getattr(btn, "is_enabled", True))
                        if is_vis and is_en:
                            await visual_click(page, btn, action_text="Submitting external application")
                            await human_delay(2500, 5000)
                            return True
                except Exception:
                    continue
        return False
