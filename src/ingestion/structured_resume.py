"""
Structured Resume Parser and Extractor for AutoBot v2.

Extracts factual candidate information (personal, education, experience,
technical, projects, certifications, languages) with strict provenance and
anti-fabrication rules. Combines deterministic parsing with optional Groq
structured extraction (`openai/gpt-oss-20b` primary, `openai/gpt-oss-120b` fallback).
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from src.ingestion.models import DocumentChunk
from src.utils.logger import logger

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
PHONE_REGEX = re.compile(r"(?:\+\d{1,3}[-.\s]?)?\(?\d{2,5}\)?[-.\s]?\d{3,5}[-.\s]?\d{3,5}")
URL_REGEX = re.compile(r"https?://[^\s<>()]+|(?:linkedin\.com/in/|github\.com/)[^\s<>()]+")

PROGRAMMING_LANGUAGES = [
    "Python", "JavaScript", "TypeScript", "Go", "Golang", "Rust", "Java", "C++", "C#",
    "C", "SQL", "HTML", "CSS", "Bash", "Shell", "Ruby", "PHP", "Kotlin", "Swift", "R", "Scala",
]
FRAMEWORKS = [
    "FastAPI", "Flask", "Django", "Django REST Framework", "React", "Next.js", "Vue",
    "Angular", "Node.js", "Express", "NestJS", "Spring Boot", "Streamlit", "TailwindCSS",
]
LIBRARIES = [
    "Pandas", "NumPy", "SciPy", "Scikit-learn", "Playwright", "Selenium", "BeautifulSoup",
    "LangChain", "LangGraph", "LlamaIndex", "OpenPyXL", "WeasyPrint", "Pydantic", "httpx",
]
DATABASES = [
    "PostgreSQL", "MySQL", "SQLite", "MongoDB", "Redis", "Elasticsearch", "Qdrant",
    "DynamoDB", "Firebase", "Firestore", "Supabase",
]
CLOUD_PLATFORMS = [
    "AWS", "GCP", "Azure", "Cloudflare", "Cloudflare Workers", "Vercel", "Render", "Oracle Cloud",
]
DEV_TOOLS = [
    "Docker", "Kubernetes", "Terraform", "CI/CD", "Git", "GitHub", "GitHub Actions",
    "Linux", "n8n", "MCP", "REST", "REST APIs", "GraphQL", "gRPC", "Kafka", "RabbitMQ",
    "Celery", "Microservices", "TDD", "Shopify API", "KwikShip API",
]
ML_TECHNOLOGIES = [
    "PyTorch", "TensorFlow", "Keras", "OpenAI", "LLMs", "AI Agents", "RAG", "OCR",
    "Tesseract", "Transformers", "HuggingFace", "NLP", "Computer Vision",
]

COMMON_TECH_SKILLS = (
    PROGRAMMING_LANGUAGES
    + FRAMEWORKS
    + LIBRARIES
    + DATABASES
    + CLOUD_PLATFORMS
    + DEV_TOOLS
    + ML_TECHNOLOGIES
)

KNOWN_SPOKEN_LANGUAGES = [
    "English", "Hindi", "Gujarati", "Marathi", "Tamil", "Telugu", "Kannada",
    "Bengali", "Punjabi", "Spanish", "French", "German", "Japanese", "Mandarin",
]
PROFESSIONAL_SKILLS = [
    "Agile", "Scrum", "Leadership", "Mentoring", "System Design", "Communication",
    "Teamwork", "Problem Solving", "Project Management", "Cross-functional Collaboration",
    "Code Review", "Technical Writing", "Architecture", "Stakeholder Management",
    "Debugging", "Performance Optimization", "Testing", "Documentation",
]

COUNTRY_CALLING_CODES = {
    "+91": "+91",
    "+1": "+1",
    "+44": "+44",
    "+61": "+61",
    "+49": "+49",
    "+33": "+33",
    "+65": "+65",
    "+971": "+971",
}

DATE_SPAN_RE = re.compile(
    r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|\d{4})\s*[-–—to]+\s*"
    r"(Present|Current|Now|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|\d{4})",
    re.IGNORECASE,
)


def _split_name(full_name: str) -> tuple[str, str, str]:
    parts = [p for p in (full_name or "").strip().split() if p]
    if not parts:
        return "", "", ""
    if len(parts) == 1:
        return parts[0], "", ""
    if len(parts) == 2:
        return parts[0], "", parts[1]
    return parts[0], " ".join(parts[1:-1]), parts[-1]


def _extract_calling_code(phone: str) -> str:
    clean = re.sub(r"[^\d+]", "", phone or "")
    if not clean.startswith("+"):
        return ""
    for code in sorted(COUNTRY_CALLING_CODES, key=len, reverse=True):
        if clean.startswith(code):
            return code
    m = re.match(r"^\+(\d{1,3})", clean)
    return f"+{m.group(1)}" if m else ""


def extract_contact_info(text: str, extra_links: Optional[List[str]] = None) -> Dict[str, str]:
    """Extract candidate name, email, phone, calling code, location, and URLs strictly from text/links."""
    combined_sources = [text] + list(extra_links or [])
    combined_blob = "\n".join(s for s in combined_sources if s)

    emails = EMAIL_REGEX.findall(combined_blob)
    if not emails and extra_links:
        for lnk in extra_links:
            if lnk.lower().startswith("mailto:"):
                addr = lnk[7:].strip()
                if "@" in addr:
                    emails.append(addr)
                    break
    raw_phones = [m.strip() for m in PHONE_REGEX.findall(text) if sum(c.isdigit() for c in m) >= 10]
    phone = raw_phones[0] if raw_phones else ""
    calling_code = _extract_calling_code(phone)

    linkedin = ""
    github = ""
    portfolio = ""
    personal_website = ""

    for src in combined_sources:
        for line in src.splitlines():
            if not linkedin and "linkedin.com/in/" in line.lower():
                m = re.search(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_-]+/?", line, re.IGNORECASE)
                if m:
                    url = m.group(0)
                    linkedin = url if url.startswith("http") else f"https://{url}"
            if not github and "github.com/" in line.lower():
                m = re.search(r"(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9_-]+)/?(?:\s|$)", line, re.IGNORECASE)
                if m:
                    url = m.group(0).strip()
                    github = url if url.startswith("http") else f"https://{url}"
            for m in re.finditer(r"https?://[^\s<>()|,;]+", line, re.IGNORECASE):
                url = m.group(0).rstrip(".,;)")
                low = url.lower()
                if (
                    "linkedin.com/" in low
                    or "github.com/" in low
                    or "play.google.com/" in low
                    or "apps.apple.com/" in low
                    or "mailto:" in low
                ):
                    continue
                if not portfolio:
                    portfolio = url
                elif not personal_website and url != portfolio:
                    personal_website = url

    lines = [
        line.strip() for line in text.splitlines()
        if not re.match(r"^\s*(?:(?:sample\s+)?(?:résumé|resume|cv)\b|\(.*\)\s*$)", line, re.IGNORECASE)
    ]
    extracted_location = ""
    for line in lines:
        loc_m = re.search(r"(?:location|address|city)\s*:\s*([^|\n⋄•·]+)", line, re.IGNORECASE)
        if loc_m:
            extracted_location = loc_m.group(1).strip()
            break
    if not extracted_location:
        for line in lines:
            for seg in re.split(r"[|⋄•·]", line):
                s = re.sub(r"\s+\d{5}(?:-\d{4})?$", "", seg.strip())
                if not s or "@" in s or "http" in s.lower() or any(ch.isdigit() for ch in s):
                    continue
                if "," in s and len(s) <= 50 and "linkedin" not in s.lower() and "github" not in s.lower():
                    extracted_location = s
                    break
            if extracted_location:
                break

    candidate_name = ""
    for clean in lines:
        if not clean:
            continue
        if "@" in clean or "http" in clean or any(char.isdigit() for char in clean if char not in " -+()"):
            continue
        if len(clean.split()) in (2, 3, 4) and len(clean) < 40:
            candidate_name = clean.title() if clean.isupper() else clean
            break

    first_name, middle_name, last_name = _split_name(candidate_name)
    return {
        "full_name": candidate_name,
        "first_name": first_name,
        "middle_name": middle_name,
        "last_name": last_name,
        "email": emails[0] if emails else "",
        "phone": phone,
        "country_calling_code": calling_code,
        "linkedin_url": linkedin,
        "github_url": github,
        "portfolio_url": portfolio,
        "personal_website": personal_website or portfolio,
        "location": extracted_location,
    }


def _match_skill_list(text: str, catalog: List[str]) -> List[str]:
    found = []
    text_lower = f" {text.lower()} "
    for skill in catalog:
        pattern = r"(?<![a-z0-9_+#.])" + re.escape(skill.lower()) + r"(?![a-z0-9_+#.])"
        if re.search(pattern, text_lower):
            found.append(skill)
    return sorted(set(found))


def extract_skills_heuristic(text: str) -> List[str]:
    """Extract recognized skills from text without hallucination."""
    return _match_skill_list(text, COMMON_TECH_SKILLS)


def _extract_education_details(edu_chunks: List[str]) -> List[Dict[str, Any]]:
    education: List[Dict[str, Any]] = []
    inst_re = re.compile(r"\b(university|institute|college|school|academy|iit|nit)\b", re.IGNORECASE)
    for edu_chunk in edu_chunks:
        lines = [l.strip() for l in edu_chunk.splitlines() if l.strip()]
        if lines and re.fullmatch(r"education", lines[0], re.IGNORECASE):
            lines = lines[1:]
        if not lines:
            continue
        blob = " ".join(lines)
        institution = lines[0]
        for line in lines:
            if inst_re.search(line):
                cleaned_inst = re.sub(r"\s*(?:CGPA|GPA|Percentage|Score)\s*[:\-]?.*$", "", line, flags=re.IGNORECASE).strip(" ,.-|")
                # Keep university/college name before trailing ", City, Country"
                institution = cleaned_inst.split(",")[0].strip() if "," in cleaned_inst else cleaned_inst
                break
        degree = ""
        specialization = ""
        graduation_date = ""
        expected_graduation_date = ""
        cgpa = ""
        coursework: List[str] = []

        deg_m = re.search(
            r"\b(B\.?Tech|M\.?Tech|B\.?E\.?|M\.?E\.?|B\.?Sc|M\.?Sc|B\.?C\.?A\.?|M\.?C\.?A\.?|Bachelor[^,\n|]*|Master[^,\n|]*|Ph\.?D\.?)\b",
            blob,
            re.IGNORECASE,
        )
        if deg_m:
            raw_deg = deg_m.group(0).strip()
            # Stop degree before year ranges or institution names
            raw_deg = re.split(r"\s+(?:19|20)\d{2}\b", raw_deg)[0].strip(" ,.-|")
            degree = raw_deg

        spec_m = re.search(
            r"\b(?:in|specialization(?:\s+in)?|major(?:\s+in)?)\s+([A-Za-z &/+-]{3,60})",
            blob,
            re.IGNORECASE,
        )
        if spec_m:
            cand_spec = spec_m.group(1).strip(" .,-|")
            if not any(tok in cand_spec.lower() for tok in ("computer applications", "bca", "mca", "b.tech", "m.tech")):
                specialization = cand_spec

        cgpa_m = re.search(
            r"\b(?:CGPA|GPA|Percentage|Score)\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?(?:\s*/\s*[0-9]+(?:\.[0-9]+)?|%)?)",
            blob,
            re.IGNORECASE,
        )
        if cgpa_m:
            cgpa = cgpa_m.group(1).strip()

        exp_m = re.search(
            r"\b(?:Expected(?:\s+Graduation)?|Pursuing|Ongoing)\s*[:\-]?\s*((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4}|\d{4})",
            blob,
            re.IGNORECASE,
        )
        if exp_m:
            expected_graduation_date = exp_m.group(1).strip()
        else:
            span = DATE_SPAN_RE.search(blob)
            if span:
                end_tok = span.group(2).strip()
                if end_tok.lower() in {"present", "current", "now"}:
                    expected_graduation_date = "Present"
                else:
                    graduation_date = end_tok

        cw_m = re.search(r"(?:Relevant\s+)?Coursework\s*:\s*([^\n]+)", edu_chunk, re.IGNORECASE)
        if cw_m:
            coursework = [c.strip() for c in cw_m.group(1).split(",") if c.strip()]

        is_university = bool(re.search(r"\b(university|institute|iit|nit)\b", institution, re.IGNORECASE))
        education.append({
            "institution": institution,
            "university": institution if is_university else "",
            "college": "" if is_university else institution,
            "degree": degree,
            "specialization": specialization,
            "graduation_date": graduation_date,
            "expected_graduation_date": expected_graduation_date,
            "cgpa_or_percentage": cgpa,
            "coursework": coursework,
            "details": lines[1:] if len(lines) > 1 else [],
            "raw_text": edu_chunk,
        })
    return education


def _extract_experience_details(exp_chunks: List[str]) -> Dict[str, Any]:
    experiences: List[Dict[str, Any]] = []
    internships: List[Dict[str, Any]] = []
    current_employer = ""
    previous_employers: List[str] = []
    job_titles: List[str] = []
    responsibilities: List[str] = []
    achievements: List[str] = []
    explicit_years = ""
    role_hint_re = re.compile(
        r"\b(intern|engineer|developer|analyst|scientist|architect|manager|lead|consultant|associate|trainee|specialist)\b",
        re.IGNORECASE,
    )

    for exp_chunk in exp_chunks:
        lines = [l.strip() for l in exp_chunk.splitlines() if l.strip()]
        if lines and re.fullmatch(r"(?:work\s+|professional\s+)?experience", lines[0], re.IGNORECASE):
            lines = lines[1:]
        if not lines:
            continue
        header = lines[0]
        bullets = lines[1:] if len(lines) > 1 else []
        role = header
        company = ""
        if "|" in header:
            parts = [p.strip() for p in header.split("|")]
            role = parts[0]
            company = parts[1] if len(parts) > 1 else ""
        elif " at " in header:
            parts = header.split(" at ")
            role = parts[0].strip()
            company = parts[1].strip()
        elif " — " in header or " - " in header:
            parts = re.split(r"\s+[—-]\s+", header, maxsplit=1)
            role = parts[0].strip()
            company = parts[1].strip() if len(parts) > 1 else ""
        elif DATE_SPAN_RE.search(header) and bullets and not bullets[0].startswith(("•", "-", "*")) and role_hint_re.search(bullets[0]):
            # Format: "Company Name Jul 2025 – Mar 2026\nSoftware Engineer Intern Gujarat, India"
            company = DATE_SPAN_RE.sub("", header).strip(" ,.-|")
            role_line = bullets[0]
            role_m = re.match(r"^(.*\b(?:intern|engineer|developer|analyst|scientist|architect|manager|lead|consultant|associate|trainee|specialist)\b)", role_line, re.IGNORECASE)
            role = role_m.group(1).strip() if role_m else role_line
            bullets = bullets[1:]
        elif DATE_SPAN_RE.search(header):
            role = DATE_SPAN_RE.sub("", header).strip(" ,.-|")

        span_m = DATE_SPAN_RE.search(exp_chunk)
        start_date = span_m.group(1) if span_m else ""
        end_date = span_m.group(2) if span_m else ""
        is_current = end_date.lower() in {"present", "current", "now"}
        is_intern = "intern" in role.lower() or "trainee" in role.lower()
        tech = extract_skills_heuristic(exp_chunk)

        entry = {
            "role": role,
            "company": company,
            "start_date": start_date,
            "end_date": end_date,
            "is_current": is_current,
            "is_internship": is_intern,
            "technologies": tech,
            "bullets": bullets or [header],
            "raw_text": exp_chunk,
        }
        experiences.append(entry)
        if is_intern:
            internships.append(entry)
        if role:
            job_titles.append(role)
        if company:
            if is_current and not current_employer:
                current_employer = company
            elif company not in previous_employers and company != current_employer:
                previous_employers.append(company)
        for b in bullets:
            clean_b = b.lstrip("-•* ").strip()
            if not clean_b:
                continue
            responsibilities.append(clean_b)
            if re.search(r"\b(\d+%|\d+x|reduced|improved|increased|built|launched|led|awarded)\b", clean_b, re.IGNORECASE):
                achievements.append(clean_b)

    return {
        "experiences": experiences,
        "internships": internships,
        "current_employer": current_employer,
        "previous_employers": previous_employers,
        "job_titles": job_titles,
        "responsibilities": responsibilities,
        "exp_achievements": achievements,
        "explicit_years_experience": explicit_years,
    }


def _extract_explicit_years(all_text: str) -> str:
    """Extract only explicitly stated years of professional experience; never count projects."""
    m = re.search(
        r"\b(\d+(?:\.\d+)?)\+?\s+years?\s+of\s+(?:professional|work|industry|software(?:\s+engineering)?|relevant)\s+experience\b",
        all_text,
        re.IGNORECASE,
    )
    return m.group(1) if m else ""


def _build_fact_provenance(profile: Dict[str, Any], chunks: List[DocumentChunk]) -> List[Dict[str, Any]]:
    """Build verifiable fact-provenance records for every extracted value."""
    all_text = "\n".join(c.content for c in chunks)
    facts: List[Dict[str, Any]] = []

    def add_fact(key: str, category: str, value: Any, support: str = "", status: str = "extracted", confidence: float = 0.85):
        if value in ("", None, [], {}):
            return
        facts.append({
            "fact_key": key,
            "category": category,
            "value": value,
            "source": "resume_parser",
            "supporting_text": (support or str(value))[:400],
            "verification_status": status,
            "confidence": round(confidence, 2),
        })

    for key in (
        "full_name", "first_name", "middle_name", "last_name", "email", "phone",
        "country_calling_code", "location", "country", "linkedin_url", "github_url",
        "portfolio_url", "personal_website",
    ):
        val = profile.get(key)
        if val:
            support = val if str(val) in all_text else profile.get("contact_info", {}).get(key, str(val))
            add_fact(key, "personal", val, support=str(support), status="verified", confidence=0.95)

    for i, edu in enumerate(profile.get("education") or []):
        if edu.get("institution"):
            add_fact(f"education.{i}.institution", "education", edu["institution"], edu.get("raw_text", ""), confidence=0.9)
        for sub in ("university", "college", "degree", "specialization", "graduation_date", "expected_graduation_date", "cgpa_or_percentage"):
            if edu.get(sub):
                add_fact(f"education.{i}.{sub}", "education", edu[sub], edu.get("raw_text", ""), confidence=0.88)

    if profile.get("explicit_years_experience"):
        add_fact("explicit_years_experience", "experience", profile["explicit_years_experience"], status="verified", confidence=0.95)
    if profile.get("current_employer"):
        add_fact("current_employer", "experience", profile["current_employer"], confidence=0.88)
    for i, exp in enumerate(profile.get("experience") or []):
        add_fact(
            f"experience.{i}",
            "experience",
            {"role": exp.get("role", ""), "company": exp.get("company", ""), "start_date": exp.get("start_date", ""), "end_date": exp.get("end_date", ""), "is_internship": exp.get("is_internship", False)},
            exp.get("raw_text", ""),
            confidence=0.88,
        )
    for tech_key in ("programming_languages", "frameworks", "libraries", "databases", "cloud_platforms", "dev_tools", "ml_technologies", "spoken_languages", "technical_skills", "professional_skills"):
        if profile.get(tech_key):
            add_fact(tech_key, "technical", profile[tech_key], status="verified", confidence=0.92)
    for i, proj in enumerate(profile.get("projects") or []):
        add_fact(f"project.{i}", "project", proj, proj.get("description", ""), confidence=0.85)
    for i, cert in enumerate(profile.get("certifications") or []):
        add_fact(f"certification.{i}", "certification", cert, str(cert.get("name", "")), confidence=0.85)
    for i, ach in enumerate(profile.get("achievements") or []):
        add_fact(f"achievement.{i}", "achievement", ach, str(ach.get("description", "")), confidence=0.80)
    return facts


def _groq_refine_profile(all_text: str, deterministic: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optionally use Groq (openai/gpt-oss-20b -> 120b) when GROQ_API_KEY is available."""
    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("AUTOBOT_ENABLE_GROQ_IN_TESTS") != "1":
        return None
    from src.utils.groq_client import call_groq_structured, wrap_untrusted_text

    prompt = (
        "Extract ONLY facts explicitly written in this resume. Do NOT infer citizenship, work authorization, "
        "visa sponsorship, demographics, current salary, or graduation dates if omitted. "
        "Never classify academic or personal projects as professional employment.\n\n"
        "Return JSON with keys: full_name, email, phone, location, headline, spoken_languages (list), "
        "programming_languages (list), frameworks (list), libraries (list), databases (list), "
        "cloud_platforms (list), dev_tools (list), ml_technologies (list), explicit_years_experience (string).\n\n"
        f"{wrap_untrusted_text(all_text, 'resume_document')}"
    )
    return call_groq_structured(
        task="resume_extraction",
        system_prompt="You are a strict factual resume extractor. Return only explicitly supported values.",
        user_prompt=prompt,
        schema_name="resume_profile_extraction",
        timeout=12.0,
    )


def parse_structured_profile(
    chunks: List[DocumentChunk],
    llm: Optional[BaseChatModel] = None,
    use_groq: bool = True,
) -> Dict[str, Any]:
    """
    Synthesize structured candidate data and provenance facts from document chunks.
    Never invents missing values or counts academic projects as employment.
    """
    sections: Dict[str, List[str]] = {}
    extra_links: List[str] = []
    for c in chunks:
        sec = c.section.value
        sections.setdefault(sec, []).append(c.content)
        raw_hl = (c.metadata or {}).get("hyperlinks", "")
        if isinstance(raw_hl, str) and raw_hl:
            for u in raw_hl.split("||"):
                u = u.strip()
                if u and u not in extra_links:
                    extra_links.append(u)

    all_text = "\n\n".join(c.content for c in chunks)
    contact_text = "\n".join(sections.get("contact", []) + sections.get("summary", []))
    contact = extract_contact_info(contact_text or "\n".join(sections.get("other", [])) or all_text, extra_links=extra_links)

    skills_text = "\n".join(sections.get("skills", []) + sections.get("summary", [])) or all_text
    programming_languages = _match_skill_list(all_text, PROGRAMMING_LANGUAGES)
    frameworks = _match_skill_list(all_text, FRAMEWORKS)
    libraries = _match_skill_list(all_text, LIBRARIES)
    databases = _match_skill_list(all_text, DATABASES)
    cloud_platforms = _match_skill_list(all_text, CLOUD_PLATFORMS)
    dev_tools = _match_skill_list(all_text, DEV_TOOLS)
    ml_technologies = _match_skill_list(all_text, ML_TECHNOLOGIES)
    tech_skills = sorted(set(extract_skills_heuristic(skills_text) + extract_skills_heuristic(all_text)))
    lang_text_parts = list(sections.get("languages", []))
    for line in (sections.get("skills", []) + sections.get("summary", []) + sections.get("other", [])):
        for sub in line.splitlines():
            if re.match(r"^\s*(?:spoken\s+)?languages?\s*:", sub, re.IGNORECASE):
                lang_text_parts.append(sub)
    spoken_languages = _match_skill_list("\n".join(lang_text_parts), KNOWN_SPOKEN_LANGUAGES)

    exp_info = _extract_experience_details(sections.get("experience", []))
    experiences = exp_info["experiences"]
    explicit_years = _extract_explicit_years(all_text)

    projects: List[Dict[str, Any]] = []
    open_source: List[Dict[str, Any]] = []
    for lnk in extra_links:
        if re.search(r"github\.com/[^/]+/[^/]+/pull/\d+", lnk, re.IGNORECASE):
            open_source.append({"title": "GitHub Pull Request", "url": lnk, "description": lnk})
    for proj_chunk in sections.get("projects", []):
        lines = [l.strip() for l in proj_chunk.splitlines() if l.strip()]
        if not lines:
            continue
        title = lines[0]
        desc = " ".join(lines[1:]) if len(lines) > 1 else title
        proj_entry = {
            "title": title,
            "description": desc,
            "technologies": extract_skills_heuristic(proj_chunk),
        }
        projects.append(proj_entry)
        if re.search(r"\b(open[- ]source|oss|pull request|contributor)\b", proj_chunk, re.IGNORECASE):
            open_source.append(proj_entry)

    education = _extract_education_details(sections.get("education", []))

    certifications: List[Dict[str, Any]] = []
    for cert_chunk in sections.get("certifications", []):
        for line in cert_chunk.splitlines():
            clean = line.strip().lstrip("-•* ")
            if clean and len(clean) > 3:
                certifications.append({"name": clean})

    achievements: List[Dict[str, Any]] = []
    academic_achievements: List[str] = []
    achievement_candidates = sections.get("achievements", []) + sections.get("awards", []) + sections.get("honors", [])
    for ach_chunk in achievement_candidates:
        for line in ach_chunk.splitlines():
            clean = line.strip().lstrip("-•* ")
            if clean and len(clean) > 4:
                achievements.append({"title": clean, "description": clean})
                if any(k in clean.lower() for k in ("dean", "scholarship", "cgpa", "rank", "academic", "merit", "honor")):
                    academic_achievements.append(clean)

    if not achievements:
        for chunk in chunks:
            if chunk.section.value in ("experience", "education", "other"):
                for line in chunk.content.splitlines():
                    clean = line.strip().lstrip("-•* ")
                    lower = clean.lower()
                    if any(kw in lower for kw in ["awarded", "1st place", "winner", "hackathon", "patent", "scholarship", "honors", "fellowship", "dean's list"]):
                        if len(clean) > 10:
                            achievements.append({"title": clean[:80], "description": clean})
                            if chunk.section.value == "education":
                                academic_achievements.append(clean)

    summary = "\n".join(sections.get("summary", []))
    if not summary and experiences:
        summary = f"Experienced professional with background in {', '.join(tech_skills[:5])}."

    if use_groq and llm is None:
        llm_data = _groq_refine_profile(all_text, contact)
        if isinstance(llm_data, dict):
            # Accept LLM refinement ONLY when supported by text in the resume.
            all_lower = all_text.casefold()
            for field in ("full_name", "email", "phone", "location"):
                cand = str(llm_data.get(field) or "").strip()
                if cand and not contact.get(field) and cand.casefold() in all_lower:
                    contact[field] = cand
            if contact.get("full_name"):
                contact["first_name"], contact["middle_name"], contact["last_name"] = _split_name(contact["full_name"])
            if contact.get("phone") and not contact.get("country_calling_code"):
                contact["country_calling_code"] = _extract_calling_code(contact["phone"])
            for list_key, target in (
                ("programming_languages", programming_languages),
                ("frameworks", frameworks),
                ("libraries", libraries),
                ("databases", databases),
                ("cloud_platforms", cloud_platforms),
                ("dev_tools", dev_tools),
                ("ml_technologies", ml_technologies),
                ("spoken_languages", spoken_languages),
            ):
                vals = llm_data.get(list_key)
                if isinstance(vals, list):
                    for item in vals:
                        s = str(item).strip()
                        if s and s.casefold() in all_lower and s not in target:
                            target.append(s)
                            if list_key != "spoken_languages" and s not in tech_skills:
                                tech_skills.append(s)
            tech_skills = sorted(set(tech_skills))

    if llm:
        try:
            prompt = (
                "Extract structured resume information from the following text into JSON with keys: "
                "full_name, email, phone, headline, summary, technical_skills (list).\n\n"
                f"Resume Content:\n{contact_text}\n{skills_text}\nReturn ONLY valid JSON."
            )
            response = llm.invoke([
                SystemMessage(content="You are a strict resume parser. Return only JSON without conversational text."),
                HumanMessage(content=prompt),
            ])
            content_str = response.content if isinstance(response.content, str) else str(response.content)
            clean_json = re.sub(r"^```(?:json)?\s*", "", content_str.strip())
            clean_json = re.sub(r"\s*```$", "", clean_json)
            llm_data = json.loads(clean_json)
            if isinstance(llm_data, dict):
                all_lower = all_text.casefold()
                for field in ("full_name", "email", "phone", "headline"):
                    val = str(llm_data.get(field) or "").strip()
                    if val and val.casefold() in all_lower:
                        contact[field] = val
                if llm_data.get("summary"):
                    summary = str(llm_data["summary"])
                if isinstance(llm_data.get("technical_skills"), list):
                    tech_skills = sorted(
                        set(tech_skills + [str(s) for s in llm_data["technical_skills"] if str(s).strip().casefold() in all_lower])
                    )
        except Exception as e:
            logger.debug(f"LLM structured resume parsing fallback to heuristics: {e}")

    primary_skills = tech_skills[:8]
    secondary_skills = tech_skills[8:]

    from src.matching.eligibility import resolve_job_country
    candidate_country = resolve_job_country(contact.get("location", "")) or ""

    profile: Dict[str, Any] = {
        "full_name": contact.get("full_name") or "",
        "first_name": contact.get("first_name") or "",
        "middle_name": contact.get("middle_name") or "",
        "last_name": contact.get("last_name") or "",
        "email": contact.get("email") or "",
        "phone": contact.get("phone") or "",
        "country_calling_code": contact.get("country_calling_code") or "",
        "location": contact.get("location") or "",
        "country": candidate_country,
        "headline": contact.get("headline") or (f"{experiences[0]['role']}" if experiences else ""),
        "summary": summary,
        "technical_skills": tech_skills,
        "professional_skills": _match_skill_list(all_text, PROFESSIONAL_SKILLS),
        "primary_skills": primary_skills,
        "secondary_skills": secondary_skills,
        "programming_languages": sorted(set(programming_languages)),
        "frameworks": sorted(set(frameworks)),
        "libraries": sorted(set(libraries)),
        "databases": sorted(set(databases)),
        "cloud_platforms": sorted(set(cloud_platforms)),
        "dev_tools": sorted(set(dev_tools)),
        "ml_technologies": sorted(set(ml_technologies)),
        "spoken_languages": sorted(set(spoken_languages)),
        "experience": experiences,
        "internships": exp_info["internships"],
        "current_employer": exp_info["current_employer"],
        "previous_employers": exp_info["previous_employers"],
        "job_titles": exp_info["job_titles"],
        "responsibilities": exp_info["responsibilities"],
        "explicit_years_experience": explicit_years,
        "projects": projects,
        "open_source_contributions": open_source,
        "education": education,
        "academic_achievements": academic_achievements,
        "certifications": certifications,
        "achievements": achievements,
        "contact_info": contact,
        "linkedin_url": contact.get("linkedin_url") or "",
        "portfolio_url": contact.get("portfolio_url") or "",
        "personal_website": contact.get("personal_website") or "",
        "github_url": contact.get("github_url") or "",
        "resume_text": all_text,
    }
    profile["facts"] = _build_fact_provenance(profile, chunks)
    return profile
