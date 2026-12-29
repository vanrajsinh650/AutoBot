/**
 * AutoBot Production Worker (Cloudflare Workers + D1 + KV + Workers Static Assets)
 *
 * Hosts the AutoBot Mission Control dashboard, multi-tenant auth, D1 storage,
 * resume parsing, live public ATS discovery, deterministic matching,
 * application pack preparation, Q&A memory, alerts, and tracker.
 */

const CSP =
  "default-src 'self'; " +
  "script-src 'self' 'sha256-UNxUoCAnvsGJxRESxRUD5GVJhMXl0f2q3EM/1+nJ9y4='; " +
  "style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data: blob:; " +
  "connect-src 'self' blob:; " +
  "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'";

const TECH_SKILLS = [
  "python", "fastapi", "django", "flask", "aiohttp", "javascript", "typescript",
  "react", "next.js", "vue", "node.js", "sql", "postgresql", "sqlite", "mysql",
  "mongodb", "redis", "qdrant", "docker", "kubernetes", "aws", "gcp", "azure",
  "cloudflare", "workers", "terraform", "linux", "git", "ci/cd", "github actions",
  "playwright", "selenium", "langchain", "langgraph", "openai", "gemini", "pytorch",
  "tensorflow", "scikit-learn", "pandas", "numpy", "go", "golang", "rust", "java",
  "c++", "graphql", "rest", "microservices", "kafka", "rabbitmq", "tailwind",
  "html", "css", "machine learning", "nlp", "rag", "llm", "devops", "sre"
];

const SENIOR_BLACKLIST = [
  "10+ years", "15+ years", "senior", "sr.", "sr ", "lead ", "principal",
  "staff", "director", "vp ", "head of", "architect", "manager"
];

const COMMON_QUESTIONS = [
  { id: "years_of_experience", label: "Years of experience", type: "text", default: "2" },
  { id: "work_authorization", label: "Authorized to work?", type: "select", options: ["Yes", "No"], default: "Yes" },
  { id: "sponsorship_required", label: "Require visa sponsorship?", type: "select", options: ["No", "Yes"], default: "No" },
  { id: "willing_to_relocate", label: "Willing to relocate?", type: "select", options: ["Yes", "No"], default: "Yes" },
  { id: "notice_period", label: "Notice period", type: "text", default: "Immediate / 2 weeks" },
  { id: "expected_salary", label: "Expected compensation", type: "text", default: "Competitive" }
];

const PUBLIC_EXACT_PATHS = new Set([
  "/", "/api/v1/architecture"
]);
const STATUS_PATHS = new Set([
  "/api/status", "/api/v1/system/status", "/api/browser/health", "/api/v1/system/browser/health"
]);

function nowIso() {
  return new Date().toISOString();
}

function addSecurityHeaders(res, pathname) {
  const headers = new Headers(res.headers);
  headers.set("Content-Security-Policy", CSP);
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("X-Frame-Options", "DENY");
  headers.set("Cross-Origin-Resource-Policy", "same-origin");
  headers.set("Permissions-Policy", "camera=(), microphone=(), geolocation=()");
  headers.set("X-Robots-Tag", "noindex, nofollow, noarchive");
  headers.set("Strict-Transport-Security", "max-age=31536000");
  if (pathname.startsWith("/static/vendor/") || pathname.startsWith("/static/assets/")) {
    if (res.status === 200) headers.set("Cache-Control", "private, max-age=3600");
  } else {
    headers.set("Cache-Control", "private, no-store");
  }
  return new Response(res.body, { status: res.status, statusText: res.statusText, headers });
}

function jsonResponse(data, status = 200, extraHeaders = {}) {
  const headers = new Headers({ "Content-Type": "application/json; charset=utf-8", ...extraHeaders });
  return new Response(JSON.stringify(data), { status, headers });
}

function parseJsonSafe(raw, fallback) {
  if (!raw) return fallback;
  if (typeof raw !== "string") return raw;
  try {
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

async function readJsonBody(request, fallback = null) {
  try {
    return await request.json();
  } catch {
    return fallback;
  }
}

function toHex(buffer) {
  return Array.from(new Uint8Array(buffer))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

async function sha256Hex(input) {
  const bytes = typeof input === "string" ? new TextEncoder().encode(input) : input;
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return toHex(digest);
}

function randomToken(bytes = 32) {
  const buf = new Uint8Array(bytes);
  crypto.getRandomValues(buf);
  let bin = "";
  for (const b of buf) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

async function hashPassword(password, saltHex = null) {
  const salt = saltHex || toHex(crypto.getRandomValues(new Uint8Array(16)));
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(password),
    "PBKDF2",
    false,
    ["deriveBits"]
  );
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt: new TextEncoder().encode(salt), iterations: 100000, hash: "SHA-256" },
    key,
    256
  );
  return `pbkdf2_sha256:100000:${salt}:${toHex(bits)}`;
}

async function verifyPassword(password, stored) {
  if (!stored || typeof stored !== "string") return false;
  const parts = stored.split(":");
  if (parts.length !== 4 || parts[0] !== "pbkdf2_sha256") return false;
  const derived = await hashPassword(password, parts[2]);
  return timingSafeEqual(derived, stored);
}

function parseCookies(header) {
  const out = {};
  if (!header) return out;
  for (const part of header.split(";")) {
    const idx = part.indexOf("=");
    if (idx > 0) {
      out[part.slice(0, idx).trim()] = decodeURIComponent(part.slice(idx + 1).trim());
    }
  }
  return out;
}

function extractToken(request) {
  const auth = request.headers.get("Authorization");
  if (auth && auth.startsWith("Bearer ")) return auth.slice(7).trim();
  const cookies = parseCookies(request.headers.get("Cookie"));
  return cookies.auth_token || null;
}

async function checkRateLimit(env, key, limit, windowSec) {
  if (!env.KV) return 0;
  try {
    const bucketKey = `rl:${key}`;
    const raw = await env.KV.get(bucketKey);
    const now = Math.floor(Date.now() / 1000);
    let rec = raw ? parseJsonSafe(raw, null) : null;
    if (!rec || rec.resetAt <= now) {
      rec = { count: 1, resetAt: now + windowSec };
      await env.KV.put(bucketKey, JSON.stringify(rec), { expirationTtl: Math.max(60, windowSec) });
      return 0;
    }
    if (rec.count >= limit) return Math.max(1, rec.resetAt - now);
    rec.count += 1;
    await env.KV.put(bucketKey, JSON.stringify(rec), { expirationTtl: Math.max(60, rec.resetAt - now) });
    return 0;
  } catch {
    return 0;
  }
}

async function validateSession(env, token) {
  if (!token) return null;
  const digest = `sha256:${await sha256Hex(token)}`;
  const row = await env.DB.prepare(
    `SELECT s.user_id, s.email, s.expires_at, u.is_admin, u.is_active
     FROM user_sessions s JOIN users u ON u.id = s.user_id
     WHERE s.token = ? LIMIT 1`
  ).bind(digest).first();
  if (!row || !row.is_active) return null;
  if (row.expires_at && new Date(row.expires_at).getTime() < Date.now()) {
    await env.DB.prepare("DELETE FROM user_sessions WHERE token = ?").bind(digest).run();
    return null;
  }
  return { user_id: row.user_id, email: row.email, is_admin: Boolean(row.is_admin) };
}

async function createSession(env, userId, email) {
  const token = randomToken(32);
  const digest = `sha256:${await sha256Hex(token)}`;
  const created = nowIso();
  const expires = new Date(Date.now() + 7 * 24 * 3600 * 1000).toISOString();
  await env.DB.prepare(
    "INSERT INTO user_sessions (token, user_id, email, expires_at, created_at) VALUES (?, ?, ?, ?, ?)"
  ).bind(digest, userId, email, expires, created).run();
  return token;
}

async function auditLog(env, userId, action, details = "") {
  try {
    await env.DB.prepare(
      "INSERT INTO audit_logs (user_id, action, details, created_at) VALUES (?, ?, ?, ?)"
    ).bind(userId, action, String(details).slice(0, 500), nowIso()).run();
  } catch {
    // non-fatal
  }
}

async function ensureUserDefaults(env, userId, email) {
  const now = nowIso();
  const existingProfile = await env.DB.prepare("SELECT id FROM candidate_profiles WHERE user_id = ?").bind(userId).first();
  if (!existingProfile) {
    const localName = (email || "Candidate").split("@")[0].replace(/[._-]+/g, " ");
    await env.DB.prepare(
      `INSERT INTO candidate_profiles (user_id, full_name, email, headline, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?)`
    ).bind(userId, localName, email || "", "Software Engineer", now, now).run();
  }
  const existingPrefs = await env.DB.prepare("SELECT id FROM job_preferences WHERE user_id = ?").bind(userId).first();
  if (!existingPrefs) {
    await env.DB.prepare(
      `INSERT INTO job_preferences (user_id, created_at, updated_at) VALUES (?, ?, ?)`
    ).bind(userId, now, now).run();
  }
}

function formatProfile(row) {
  if (!row) return {};
  return {
    user_id: row.user_id,
    full_name: row.full_name || "",
    email: row.email || "",
    phone: row.phone || "",
    location: row.location || "",
    country: row.country || "",
    headline: row.headline || "",
    summary: row.summary || "",
    technical_skills: parseJsonSafe(row.technical_skills, []),
    primary_skills: parseJsonSafe(row.primary_skills, []),
    secondary_skills: parseJsonSafe(row.secondary_skills, []),
    experience: parseJsonSafe(row.experience, []),
    projects: parseJsonSafe(row.projects, []),
    education: parseJsonSafe(row.education, []),
    certifications: parseJsonSafe(row.certifications, []),
    achievements: parseJsonSafe(row.achievements, []),
    contact_info: parseJsonSafe(row.contact_info, {}),
    linkedin_url: row.linkedin_url || "",
    portfolio_url: row.portfolio_url || "",
    github_url: row.github_url || "",
    updated_at: row.updated_at || "",
  };
}

function formatPreferences(row) {
  if (!row) {
    return {
      employment_types: ["full-time"],
      target_roles: ["Software Engineer"],
      primary_skills: [],
      secondary_skills: [],
      experience_level: "mid-senior",
      work_arrangement: "remote",
      target_locations: [],
      eligible_countries: [],
      min_salary: 0,
      min_fit_threshold: 60,
      screening_answers: {},
    };
  }
  return {
    employment_types: parseJsonSafe(row.employment_types, ["full-time"]),
    target_roles: parseJsonSafe(row.target_roles, ["Software Engineer"]),
    primary_skills: parseJsonSafe(row.primary_skills, []),
    secondary_skills: parseJsonSafe(row.secondary_skills, []),
    experience_level: row.experience_level || "mid-senior",
    work_arrangement: row.work_arrangement || "remote",
    target_locations: parseJsonSafe(row.target_locations, []),
    eligible_countries: parseJsonSafe(row.eligible_countries, []),
    min_salary: Number(row.min_salary || 0),
    min_fit_threshold: Number(row.min_fit_threshold ?? 60),
    screening_answers: parseJsonSafe(row.screening_answers, {}),
  };
}

async function extractDocxText(bytes) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let offset = 0;
  while (offset + 30 <= bytes.length) {
    const sig = view.getUint32(offset, true);
    if (sig !== 0x04034b50) break;
    const compMethod = view.getUint16(offset + 8, true);
    const compSize = view.getUint32(offset + 18, true);
    const nameLen = view.getUint16(offset + 26, true);
    const extraLen = view.getUint16(offset + 28, true);
    const nameBytes = bytes.slice(offset + 30, offset + 30 + nameLen);
    const name = new TextDecoder().decode(nameBytes);
    const dataStart = offset + 30 + nameLen + extraLen;
    if (compSize === 0xffffffff || dataStart + compSize > bytes.length) break;
    const payload = bytes.slice(dataStart, dataStart + compSize);
    if (name === "word/document.xml") {
      let xmlBytes = payload;
      if (compMethod === 8) {
        const ds = new DecompressionStream("deflate-raw");
        const writer = ds.writable.getWriter();
        writer.write(payload);
        writer.close();
        xmlBytes = new Uint8Array(await new Response(ds.readable).arrayBuffer());
      }
      const xml = new TextDecoder().decode(xmlBytes);
      return xml
        .replace(/<\/w:p>/g, "\n")
        .replace(/<[^>]+>/g, " ")
        .replace(/&amp;/g, "&")
        .replace(/&lt;/g, "<")
        .replace(/&gt;/g, ">")
        .replace(/[ \t]+/g, " ")
        .trim();
    }
    offset = dataStart + compSize;
  }
  return "";
}

function extractPdfText(bytes) {
  const latin = new TextDecoder("latin1").decode(bytes);
  const chunks = [];
  const tjMatches = latin.match(/\(([^()\\]{2,300})\)\s*Tj/g) || [];
  for (const m of tjMatches) {
    chunks.push(m.replace(/\)\s*Tj$/, "").slice(1));
  }
  if (chunks.length < 5) {
    const asciiRuns = latin.match(/[A-Za-z0-9@.+:/,\- ]{6,}/g) || [];
    for (const run of asciiRuns) {
      if (!/^(obj|endobj|stream|endstream|xref|trailer|FlateDecode)/.test(run.trim())) {
        chunks.push(run.trim());
      }
    }
  }
  return chunks.join(" ").replace(/\s+/g, " ").trim().slice(0, 60000);
}

function parseResumeText(text, fallbackEmail = "") {
  const clean = (text || "").replace(/\r/g, "");
  const lines = clean.split("\n").map((l) => l.trim()).filter(Boolean);
  const lower = clean.toLowerCase();
  const emailMatch = clean.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/);
  const phoneMatch = clean.match(/(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?){2}\d{4}/);
  const linkedinMatch = clean.match(/https?:\/\/(?:www\.)?linkedin\.com\/in\/[A-Za-z0-9_-]+/i);
  const githubMatch = clean.match(/https?:\/\/(?:www\.)?github\.com\/[A-Za-z0-9_-]+/i);
  const skills = [];
  for (const s of TECH_SKILLS) {
    const escaped = s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    if (new RegExp(`(?:^|[^a-z0-9])${escaped}(?:$|[^a-z0-9])`, "i").test(lower)) {
      skills.push(s.replace(/\b\w/g, (c) => c.toUpperCase()));
    }
  }
  const firstLine = (lines[0] || "").slice(0, 80);
  const fullName = firstLine && !firstLine.includes("@") && firstLine.split(" ").length <= 5 ? firstLine : "";
  const summary = lines.slice(0, 12).join(" ").slice(0, 600);
  return {
    full_name: fullName,
    email: emailMatch ? emailMatch[0] : fallbackEmail,
    phone: phoneMatch ? phoneMatch[0] : "",
    linkedin_url: linkedinMatch ? linkedinMatch[0] : "",
    github_url: githubMatch ? githubMatch[0] : "",
    technical_skills: skills,
    primary_skills: skills.slice(0, 10),
    summary,
    headline: skills.length ? `${skills.slice(0, 3).join(" / ")} Engineer` : "Software Engineer",
    sections: {
      summary: summary ? [summary] : [],
      skills: skills.length ? [skills.join(", ")] : [],
      raw: clean ? [clean.slice(0, 4000)] : [],
    },
  };
}

function stripHtml(html) {
  return String(html || "")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/g, " ")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/\s+/g, " ")
    .trim();
}

function scoreJob(job, profile, prefs) {
  const title = (job.title || "").toLowerCase();
  const desc = (job.description || "").toLowerCase();
  const loc = (job.location || "").toLowerCase();
  const targetRoles = (prefs.target_roles || []).map((r) => String(r).toLowerCase()).filter(Boolean);
  const skills = [
    ...(profile.technical_skills || []),
    ...(profile.primary_skills || []),
    ...(prefs.primary_skills || []),
  ]
    .map((s) => String(s).toLowerCase().trim())
    .filter(Boolean);
  const uniqSkills = Array.from(new Set(skills));

  const matched = [];
  const missing = [];
  for (const s of uniqSkills) {
    if (title.includes(s) || desc.includes(s)) matched.push(s);
  }
  for (const s of TECH_SKILLS) {
    if ((title.includes(s) || desc.includes(s)) && !uniqSkills.includes(s)) {
      missing.push(s);
    }
  }

  let skillScore = uniqSkills.length
    ? Math.min(100, Math.round((matched.length / Math.min(uniqSkills.length, 6)) * 100))
    : 65;
  let roleScore = 50;
  for (const r of targetRoles) {
    const words = r.split(/\s+/).filter((w) => w.length > 2);
    if (title.includes(r)) {
      roleScore = 100;
      break;
    }
    const hits = words.filter((w) => title.includes(w)).length;
    if (words.length && hits > 0) {
      roleScore = Math.max(roleScore, Math.round(55 + (hits / words.length) * 40));
    }
  }
  let locScore = 75;
  const prefLocs = (prefs.target_locations || []).map((x) => String(x).toLowerCase());
  if (job.is_remote || loc.includes("remote")) locScore = 95;
  else if (prefLocs.some((l) => l && loc.includes(l))) locScore = 95;

  const isSeniorBlacklisted =
    SENIOR_BLACKLIST.some((kw) => title.includes(kw)) &&
    !targetRoles.some((r) => SENIOR_BLACKLIST.some((kw) => r.includes(kw)));

  let overall = Math.round(skillScore * 0.45 + roleScore * 0.4 + locScore * 0.15);
  if (isSeniorBlacklisted) overall = Math.min(overall, 42);
  overall = Math.max(15, Math.min(99, overall));

  const eligibility = isSeniorBlacklisted
    ? "ineligible"
    : overall >= (prefs.min_fit_threshold ?? 60)
      ? "eligible"
      : "borderline";

  return {
    overall_score: overall,
    match_score: Number((overall / 100).toFixed(4)),
    eligibility_status: eligibility,
    required_skills_score: skillScore,
    responsibilities_score: Math.round((skillScore + roleScore) / 2),
    target_role_score: roleScore,
    experience_edu_score: isSeniorBlacklisted ? 30 : 80,
    preferred_skills_score: skillScore,
    matched_requirements: matched.slice(0, 12),
    missing_requirements: missing.slice(0, 8),
    explanation: isSeniorBlacklisted
      ? "Filtered for seniority mismatch relative to candidate preferences."
      : `Matched ${matched.length} candidate skills (${matched.slice(0, 4).join(", ") || "general alignment"}) with ${overall}% overall fit.`,
  };
}

function sanitizePublicUrl(raw) {
  if (!raw || typeof raw !== "string") return "";
  try {
    const u = new URL(raw.trim());
    if (u.protocol !== "https:" && u.protocol !== "http:") return "";
    const host = u.hostname.toLowerCase();
    if (host === "localhost" || host === "127.0.0.1" || host.endsWith(".local")) return "";
    return u.toString();
  } catch {
    return "";
  }
}

function detectBoardFromUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return null;
  try {
    const u = new URL(rawUrl.trim());
    const host = u.hostname.toLowerCase();
    const parts = u.pathname.split("/").filter(Boolean);
    if ((host === "boards.greenhouse.io" || host === "job-boards.greenhouse.io") && parts[0]) {
      return { provider: "greenhouse", slug: parts[0].toLowerCase(), board_url: `https://boards.greenhouse.io/${parts[0]}` };
    }
    if (host === "jobs.lever.co" && parts[0]) {
      return { provider: "lever", slug: parts[0].toLowerCase(), board_url: `https://jobs.lever.co/${parts[0]}` };
    }
    if (host === "jobs.ashbyhq.com" && parts[0]) {
      return { provider: "ashby", slug: parts[0].toLowerCase(), board_url: `https://jobs.ashbyhq.com/${parts[0]}` };
    }
    if (host === "jobs.smartrecruiters.com" && parts[0]) {
      return { provider: "smartrecruiters", slug: parts[0].toLowerCase(), board_url: `https://jobs.smartrecruiters.com/${parts[0]}` };
    }
    if (host === "apply.workable.com" && parts[0] && parts[0] !== "j") {
      return { provider: "workable", slug: parts[0].toLowerCase(), board_url: `https://apply.workable.com/${parts[0]}` };
    }
    if (host.endsWith(".recruitee.com")) {
      const slug = host.replace(/\.recruitee\.com$/, "");
      if (slug && slug !== "www") return { provider: "recruitee", slug, board_url: `https://${slug}.recruitee.com` };
    }
    if (host.endsWith(".pinpointhq.com")) {
      const slug = host.replace(/\.pinpointhq\.com$/, "");
      if (slug && slug !== "www") return { provider: "pinpoint", slug, board_url: `https://${slug}.pinpointhq.com` };
    }
    if (host.endsWith(".breezy.hr")) {
      const slug = host.replace(/\.breezy\.hr$/, "");
      if (slug && slug !== "www" && slug !== "app") return { provider: "breezy", slug, board_url: `https://${slug}.breezy.hr` };
    }
  } catch {
    return null;
  }
  return null;
}

async function fetchBoardJobs(source) {
  const slug = encodeURIComponent(source.board_token_or_slug);
  const type = source.source_type;
  const jobs = [];
  const hdrs = { Accept: "application/json", "User-Agent": "AutoBot-Worker/2.0" };
  if (type === "greenhouse") {
    const res = await fetch(`https://boards-api.greenhouse.io/v1/boards/${slug}/jobs?content=true`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (data.jobs || []).slice(0, 40)) {
      const loc = item.location?.name || "";
      const isRemote = /remote/i.test(loc);
      jobs.push({
        stable_id: `greenhouse:${source.board_token_or_slug}:${item.id}`,
        source_name: "Greenhouse",
        title: item.title || "Role",
        company: source.name,
        description: stripHtml(item.content || "").slice(0, 6000) || `${item.title} at ${source.name}`,
        employment_type: "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.updated_at || nowIso(),
        application_url: sanitizePublicUrl(item.absolute_url || ""),
        raw_data: JSON.stringify({ direct_apply_url: item.absolute_url, ats_provider: "greenhouse" }),
      });
    }
  } else if (type === "ashby") {
    const res = await fetch(`https://api.ashbyhq.com/posting-api/job-board/${slug}`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (data.jobs || []).slice(0, 40)) {
      const loc = item.location || "";
      const isRemote = Boolean(item.isRemote) || /remote/i.test(loc);
      jobs.push({
        stable_id: `ashby:${source.board_token_or_slug}:${item.id}`,
        source_name: "Ashby",
        title: item.title || "Role",
        company: source.name,
        description: stripHtml(item.descriptionPlain || item.descriptionHtml || "").slice(0, 6000) || `${item.title} at ${source.name}`,
        employment_type: item.employmentType || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.publishedAt || nowIso(),
        application_url: sanitizePublicUrl(item.applyUrl || item.jobUrl || ""),
        raw_data: JSON.stringify({ direct_apply_url: item.applyUrl || item.jobUrl, ats_provider: "ashby" }),
      });
    }
  } else if (type === "lever") {
    const res = await fetch(`https://api.lever.co/v0/postings/${slug}?mode=json`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (Array.isArray(data) ? data : []).slice(0, 40)) {
      const loc = item.categories?.location || "";
      const isRemote = /remote/i.test(loc) || item.workplaceType === "remote";
      jobs.push({
        stable_id: `lever:${source.board_token_or_slug}:${item.id}`,
        source_name: "Lever",
        title: item.text || "Role",
        company: source.name,
        description: stripHtml(item.descriptionPlain || item.description || "").slice(0, 6000) || `${item.text} at ${source.name}`,
        employment_type: item.categories?.commitment || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.createdAt ? new Date(item.createdAt).toISOString() : nowIso(),
        application_url: sanitizePublicUrl(item.applyUrl || item.hostedUrl || ""),
        raw_data: JSON.stringify({ direct_apply_url: item.applyUrl || item.hostedUrl, ats_provider: "lever" }),
      });
    }
  } else if (type === "smartrecruiters") {
    const res = await fetch(`https://api.smartrecruiters.com/v1/companies/${slug}/postings?limit=40`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (data.content || []).slice(0, 40)) {
      const loc = [item.location?.city, item.location?.country].filter(Boolean).join(", ");
      const isRemote = Boolean(item.location?.remote) || /remote/i.test(loc);
      const applyUrl = sanitizePublicUrl(`https://jobs.smartrecruiters.com/${source.board_token_or_slug}/${item.id}`);
      jobs.push({
        stable_id: `smartrecruiters:${source.board_token_or_slug}:${item.id}`,
        source_name: "SmartRecruiters",
        title: item.name || "Role",
        company: item.company?.name || source.name,
        description: `${item.name} at ${item.company?.name || source.name} (${loc || "Global"})`,
        employment_type: item.typeOfEmployment?.label || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: item.location?.country || "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.releasedDate || nowIso(),
        application_url: applyUrl,
        raw_data: JSON.stringify({ direct_apply_url: applyUrl, ats_provider: "smartrecruiters" }),
      });
    }
  } else if (type === "workable") {
    let res = await fetch(`https://apply.workable.com/api/v3/accounts/${slug}/jobs`, {
      method: "POST",
      signal: AbortSignal.timeout(7000),
      headers: { ...hdrs, "Content-Type": "application/json" },
      body: JSON.stringify({ query: "", location: [], department: [], worktype: [], remote: [] }),
    });
    let data = res.ok ? await res.json() : null;
    if (!data?.results?.length) {
      res = await fetch(`https://apply.workable.com/api/v1/widget/accounts/${slug}`, {
        signal: AbortSignal.timeout(7000),
        headers: hdrs,
      });
      if (res.ok) data = await res.json();
    }
    const list = data?.results || data?.jobs || [];
    for (const item of list.slice(0, 40)) {
      const shortcode = item.shortcode || item.id;
      const loc = item.location?.city || item.city || "";
      const isRemote = Boolean(item.remote || item.telecommuting) || /remote/i.test(loc);
      const applyUrl = sanitizePublicUrl(item.url || `https://apply.workable.com/${source.board_token_or_slug}/j/${shortcode}/`);
      jobs.push({
        stable_id: `workable:${source.board_token_or_slug}:${shortcode}`,
        source_name: "Workable",
        title: item.title || "Role",
        company: source.name,
        description: stripHtml(item.description || "").slice(0, 6000) || `${item.title} at ${source.name}`,
        employment_type: item.employment_type || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: item.location?.country || item.country || "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.published || item.created_at || nowIso(),
        application_url: applyUrl,
        raw_data: JSON.stringify({ direct_apply_url: applyUrl, ats_provider: "workable" }),
      });
    }
  } else if (type === "recruitee") {
    const res = await fetch(`https://${slug}.recruitee.com/api/offers/`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (data.offers || []).slice(0, 40)) {
      const loc = item.location || [item.city, item.country].filter(Boolean).join(", ");
      const isRemote = Boolean(item.remote) || /remote/i.test(loc);
      const applyUrl = sanitizePublicUrl(item.careers_apply_url || item.careers_url || "");
      jobs.push({
        stable_id: `recruitee:${source.board_token_or_slug}:${item.id}`,
        source_name: "Recruitee",
        title: item.title || "Role",
        company: item.company_name || source.name,
        description: stripHtml(item.description || "").slice(0, 6000) || `${item.title} at ${source.name}`,
        employment_type: item.employment_type_code || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: item.country_code || "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.published_at || nowIso(),
        application_url: applyUrl,
        raw_data: JSON.stringify({ direct_apply_url: applyUrl, ats_provider: "recruitee" }),
      });
    }
  } else if (type === "pinpoint") {
    const res = await fetch(`https://${slug}.pinpointhq.com/postings.json`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (data.data || []).slice(0, 40)) {
      const loc = item.location?.name || "";
      const isRemote = /remote/i.test(loc) || item.workplace_type === "remote";
      const applyUrl = sanitizePublicUrl(item.url || "");
      jobs.push({
        stable_id: `pinpoint:${source.board_token_or_slug}:${item.id}`,
        source_name: "Pinpoint",
        title: item.title || "Role",
        company: source.name,
        description: stripHtml(item.description || "").slice(0, 6000) || `${item.title} at ${source.name}`,
        employment_type: item.employment_type || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.updated_at || nowIso(),
        application_url: applyUrl,
        raw_data: JSON.stringify({ direct_apply_url: applyUrl, ats_provider: "pinpoint" }),
      });
    }
  } else if (type === "breezy") {
    const res = await fetch(`https://${slug}.breezy.hr/json`, {
      signal: AbortSignal.timeout(7000),
      headers: hdrs,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    for (const item of (Array.isArray(data) ? data : []).slice(0, 40)) {
      const loc = item.location?.name || item.location?.city || "";
      const isRemote = Boolean(item.location?.is_remote) || /remote/i.test(loc);
      const applyUrl = sanitizePublicUrl(item.url || "");
      jobs.push({
        stable_id: `breezy:${source.board_token_or_slug}:${item.id || item.friendly_id}`,
        source_name: "Breezy HR",
        title: item.name || item.title || "Role",
        company: item.company?.name || source.name,
        description: `${item.name || item.title} at ${source.name} (${loc || "Global"})`,
        employment_type: item.type?.name || "full-time",
        workplace_type: isRemote ? "remote" : "on-site",
        location: loc,
        country: "",
        is_remote: isRemote ? 1 : 0,
        publication_date: item.published_date || nowIso(),
        application_url: applyUrl,
        raw_data: JSON.stringify({ direct_apply_url: applyUrl, ats_provider: "breezy" }),
      });
    }
  }
  return jobs;
}

const PUBLIC_FEED_SPECS = [
  { id: "arbeitnow", label: "Arbeitnow", url: "https://www.arbeitnow.com/api/job-board-api" },
  { id: "himalayas", label: "Himalayas", url: "https://himalayas.app/jobs/api?limit=30" },
  { id: "jobicy", label: "Jobicy", url: "https://jobicy.com/api/jobs?count=30" },
  { id: "yubhub_engineering", label: "YubHub", url: "https://feeds.yubhub.co/facet/category/engineering.json" },
  { id: "yubhub_data_science", label: "YubHub", url: "https://feeds.yubhub.co/facet/category/data-science.json" },
  { id: "pickedjobs", label: "PickedJobs", url: "https://pickedjobs.com/feeds/jobs.json" },
  { id: "dev_remotely", label: "DevRemotely", url: "https://devremotely.com/feed/jobs.json" },
  { id: "jobs_every_hour", label: "JobsEveryHour", url: "https://jobseveryhour.com/api/v1/latest.json" },
  { id: "jobtech_se", label: "JobTech Sweden", url: "https://jobstream.api.jobtechdev.se/v2/stream" },
];

async function fetchFastPublicFeeds(selectedIds = null) {
  const jobs = [];
  const discoveredBoards = [];
  const seenBoards = new Set();
  const hdrs = { Accept: "application/json", "User-Agent": "AutoBot-Worker/2.0" };

  const specs = selectedIds?.length
    ? PUBLIC_FEED_SPECS.filter((s) => selectedIds.includes(s.id))
    : PUBLIC_FEED_SPECS.slice(0, 6);

  const registerBoard = (company, url) => {
    const det = detectBoardFromUrl(url);
    if (det && !seenBoards.has(`${det.provider}:${det.slug}`)) {
      seenBoards.add(`${det.provider}:${det.slug}`);
      discoveredBoards.push({ name: company || det.slug, source_type: det.provider, board_token_or_slug: det.slug, base_url: det.board_url });
    }
  };

  await Promise.allSettled(specs.map(async (spec) => {
    try {
      let fetchUrl = spec.url;
      if (spec.id === "jobtech_se") {
        const since = new Date(Date.now() - 45 * 60 * 1000).toISOString().slice(0, 19);
        fetchUrl = `${spec.url}?updated-after=${encodeURIComponent(since)}`;
      }
      const res = await fetch(fetchUrl, { signal: AbortSignal.timeout(7000), headers: hdrs });
      if (!res.ok) return;
      const data = await res.json();

      if (spec.id === "jobtech_se" && Array.isArray(data)) {
        for (const ad of data.slice(0, 30)) {
          if (!ad || ad.removed || !ad.headline) continue;
          const directUrl = sanitizePublicUrl(ad.application_details?.url || ad.webpage_url || "");
          const comp = ad.employer?.name || ad.employer?.workplace || "Swedish Employer";
          const loc = [ad.workplace_address?.city, ad.workplace_address?.country || "Sweden"].filter(Boolean).join(", ");
          registerBoard(comp, directUrl);
          jobs.push({
            stable_id: `jobtech_se:${ad.id}`,
            source_name: "JobTech Sweden",
            title: ad.headline,
            company: comp,
            description: stripHtml(ad.description?.text || "").slice(0, 5000),
            employment_type: "full-time",
            workplace_type: /remote|distans/i.test(loc) ? "remote" : "on-site",
            location: loc,
            country: "SE",
            is_remote: /remote|distans/i.test(loc) ? 1 : 0,
            publication_date: ad.publication_date || nowIso(),
            application_url: directUrl,
            raw_data: JSON.stringify({ direct_apply_url: directUrl, ats_provider: "jobtech_se" }),
          });
        }
        return;
      }

      if (spec.id.startsWith("yubhub")) {
        for (const item of (data.jobs || []).slice(0, 25)) {
          if (!item?.title) continue;
          const applyRaw = sanitizePublicUrl(item["x-apply-url"] || item.url || "");
          const comp = item.hiringOrganization?.name || "Employer";
          const addr = item.jobLocation?.address || {};
          const loc = [addr.addressLocality, addr.addressCountry].filter(Boolean).join(", ");
          const isRemote = /remote/i.test(String(item["x-work-arrangement"] || loc));
          registerBoard(comp, applyRaw);
          jobs.push({
            stable_id: `yubhub:${item.identifier?.value || (await sha256Hex(`${item.title}:${applyRaw}`)).slice(0, 12)}`,
            source_name: "YubHub",
            title: item.title,
            company: comp,
            description: stripHtml(item.description || "").slice(0, 5000),
            employment_type: "full-time",
            workplace_type: isRemote ? "remote" : "on-site",
            location: loc,
            country: addr.addressCountry || "",
            is_remote: isRemote ? 1 : 0,
            publication_date: item.datePosted || nowIso(),
            application_url: applyRaw,
            raw_data: JSON.stringify({ direct_apply_url: applyRaw, ats_provider: "yubhub" }),
          });
        }
        return;
      }

      const list = data.data || data.jobs || data.items || [];
      for (let i = 0; i < Math.min(list.length, 25); i++) {
        const item = list[i];
        const pj = item._pickedjobs || {};
        const title = String(pj.job_title || item.title || item.jobTitle || "").trim();
        if (!title) continue;
        const company = String(pj.company || item.company_name || item.companyName || item.company || "Employer").trim();
        const applyUrl = sanitizePublicUrl(item.applicationLink || item.apply_url || item.url || item.guid || "");
        const loc = String(pj.location || item.location || (Array.isArray(item.locationRestrictions) ? item.locationRestrictions.join(", ") : "") || item.jobGeo || "").trim();
        const isRemote = Boolean(item.remote) || /remote|anywhere/i.test(`${loc} ${pj.work_arrangement || ""}`);
        registerBoard(company, applyUrl);
        jobs.push({
          stable_id: `${spec.id}:${item.slug || item.id || i}`,
          source_name: spec.label,
          title,
          company,
          description: stripHtml(item.description || item.excerpt || item.jobDescription || item.content_text || "").slice(0, 5000),
          employment_type: Array.isArray(item.job_types) && item.job_types[0] ? item.job_types[0] : (item.employmentType || "full-time"),
          workplace_type: isRemote ? "remote" : "on-site",
          location: loc,
          country: "",
          is_remote: isRemote ? 1 : 0,
          publication_date: item.date_published || item.pubDate || (typeof item.created_at === "number" ? new Date(item.created_at * 1000).toISOString() : nowIso()),
          application_url: applyUrl,
          raw_data: JSON.stringify({ source_url: item.url || applyUrl, ats_provider: spec.id }),
        });
      }
    } catch {
      // ignore transient feed error
    }
  }));

  return { jobs, discoveredBoards };
}

async function upsertJobsInD1(env, sourceId, jobs) {
  const now = nowIso();
  const stmts = [];
  for (const j of jobs) {
    const fp = await sha256Hex(`${j.company}:${j.title}:${j.application_url}`);
    stmts.push(
      env.DB.prepare(
        `INSERT INTO jobs (
          stable_id, source_id, source_name, title, company, description,
          employment_type, workplace_type, location, country, is_remote,
          publication_date, application_url, raw_data, fingerprint, status,
          discovered_at, source_updated_at, last_verified_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)
        ON CONFLICT(stable_id) DO UPDATE SET
          title = excluded.title,
          description = excluded.description,
          location = excluded.location,
          application_url = excluded.application_url,
          last_verified_at = excluded.last_verified_at,
          source_updated_at = excluded.source_updated_at`
      ).bind(
        j.stable_id, sourceId, j.source_name, j.title, j.company, j.description,
        j.employment_type, j.workplace_type, j.location, j.country, j.is_remote,
        j.publication_date, j.application_url, j.raw_data, fp.slice(0, 16),
        now, now, now, now
      )
    );
  }
  if (stmts.length) {
    for (let i = 0; i < stmts.length; i += 40) {
      await env.DB.batch(stmts.slice(i, i + 40));
    }
  }
  return stmts.length;
}

async function runDiscoverySync(env, { maxBoards = 4, keywords = [], feeds = null } = {}) {
  const { results: sources } = await env.DB.prepare(
    "SELECT * FROM job_sources WHERE is_active = 1 AND status != 'paused' ORDER BY last_synced_at ASC, id ASC LIMIT ?"
  ).bind(Math.min(maxBoards, 5)).all();

  const discovered = [];
  const tasks = (sources || []).map(async (s) => {
    const now = nowIso();
    try {
      const items = await fetchBoardJobs(s);
      await upsertJobsInD1(env, s.id, items);
      await env.DB.prepare(
        "UPDATE job_sources SET last_synced_at = ?, last_success_at = ?, last_sync_complete = 1, last_retrieved_count = ?, failure_count = 0, last_error = '' WHERE id = ?"
      ).bind(now, now, items.length, s.id).run();
      discovered.push(...items);
    } catch (err) {
      await env.DB.prepare(
        "UPDATE job_sources SET last_synced_at = ?, last_failure_at = ?, failure_count = failure_count + 1, last_error = ? WHERE id = ?"
      ).bind(now, now, String(err.message || err).slice(0, 200), s.id).run();
    }
  });
  tasks.push((async () => {
    const { jobs: feedItems, discoveredBoards } = await fetchFastPublicFeeds(feeds);
    await upsertJobsInD1(env, null, feedItems);
    for (const b of discoveredBoards.slice(0, 15)) {
      await env.DB.prepare(
        "INSERT OR IGNORE INTO job_sources (name, source_type, board_token_or_slug, base_url, is_active, status, created_at) VALUES (?, ?, ?, ?, 1, 'active', ?)"
      ).bind(b.name, b.source_type, b.board_token_or_slug, b.base_url, nowIso()).run();
    }
    discovered.push(...feedItems);
  })());

  await Promise.allSettled(tasks);
  if (keywords && keywords.length) {
    const kws = keywords.map((k) => String(k).toLowerCase());
    const filtered = discovered.filter((j) =>
      kws.some((k) => j.title.toLowerCase().includes(k) || j.description.toLowerCase().includes(k))
    );
    if (filtered.length) return { discovered_count: discovered.length, matched_count: filtered.length, jobs: filtered };
  }
  return { discovered_count: discovered.length, matched_count: discovered.length, jobs: discovered };
}

async function handleApi(request, env, ctx, url) {
  const path = url.pathname;
  const method = request.method.toUpperCase();

  // Cross-origin guard on mutating/private API calls
  const origin = request.headers.get("Origin");
  if (origin && origin !== `${url.protocol}//${url.host}`) {
    return jsonResponse({ error: "Cross-origin request refused." }, 403);
  }
  if (url.searchParams.has("token")) {
    return jsonResponse({ error: "Use a session cookie or bearer header." }, 401);
  }

  // Public architecture endpoint
  if (path === "/api/v1/architecture" && method === "GET") {
    return jsonResponse({
      service: "AutoBot",
      runtime: "cloudflare-workers-d1",
      mode: "review_only",
      captcha_hold: "Manual verification required on challenged forms.",
      job_source_apis: {
        free_ats: { base_path: "/api/v1/free-ats", endpoints: ["GET /api/v1/free-ats/providers", "GET /api/v1/free-ats/jobs", "POST /api/v1/free-ats/sync"] },
      },
      platform_apis: {
        profile: "/api/v1/profile/*",
        matching: "/api/v1/matching/*",
        applications: "/api/v1/applications/*",
        notifications: "/api/v1/notifications/*",
        system: "/api/v1/system/*",
      },
    });
  }

  // If a Python execution backend (Render / OCI) is configured via AUTOBOT_BACKEND_URL,
  // forward /api/* calls securely with the service token and user session credentials.
  if (path.startsWith("/api/") && env.AUTOBOT_BACKEND_URL) {
    const backendBase = String(env.AUTOBOT_BACKEND_URL).replace(/\/+$/, "");
    if (!backendBase.startsWith("https://")) {
      return jsonResponse({ error: "AUTOBOT_BACKEND_URL must use HTTPS." }, 502);
    }
    const headers = new Headers();
    for (const h of ["content-type", "authorization", "cookie", "accept"]) {
      const val = request.headers.get(h);
      if (val) headers.set(h, val);
    }
    if (env.AUTOBOT_SERVICE_TOKEN) {
      headers.set("X-AutoBot-Service-Token", env.AUTOBOT_SERVICE_TOKEN);
    }
    const targetUrl = backendBase + path + url.search;
    try {
      const upstream = await fetch(targetUrl, {
        method,
        headers,
        body: method === "GET" || method === "HEAD" ? undefined : request.body,
      });
      const respHeaders = new Headers(upstream.headers);
      respHeaders.set("Cache-Control", "private, no-store");
      return new Response(upstream.body, {
        status: upstream.status,
        headers: respHeaders,
      });
    } catch {
      return jsonResponse(
        {
          error: "Execution backend unreachable.",
          execution_backend_connected: false,
          reviewed_apply: false,
          chromium_available: false,
        },
        502
      );
    }
  }

  // Direct no-login workspace mode only for standalone D1 demo (execution disabled)
  const now = nowIso();
  await env.DB.prepare(
    "INSERT OR IGNORE INTO users (id, email, password_hash, created_at, updated_at, is_active, is_admin) VALUES (1, 'owner@autobot.local', 'NO_AUTH', ?, ?, 1, 1)"
  ).bind(now, now).run();
  await ensureUserDefaults(env, 1, "owner@autobot.local");

  const session = { user_id: 1, email: "owner@autobot.local", is_admin: true };
  const uid = session.user_id;

  // /api/auth/me
  if ((path === "/api/auth/me" || path === "/api/v1/auth/me") && method === "GET") {
    const profileRow = await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first();
    return jsonResponse({
      authenticated: true,
      strict: false,
      user_id: uid,
      email: session.email,
      is_admin: session.is_admin,
      profile: formatProfile(profileRow),
    });
  }

  // System status & stats & browser health & events & config
  if ((path === "/api/status" || path === "/api/v1/system/status") && method === "GET") {
    const activeResume = await env.DB.prepare(
      "SELECT id, version_name FROM resume_versions WHERE user_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1"
    ).bind(uid).first();
    const statsRows = await env.DB.prepare(
      "SELECT status, COUNT(*) AS cnt FROM applications WHERE user_id = ? GROUP BY status"
    ).bind(uid).all();
    const stats = {};
    let total = 0;
    for (const r of statsRows.results || []) {
      stats[r.status] = Number(r.cnt);
      total += Number(r.cnt);
    }
    stats.total = total;
    return jsonResponse({
      status: "idle",
      current_node: "idle",
      resume_found: Boolean(activeResume),
      llm_provider: "cloudflare-edge",
      qdrant_collection: "d1-deterministic",
      stats,
      user_id: uid,
      browser_health: {
        active_engine: "review-only",
        experimental_enabled: false,
        fallback_active: false,
        fallback_status: "edge-mode",
        chromium_available: false,
        reviewed_apply: false,
        execution_backend_connected: false,
        automatic_engine_active: false,
        note: "Cloudflare Workers runtime without connected execution backend (configure AUTOBOT_BACKEND_URL).",
      },
    });
  }

  if ((path === "/api/v1/applications/mode" || path === "/api/applications/mode") && method === "GET") {
    return jsonResponse({
      application_mode: "manual",
      cap: 0,
      goal: 0,
      paused: 1,
      authorized_at: null,
      execution_backend_connected: false,
      reviewed_apply: false,
      automatic_engine_active: false,
    });
  }

  if ((path === "/api/stats" || path === "/api/v1/system/stats") && method === "GET") {
    const rows = await env.DB.prepare(
      "SELECT status, COUNT(*) AS cnt FROM applications WHERE user_id = ? GROUP BY status"
    ).bind(uid).all();
    const stats = {};
    let total = 0;
    for (const r of rows.results || []) {
      stats[r.status] = Number(r.cnt);
      total += Number(r.cnt);
    }
    stats.total = total;
    return jsonResponse(stats);
  }

  if ((path === "/api/browser/health" || path === "/api/v1/system/browser/health") && method === "GET") {
    return jsonResponse({
      active_engine: "review-only",
      experimental_enabled: false,
      fallback_active: false,
      fallback_status: "edge-mode",
      chromium_available: false,
      note: "Playwright Chromium runs on local desktop launcher; Cloudflare edge runs Review-Only discovery, matching & prep.",
    });
  }

  if ((path === "/api/browser/configure" || path === "/api/v1/system/browser/configure") && method === "POST") {
    return jsonResponse({ error: "Browser engine switching is only available on the local desktop worker." }, 400);
  }

  if (path === "/api/stop" && method === "POST") {
    return jsonResponse({ success: true, message: "No active background run on edge worker." });
  }

  if ((path === "/api/events" || path === "/api/v1/system/events") && method === "GET") {
    const stream = new ReadableStream({
      start(controller) {
        const enc = new TextEncoder();
        controller.enqueue(enc.encode(`event: status\ndata: ${JSON.stringify({ state: "idle", node: "idle", user_id: uid })}\n\n`));
        controller.enqueue(enc.encode(`event: log\ndata: ${JSON.stringify({ level: "info", message: "Connected to AutoBot Cloudflare Edge + D1." })}\n\n`));
        controller.close();
      },
    });
    return new Response(stream, {
      status: 200,
      headers: {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
      },
    });
  }

  if (path === "/api/config" || path === "/api/v1/system/config") {
    const prefRow = await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first();
    const prefs = formatPreferences(prefRow);
    if (method === "GET") {
      return jsonResponse({
        personal: true,
        screening_questions: COMMON_QUESTIONS,
        search: {
          keywords: prefs.target_roles,
          location: prefs.target_locations[0] || prefs.eligible_countries[0] || "Remote",
          job_type: prefs.employment_types,
        },
        apply: {
          min_match_score: prefs.min_fit_threshold / 100,
          answers: prefs.screening_answers || {},
        },
      });
    }
    if (method === "POST" || method === "PUT") {
      const body = await readJsonBody(request, {});
      const nextPrefs = { ...prefs };
      if (body.search?.keywords) nextPrefs.target_roles = body.search.keywords;
      if (body.search?.location) nextPrefs.target_locations = [body.search.location];
      if (body.apply?.min_match_score != null) {
        const s = Number(body.apply.min_match_score);
        nextPrefs.min_fit_threshold = s <= 1 ? s * 100 : s;
      }
      if (body.apply?.answers) nextPrefs.screening_answers = body.apply.answers;
      await env.DB.prepare(
        `UPDATE job_preferences SET target_roles = ?, target_locations = ?, min_fit_threshold = ?, screening_answers = ?, updated_at = ? WHERE user_id = ?`
      ).bind(
        JSON.stringify(nextPrefs.target_roles),
        JSON.stringify(nextPrefs.target_locations),
        nextPrefs.min_fit_threshold,
        JSON.stringify(nextPrefs.screening_answers),
        nowIso(),
        uid
      ).run();
      return jsonResponse({ success: true, message: "Preferences updated." });
    }
  }

  // Profile & resume upload
  if ((path === "/api/profile" || path === "/api/v1/profile") && method === "GET") {
    const profileRow = await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first();
    const resumeRow = await env.DB.prepare(
      "SELECT * FROM resume_versions WHERE user_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1"
    ).bind(uid).first();
    const parsed = parseJsonSafe(resumeRow?.parsed_data, {});
    const sections = parsed.sections || {};
    return jsonResponse({
      found: Boolean(resumeRow),
      filename: resumeRow?.version_name || "",
      path: resumeRow?.file_path || "",
      total_chunks: Object.values(sections).reduce((acc, arr) => acc + (Array.isArray(arr) ? arr.length : 0), 0),
      sections,
      candidate_profile: formatProfile(profileRow),
    });
  }

  if ((path === "/api/upload" || path === "/api/upload-resume" || path === "/api/v1/profile/resume") && method === "POST") {
    const ct = request.headers.get("Content-Type") || "";
    if (!ct.includes("multipart/form-data")) {
      return jsonResponse({ error: "Expected multipart/form-data with 'file'." }, 400);
    }
    const form = await request.formData();
    const file = form.get("file");
    if (!file || typeof file === "string") {
      return jsonResponse({ error: "No file field uploaded in form data" }, 400);
    }
    const filename = (file.name || "resume.txt").replace(/[^\w.\- ]+/g, "_");
    const ext = filename.split(".").pop().toLowerCase();
    if (!["pdf", "docx", "txt", "md"].includes(ext)) {
      return jsonResponse({ error: "Unsupported format. Upload PDF, DOCX, TXT, or MD." }, 400);
    }
    const buf = new Uint8Array(await file.arrayBuffer());
    if (buf.length === 0 || buf.length > 15 * 1024 * 1024) {
      return jsonResponse({ error: "Resume must be between 1 byte and 15 MB." }, 400);
    }
    let text = "";
    if (ext === "txt" || ext === "md") text = new TextDecoder().decode(buf);
    else if (ext === "docx") text = await extractDocxText(buf);
    else if (ext === "pdf") text = extractPdfText(buf);

    const parsed = parseResumeText(text, session.email);
    const fileHash = await sha256Hex(buf);
    const now = nowIso();
    await env.DB.prepare("UPDATE resume_versions SET is_active = 0 WHERE user_id = ?").bind(uid).run();
    await env.DB.prepare(
      `INSERT INTO resume_versions (user_id, version_name, file_path, file_hash, parsed_data, raw_text, is_active, created_at)
       VALUES (?, ?, ?, ?, ?, ?, 1, ?)`
    ).bind(uid, filename, `d1://resumes/${uid}/${fileHash.slice(0, 12)}/${filename}`, fileHash, JSON.stringify(parsed), text.slice(0, 30000), now).run();

    const existing = await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first();
    const mergedSkills = Array.from(new Set([...(parsed.technical_skills || []), ...parseJsonSafe(existing?.technical_skills, [])]));
    await env.DB.prepare(
      `UPDATE candidate_profiles
       SET full_name = COALESCE(NULLIF(?, ''), full_name),
           email = COALESCE(NULLIF(?, ''), email),
           phone = COALESCE(NULLIF(?, ''), phone),
           linkedin_url = COALESCE(NULLIF(?, ''), linkedin_url),
           github_url = COALESCE(NULLIF(?, ''), github_url),
           headline = COALESCE(NULLIF(?, ''), headline),
           summary = COALESCE(NULLIF(?, ''), summary),
           technical_skills = ?,
           primary_skills = ?,
           updated_at = ?
       WHERE user_id = ?`
    ).bind(
      parsed.full_name, parsed.email, parsed.phone, parsed.linkedin_url, parsed.github_url,
      parsed.headline, parsed.summary, JSON.stringify(mergedSkills), JSON.stringify(mergedSkills.slice(0, 12)),
      now, uid
    ).run();

    if (url.searchParams.get("discover") !== "0") {
      ctx.waitUntil(runDiscoverySync(env, { maxBoards: 4 }));
    }
    return jsonResponse({
      success: true,
      filename,
      size_bytes: buf.length,
      chunks_count: Math.max(1, Object.values(parsed.sections).flat().length),
      skills_detected: mergedSkills,
      message: "Resume parsed and saved to Cloudflare D1.",
    });
  }

  if (path === "/api/candidate/profile" || path === "/api/v1/profile/candidate") {
    if (method === "GET") {
      const row = await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first();
      return jsonResponse(formatProfile(row));
    }
    if (method === "PUT") {
      const body = await readJsonBody(request, {});
      const now = nowIso();
      await env.DB.prepare(
        `UPDATE candidate_profiles
         SET full_name = COALESCE(?, full_name),
             email = COALESCE(?, email),
             phone = COALESCE(?, phone),
             location = COALESCE(?, location),
             country = COALESCE(?, country),
             headline = COALESCE(?, headline),
             summary = COALESCE(?, summary),
             technical_skills = COALESCE(?, technical_skills),
             primary_skills = COALESCE(?, primary_skills),
             secondary_skills = COALESCE(?, secondary_skills),
             linkedin_url = COALESCE(?, linkedin_url),
             portfolio_url = COALESCE(?, portfolio_url),
             github_url = COALESCE(?, github_url),
             updated_at = ?
         WHERE user_id = ?`
      ).bind(
        body.full_name ?? null, body.email ?? null, body.phone ?? null, body.location ?? null,
        body.country ?? null, body.headline ?? null, body.summary ?? null,
        body.technical_skills ? JSON.stringify(body.technical_skills) : null,
        body.primary_skills ? JSON.stringify(body.primary_skills) : null,
        body.secondary_skills ? JSON.stringify(body.secondary_skills) : null,
        body.linkedin_url ?? null, body.portfolio_url ?? null, body.github_url ?? null,
        now, uid
      ).run();
      return jsonResponse({ success: true, message: "Candidate profile updated." });
    }
  }

  if (path === "/api/candidate/preferences" || path === "/api/v1/profile/preferences") {
    if (method === "GET") {
      const row = await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first();
      return jsonResponse(formatPreferences(row));
    }
    if (method === "PUT") {
      const body = await readJsonBody(request, {});
      const prev = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
      const merged = { ...prev, ...body };
      const threshold = Number(merged.min_fit_threshold ?? 60);
      if (Number.isNaN(threshold) || threshold < 0 || threshold > 100) {
        return jsonResponse({ error: "Fit must be between 0 and 100" }, 400);
      }
      await env.DB.prepare(
        `UPDATE job_preferences
         SET employment_types = ?, target_roles = ?, primary_skills = ?, secondary_skills = ?,
             experience_level = ?, work_arrangement = ?, target_locations = ?, eligible_countries = ?,
             min_salary = ?, min_fit_threshold = ?, screening_answers = ?, updated_at = ?
         WHERE user_id = ?`
      ).bind(
        JSON.stringify(merged.employment_types || ["full-time"]),
        JSON.stringify(merged.target_roles || ["Software Engineer"]),
        JSON.stringify(merged.primary_skills || []),
        JSON.stringify(merged.secondary_skills || []),
        merged.experience_level || "mid-senior",
        merged.work_arrangement || "remote",
        JSON.stringify(merged.target_locations || []),
        JSON.stringify(merged.eligible_countries || []),
        Number(merged.min_salary || 0),
        threshold,
        JSON.stringify(merged.screening_answers || {}),
        nowIso(),
        uid
      ).run();
      return jsonResponse({ success: true, message: "Job preferences saved." });
    }
  }

  if ((path === "/api/candidate/suggested-keywords" || path === "/api/v1/profile/suggested-keywords") && method === "GET") {
    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    const primarySkills = profile.primary_skills?.length ? profile.primary_skills : (profile.technical_skills || []);
    const targetRoles = prefs.target_roles?.length ? prefs.target_roles : ["Software Engineer"];
    const suggested = Array.from(new Set([...targetRoles, ...primarySkills.slice(0, 6)])).slice(0, 10);
    return jsonResponse({
      suggested_keywords: suggested,
      origin: primarySkills.length ? "resume_profile" : "preferences",
      primary_skills: primarySkills.slice(0, 12),
      target_roles: targetRoles,
      headline: profile.headline || "",
      full_name: profile.full_name || "",
    });
  }

  if ((path === "/api/candidate/resumes" || path === "/api/v1/profile/resumes") && method === "GET") {
    const { results } = await env.DB.prepare(
      "SELECT id, version_name, file_path, file_hash, is_active, created_at FROM resume_versions WHERE user_id = ? ORDER BY id DESC LIMIT 20"
    ).bind(uid).all();
    return jsonResponse({ versions: results || [] });
  }

  // Discovery sources, health, manifest, run, import, jobs
  if ((path === "/api/discovery/sources" || path === "/api/v1/free-ats/boards" || path === "/api/discovery/boards") && method === "GET") {
    const { results } = await env.DB.prepare(
      "SELECT id, name, source_type, source_type AS provider, board_token_or_slug, board_token_or_slug AS tenant_key, base_url AS board_url, is_active, status, last_synced_at, last_retrieved_count FROM job_sources ORDER BY id ASC LIMIT 200"
    ).all();
    return jsonResponse({ sources: results || [], boards: results || [] });
  }

  if ((path === "/api/discovery/sources" || path === "/api/v1/free-ats/boards") && method === "POST") {
    if (!session.is_admin) return jsonResponse({ error: "Administrator privileges required." }, 403);
    const body = await readJsonBody(request, {});
    const name = String(body.name || "").trim();
    const stype = String(body.source_type || "greenhouse").trim().toLowerCase();
    const slug = String(body.board_token_or_slug || "").trim().toLowerCase();
    const supported = ["greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee", "pinpoint", "breezy"];
    if (!name || !slug || !supported.includes(stype)) {
      return jsonResponse({ error: `Valid name, source_type (${supported.join("/")}), and slug are required.` }, 400);
    }
    await env.DB.prepare(
      "INSERT OR IGNORE INTO job_sources (name, source_type, board_token_or_slug, base_url, is_active, status, created_at) VALUES (?, ?, ?, ?, 1, 'active', ?)"
    ).bind(name, stype, slug, String(body.base_url || ""), nowIso()).run();
    return jsonResponse({ success: true });
  }

  if ((path === "/api/discovery/sources/health" || path === "/api/v1/free-ats/health") && method === "GET") {
    const { results } = await env.DB.prepare(
      `SELECT s.*, (SELECT COUNT(*) FROM jobs j WHERE j.source_id = s.id AND j.status = 'active') AS active_jobs_count
       FROM job_sources s ORDER BY s.id ASC LIMIT 100`
    ).all();
    return jsonResponse({ sources: results || [], total_boards: (results || []).length });
  }

  if ((path === "/api/discovery/manifest" || path === "/api/v1/free-ats/providers") && method === "GET") {
    const sources = [
      { source_id: "greenhouse", name: "Greenhouse Public Boards", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "lever", name: "Lever Public Postings", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "ashby", name: "Ashby Public Boards", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "smartrecruiters", name: "SmartRecruiters Public API", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "workable", name: "Workable Public Careers", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "recruitee", name: "Recruitee Public Offers", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "pinpoint", name: "Pinpoint Public Postings", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "breezy", name: "Breezy HR Public Feeds", category: "ats", license: "Public API", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "arbeitnow", name: "Arbeitnow Job Board API", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "himalayas", name: "Himalayas Remote Jobs API", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "jobicy", name: "Jobicy Remote Jobs API", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "yubhub_engineering", name: "YubHub Schema.org Feeds", category: "fast_feed", license: "CC-BY-4.0", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "pickedjobs", name: "PickedJobs JSON Feed", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "dev_remotely", name: "Dev Remotely JSON Feed", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "jobs_every_hour", label: "JobsEveryHour", name: "Jobs Every Hour JSON API", category: "fast_feed", license: "Public Feed", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
      { source_id: "jobtech_se", name: "Sweden JobTech JobStream v2", category: "government_open_data", license: "CC0", commercial_allowed: true, requires_credentials: false, paid: false, enabled: true, availability: "available" },
    ];
    return jsonResponse({ sources, providers: sources, budget: { monthly_cap_usd: 0 } });
  }

  if ((path === "/api/discovery/run" || path === "/api/v1/free-ats/sync" || path === "/api/discovery/fast-feeds/sync") && method === "POST") {
    const body = await readJsonBody(request, {});
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    const keywords = Array.isArray(body?.keywords) ? body.keywords : (prefs.target_roles || []);
    const feeds = Array.isArray(body?.feeds) ? body.feeds : null;
    const res = await runDiscoverySync(env, { maxBoards: Number(body?.max_boards || 4), keywords, feeds });
    return jsonResponse({ success: true, discovered_count: res.discovered_count, matched_count: res.matched_count, jobs: res.jobs.slice(0, 50) });
  }

  if (path === "/api/discovery/import" && method === "POST") {
    const body = await readJsonBody(request, {});
    const title = String(body?.title || "").trim();
    const company = String(body?.company || "").trim();
    const description = String(body?.description || "").trim();
    const appUrl = sanitizePublicUrl(body?.application_url || "");
    if (!title || !company || !description) {
      return jsonResponse({ error: "Title, company, and description are required." }, 400);
    }
    const now = nowIso();
    const stableId = `manual:${uid}:${(await sha256Hex(`${company}:${title}:${appUrl}:${now}`)).slice(0, 12)}`;
    const fp = (await sha256Hex(`${company}:${title}`)).slice(0, 16);
    const isRemote = /remote/i.test(body?.location || description) ? 1 : 0;
    await env.DB.prepare(
      `INSERT INTO jobs (stable_id, source_name, title, company, description, location, is_remote, workplace_type, salary_info, application_url, raw_data, fingerprint, status, owner_user_id, discovered_at, created_at)
       VALUES (?, 'Manual Import', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)`
    ).bind(
      stableId, title, company, description, String(body?.location || ""), isRemote,
      isRemote ? "remote" : "on-site", String(body?.salary_info || ""), appUrl,
      JSON.stringify({ direct_apply_url: appUrl }), fp, uid, now, now
    ).run();
    return jsonResponse({ success: true, job: { stable_id: stableId, title, company, application_url: appUrl }, message: "Job imported." });
  }

  if ((path === "/api/discovery/jobs" || path === "/api/discovery/canonical-jobs" || path === "/api/discovery/personalized" || path === "/api/v1/free-ats/jobs") && method === "GET") {
    const limit = Math.min(200, Math.max(1, Number(url.searchParams.get("limit") || 50)));
    const offset = Math.max(0, Number(url.searchParams.get("offset") || 0));
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    const source = (url.searchParams.get("source") || url.searchParams.get("provider") || "").trim().toLowerCase();

    let sql = "SELECT id, stable_id, source_name, title, company, description, employment_type, workplace_type, location, country, is_remote, salary_info, publication_date, application_url, created_at FROM jobs WHERE (owner_user_id IS NULL OR owner_user_id = ?) AND status = 'active'";
    const params = [uid];
    if (q) {
      sql += " AND (LOWER(title) LIKE ? OR LOWER(company) LIKE ? OR LOWER(description) LIKE ?)";
      params.push(`%${q}%`, `%${q}%`, `%${q}%`);
    }
    if (source) {
      sql += " AND LOWER(source_name) = ?";
      params.push(source);
    }
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?";
    params.push(limit, offset);

    const { results } = await env.DB.prepare(sql).bind(...params).all();
    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());

    const jobs = (results || []).map((r) => {
      const s = scoreJob(r, profile, prefs);
      return {
        ...r,
        provider: r.source_name,
        apply_url: r.application_url,
        job_url: r.application_url,
        fit_score: s.overall_score,
        match_score: s.match_score,
        eligibility_status: s.eligibility_status,
      };
    });
    return jsonResponse({ jobs, total: jobs.length, limit, offset, providers: ["Greenhouse", "Lever", "Ashby", "Arbeitnow"] });
  }

  if (path === "/api/discovery/scheduler/status" || path === "/api/v1/free-ats/scheduler") {
    return jsonResponse({ running: true, paused: false, mode: "on-demand-edge" });
  }
  if (path === "/api/discovery/scheduler/pause" || path === "/api/discovery/scheduler/resume") {
    return jsonResponse({ running: true, paused: path.endsWith("pause") });
  }

  // Apply Portals (Opportunities view)
  if ((path === "/api/apply-portals" || path === "/api/v1/applications/portals") && method === "GET") {
    const rawLimit = Number(url.searchParams.get("limit") || 50);
    const limit = rawLimit <= 0 ? 50 : Math.min(200, rawLimit);
    const offset = Math.max(0, Number(url.searchParams.get("offset") || 0));
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    const platformParam = (url.searchParams.get("platform") || "").trim();
    const categoryParam = (url.searchParams.get("category") || "").trim().toLowerCase();

    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    const cutoff = Number(prefs.min_fit_threshold ?? 60) / 100;
    const rawMin = url.searchParams.get("min_score");
    const minScore = rawMin === "all" ? 0 : rawMin != null && rawMin !== "" ? Number(rawMin) : cutoff;

    const { results: allJobs } = await env.DB.prepare(
      `SELECT j.*, a.status AS app_status, a.proof_screenshot
       FROM jobs j
       LEFT JOIN applications a ON a.job_id = j.stable_id AND a.user_id = ?
       WHERE (j.owner_user_id IS NULL OR j.owner_user_id = ?) AND j.status = 'active'
       ORDER BY j.id DESC LIMIT 400`
    ).bind(uid, uid).all();

    const platforms = {};
    const scored = [];
    for (const j of allJobs || []) {
      const s = scoreJob(j, profile, prefs);
      const plat = j.source_name || "Direct ATS";
      platforms[plat] = (platforms[plat] || 0) + 1;
      if (s.match_score < minScore) continue;
      if (platformParam && platformParam.toLowerCase() !== "all" && plat.toLowerCase() !== platformParam.toLowerCase()) continue;
      if (categoryParam === "linkedin" && !plat.toLowerCase().includes("linkedin")) continue;
      if (q && !`${j.title} ${j.company} ${j.location} ${j.description}`.toLowerCase().includes(q)) continue;
      const link = j.application_url || "";
      scored.push({
        id: j.stable_id,
        job_table_id: j.id,
        stable_id: j.stable_id,
        platform: plat,
        title: j.title,
        company: j.company,
        description: j.description,
        location: j.location,
        apply_url: link,
        public_form_url: link && !link.includes("linkedin.com") ? link : "",
        linkedin_url: link && link.includes("linkedin.com") ? link : "",
        form_status: link ? "FORM_VERIFIED" : "UNRESOLVED",
        match_score: s.match_score,
        eligibility: s.eligibility_status,
        status: j.app_status || undefined,
        can_queue: Boolean(link),
      });
    }
    scored.sort((a, b) => b.match_score - a.match_score);
    const page = scored.slice(offset, offset + limit);
    return jsonResponse({
      jobs: page,
      grand_total: scored.length,
      filtered_total: scored.length,
      platforms,
      linkedin_easy_count: 0,
      linkedin_external_count: 0,
      direct_ats_count: scored.length,
      has_more: offset + page.length < scored.length,
      limit,
      offset,
      configured_threshold: cutoff,
      reviewed_apply: false,
      batch_size: 25,
    });
  }

  // Delete portal jobs (only user-owned manual imports)
  if ((path === "/api/apply-portals/delete" || path === "/api/v1/applications/portals/delete") && (method === "POST" || method === "DELETE")) {
    const body = await readJsonBody(request, {});
    const ids = Array.isArray(body?.job_ids) ? body.job_ids : body?.job_id ? [body.job_id] : [];
    if (!ids.length) return jsonResponse({ error: "No job_ids provided." }, 400);
    let deleted = 0;
    for (const id of ids) {
      const r = await env.DB.prepare("DELETE FROM jobs WHERE stable_id = ? AND owner_user_id = ?").bind(String(id), uid).run();
      deleted += r.meta?.changes || 0;
    }
    return jsonResponse({ success: true, deleted_count: deleted });
  }

  // Matching evaluate & expand-keywords & benchmark
  if ((path === "/api/matching/evaluate" || path === "/api/v1/matching/evaluate") && method === "POST") {
    const body = await readJsonBody(request, {});
    const sid = body?.stable_id;
    const jid = body?.job_id;
    const job = sid
      ? await env.DB.prepare("SELECT * FROM jobs WHERE stable_id = ? AND (owner_user_id IS NULL OR owner_user_id = ?)").bind(sid, uid).first()
      : await env.DB.prepare("SELECT * FROM jobs WHERE id = ? AND (owner_user_id IS NULL OR owner_user_id = ?)").bind(jid, uid).first();
    if (!job) return jsonResponse({ error: "Job not found in database" }, 404);
    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    const evalRes = scoreJob(job, profile, prefs);
    const now = nowIso();
    await env.DB.prepare(
      `INSERT INTO match_evaluations (
        user_id, job_id, eligibility_status, overall_score, required_skills_score,
        responsibilities_score, target_role_score, experience_edu_score, preferred_skills_score,
        matched_requirements, missing_requirements, explanation, created_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
    ).bind(
      uid, job.id, evalRes.eligibility_status, evalRes.overall_score, evalRes.required_skills_score,
      evalRes.responsibilities_score, evalRes.target_role_score, evalRes.experience_edu_score,
      evalRes.preferred_skills_score, JSON.stringify(evalRes.matched_requirements),
      JSON.stringify(evalRes.missing_requirements), evalRes.explanation, now
    ).run();
    return jsonResponse({ ...evalRes, job_id: job.id, stable_id: job.stable_id, title: job.title, company: job.company });
  }

  if ((path === "/api/matching/expand-keywords" || path === "/api/v1/matching/expand-keywords") && method === "GET") {
    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    return jsonResponse({
      target_roles: prefs.target_roles || ["Software Engineer"],
      expanded_keywords: Array.from(new Set([...(prefs.target_roles || []), ...(profile.technical_skills || []).slice(0, 8)])),
      skills: profile.technical_skills || [],
    });
  }

  // Application prepare, approve, download
  if ((path === "/api/application/prepare" || path === "/api/v1/applications/prepare") && method === "POST") {
    const body = await readJsonBody(request, {});
    const stableId = body?.stable_id;
    const job = await env.DB.prepare(
      "SELECT * FROM jobs WHERE stable_id = ? AND (owner_user_id IS NULL OR owner_user_id = ?)"
    ).bind(stableId, uid).first();
    if (!job) return jsonResponse({ error: "Job not found" }, 404);

    const profile = formatProfile(await env.DB.prepare("SELECT * FROM candidate_profiles WHERE user_id = ?").bind(uid).first());
    const prefs = formatPreferences(await env.DB.prepare("SELECT * FROM job_preferences WHERE user_id = ?").bind(uid).first());
    const evalRes = scoreJob(job, profile, prefs);
    const { results: qaRules } = await env.DB.prepare(
      "SELECT question_pattern, user_answer FROM learned_qa_rules WHERE user_id = ? AND is_active = 1"
    ).bind(uid).all();

    const skills = (profile.technical_skills || []).slice(0, 6).join(", ") || "software engineering";
    const coverLetter =
      `Dear ${job.company} Hiring Team,\n\n` +
      `I am excited to apply for the ${job.title} position at ${job.company}. ` +
      `My background aligns closely with your requirements, particularly across ${skills}. ` +
      `${profile.summary ? profile.summary.slice(0, 280) + "\n\n" : ""}` +
      `I would welcome the opportunity to contribute to ${job.company}'s engineering goals.\n\n` +
      `Sincerely,\n${profile.full_name || session.email}`;

    const qDrafts = [
      ...COMMON_QUESTIONS.map((q) => ({
        question: q.label,
        draft_answer: prefs.screening_answers?.[q.id] || q.default,
      })),
      ...(qaRules || []).map((r) => ({ question: r.question_pattern, draft_answer: r.user_answer })),
    ];

    const now = nowIso();
    const ins = await env.DB.prepare(
      `INSERT INTO application_packs (
        user_id, job_id, tailored_resume_summary, cover_letter, question_drafts,
        job_match_explanation, user_approved, created_at, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)`
    ).bind(
      uid, job.id,
      profile.summary || `${profile.headline || "Engineer"} skilled in ${skills}`,
      coverLetter, JSON.stringify(qDrafts), evalRes.explanation, now, now
    ).run();
    const packId = ins.meta?.last_row_id;

    return jsonResponse({
      id: packId,
      pack_id: packId,
      job_id: job.id,
      stable_id: job.stable_id,
      tailored_resume_summary: profile.summary || `${profile.headline || "Engineer"} skilled in ${skills}`,
      cover_letter: coverLetter,
      question_drafts: qDrafts,
      job_match_explanation: evalRes.explanation,
      user_approved: false,
      created_at: now,
    });
  }

  if ((path === "/api/application/approve" || path === "/api/v1/applications/approve") && method === "POST") {
    const body = await readJsonBody(request, {});
    const packId = Number(body?.pack_id || 0);
    if (typeof body?.approved !== "boolean") return jsonResponse({ error: "Send an explicit approval or revocation." }, 400);
    const existing = await env.DB.prepare("SELECT user_id FROM application_packs WHERE id = ?").bind(packId).first();
    if (!existing) return jsonResponse({ error: "Pack not found" }, 404);
    if (existing.user_id !== uid) return jsonResponse({ error: "Forbidden" }, 403);

    await env.DB.prepare(
      "UPDATE application_packs SET user_approved = ?, cover_letter = COALESCE(?, cover_letter), updated_at = ? WHERE id = ? AND user_id = ?"
    ).bind(body.approved ? 1 : 0, typeof body.cover_letter === "string" ? body.cover_letter : null, nowIso(), packId, uid).run();
    return jsonResponse({ success: true, user_approved: body.approved });
  }

  const dlMatch = path.match(/^\/api(?:\/v1)?\/applications?\/download\/(\d+)$/);
  if (dlMatch && method === "GET") {
    const packId = Number(dlMatch[1]);
    const row = await env.DB.prepare(
      `SELECT p.*, j.title, j.company FROM application_packs p
       JOIN jobs j ON j.id = p.job_id WHERE p.id = ? AND p.user_id = ?`
    ).bind(packId, uid).first();
    if (!row) return jsonResponse({ error: "Application pack not found" }, 404);
    const drafts = parseJsonSafe(row.question_drafts, []);
    if (url.searchParams.get("format") === "json") {
      return jsonResponse({
        id: packId,
        role: row.title,
        company: row.company,
        created_at: row.created_at,
        tailored_resume_summary: row.tailored_resume_summary,
        cover_letter: row.cover_letter,
        question_drafts: drafts,
        job_match_explanation: row.job_match_explanation,
      });
    }
    const qText = drafts.map((q) => `Q: ${q.question}\nA: ${q.draft_answer}\n`).join("\n");
    const txt = `=== AUTOBOT APPLICATION PACK ===\nRole: ${row.title}\nCompany: ${row.company}\nDate: ${row.created_at}\n\n--- COVER LETTER ---\n${row.cover_letter}\n\n--- SCREENING ANSWERS ---\n${qText}\n--- MATCH EXPLANATION ---\n${row.job_match_explanation}\n`;
    return new Response(txt, {
      status: 200,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Disposition": `attachment; filename="autobot_${packId}.txt"`,
      },
    });
  }

  // Jobs tracker & status transitions
  if ((path === "/api/jobs" || path === "/api/v1/applications/jobs") && method === "GET") {
    const limit = Math.min(200, Math.max(1, Number(url.searchParams.get("limit") || 50)));
    const offset = Math.max(0, Number(url.searchParams.get("offset") || 0));
    const statusFilter = (url.searchParams.get("status") || "").trim().toLowerCase();
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    let sql = "SELECT * FROM applications WHERE user_id = ?";
    const params = [uid];
    if (statusFilter) {
      sql += " AND status = ?";
      params.push(statusFilter);
    }
    if (q) {
      sql += " AND (LOWER(job_title) LIKE ? OR LOWER(company) LIKE ?)";
      params.push(`%${q}%`, `%${q}%`);
    }
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?";
    params.push(limit, offset);
    const { results } = await env.DB.prepare(sql).bind(...params).all();
    const cnt = await env.DB.prepare("SELECT COUNT(*) AS total FROM applications WHERE user_id = ?").bind(uid).first();
    return jsonResponse({ total: Number(cnt?.total || 0), jobs: results || [] });
  }

  if ((path === "/api/tracker/events" || path === "/api/v1/applications/tracker") && method === "GET") {
    const { results } = await env.DB.prepare(
      `SELECT e.*, j.title, j.company, j.location, j.application_url, j.stable_id
       FROM application_events e JOIN jobs j ON j.id = e.job_id
       WHERE e.user_id = ? ORDER BY e.id DESC LIMIT 100`
    ).bind(uid).all();
    return jsonResponse({ events: results || [] });
  }

  if ((path === "/api/tracker/status" || path === "/api/v1/applications/tracker/status") && method === "POST") {
    const body = await readJsonBody(request, {});
    const jobKey = String(body?.job_id || body?.stable_id || "").trim();
    const newStatus = String(body?.status || "").trim().toLowerCase();
    const notes = String(body?.notes || "").trim();
    const allowed = new Set(["discovered", "evaluated", "prepared", "submitted", "interview", "offer", "rejected", "applied", "dry_run", "skipped", "failed"]);
    if (!jobKey || !allowed.has(newStatus)) return jsonResponse({ error: "Valid job_id and status are required." }, 400);

    const job = await env.DB.prepare(
      "SELECT * FROM jobs WHERE (stable_id = ? OR CAST(id AS TEXT) = ?) AND (owner_user_id IS NULL OR owner_user_id = ?) LIMIT 1"
    ).bind(jobKey, jobKey, uid).first();
    if (!job) return jsonResponse({ error: "Job record not found." }, 404);

    const now = nowIso();
    await env.DB.prepare(
      `INSERT INTO applications (job_id, job_title, company, location, apply_type, match_score, status, url, applied_at, notes, user_id)
       VALUES (?, ?, ?, ?, 'external', 0.8, ?, ?, ?, ?, ?)
       ON CONFLICT(user_id, job_id) DO UPDATE SET status = excluded.status, notes = excluded.notes, applied_at = excluded.applied_at`
    ).bind(job.stable_id, job.title, job.company, job.location || "", newStatus, job.application_url || "", now, notes, uid).run();
    await env.DB.prepare(
      "INSERT INTO application_events (user_id, job_id, event_type, status, user_confirmed, proof_notes, created_at) VALUES (?, ?, 'status_update', ?, 1, ?, ?)"
    ).bind(uid, job.id, newStatus, notes, now).run();
    return jsonResponse({ success: true, job_id: job.stable_id, status: newStatus });
  }

  // Open / resolve employer application form URL
  const jobActionMatch = path.match(/^\/api\/jobs\/([^/]+)\/(open-form|resolve-apply-url)$/);
  if (jobActionMatch) {
    const identifier = decodeURIComponent(jobActionMatch[1]);
    const action = jobActionMatch[2];
    const job = await env.DB.prepare(
      "SELECT * FROM jobs WHERE (stable_id = ? OR CAST(id AS TEXT) = ?) AND (owner_user_id IS NULL OR owner_user_id = ?) LIMIT 1"
    ).bind(identifier, identifier, uid).first();
    const safeUrl = sanitizePublicUrl(job?.application_url || "");
    if (action === "resolve-apply-url") {
      return jsonResponse({
        success: Boolean(safeUrl),
        resolved: Boolean(safeUrl),
        is_external: Boolean(safeUrl),
        apply_url: safeUrl || null,
        reason: safeUrl ? null : "No public employer application link was found.",
      }, job ? 200 : 404);
    }
    if (safeUrl) return Response.redirect(safeUrl, 302);
    return new Response("Application link unavailable.", { status: 404 });
  }

  // Learned Q&A rules
  if (path === "/api/learned-qa" || path === "/api/v1/applications/learned-qa") {
    if (method === "GET") {
      const { results: rules } = await env.DB.prepare(
        "SELECT * FROM learned_qa_rules WHERE user_id = ? AND is_active = 1 ORDER BY id DESC"
      ).bind(uid).all();
      const { results: pending } = await env.DB.prepare(
        "SELECT * FROM pending_form_questions WHERE user_id = ? AND status = 'pending' ORDER BY id DESC"
      ).bind(uid).all();
      return jsonResponse({ rules: rules || [], pending_questions: pending || [] });
    }
    if (method === "POST") {
      const body = await readJsonBody(request, {});
      const q = String(body?.question || body?.question_pattern || "").trim();
      const a = String(body?.answer || body?.user_answer || "").trim();
      if (!q || !a) return jsonResponse({ error: "Both 'question' and 'answer' are required." }, 400);
      const norm = q.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
      const now = nowIso();
      await env.DB.prepare(
        `INSERT INTO learned_qa_rules (user_id, question_pattern, normalized_question, field_type, user_answer, instruction_note, created_at, updated_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?)
         ON CONFLICT(user_id, normalized_question) DO UPDATE SET user_answer = excluded.user_answer, updated_at = excluded.updated_at`
      ).bind(uid, q, norm, String(body?.field_type || "text"), a, String(body?.instruction_note || ""), now, now).run();
      return jsonResponse({ success: true, rule: { question_pattern: q, user_answer: a } });
    }
  }

  const qaDelMatch = path.match(/^\/api(?:\/v1\/applications)?\/learned-qa\/(\d+)$/);
  if (qaDelMatch && method === "DELETE") {
    const r = await env.DB.prepare("DELETE FROM learned_qa_rules WHERE id = ? AND user_id = ?").bind(Number(qaDelMatch[1]), uid).run();
    if (!r.meta?.changes) return jsonResponse({ error: "Rule not found" }, 404);
    return jsonResponse({ success: true });
  }

  // Alerts
  if (path === "/api/discovery/alerts" || path === "/api/v1/notifications/alerts") {
    if (method === "GET") {
      const { results } = await env.DB.prepare("SELECT * FROM job_alerts WHERE user_id = ? ORDER BY created_at DESC").bind(uid).all();
      return jsonResponse({ alerts: results || [] });
    }
    if (method === "POST") {
      const body = await readJsonBody(request, {});
      const id = `alert_${randomToken(8)}`;
      const now = nowIso();
      await env.DB.prepare(
        `INSERT INTO job_alerts (id, user_id, name, keywords, country, ats_provider, workplace_type, active, created_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)`
      ).bind(
        id, uid, String(body?.name || "Job Alert"), String(body?.keywords || ""),
        String(body?.country || ""), String(body?.ats_provider || ""), String(body?.workplace_type || ""), now
      ).run();
      return jsonResponse({ success: true, alert: { id, name: body?.name || "Job Alert" } });
    }
  }

  if ((path === "/api/discovery/alerts/evaluate" || path === "/api/v1/notifications/alerts/evaluate") && method === "POST") {
    const { results: alerts } = await env.DB.prepare("SELECT * FROM job_alerts WHERE user_id = ? AND active = 1").bind(uid).all();
    const { results: jobs } = await env.DB.prepare("SELECT id, stable_id, title, company, location, source_name FROM jobs WHERE status = 'active' ORDER BY id DESC LIMIT 100").all();
    const matches = [];
    for (const a of alerts || []) {
      const kws = String(a.keywords || "").toLowerCase().split(",").map((k) => k.trim()).filter(Boolean);
      const hit = (jobs || []).filter((j) => !kws.length || kws.some((k) => j.title.toLowerCase().includes(k)));
      matches.push({ alert_id: a.id, name: a.name, matched_count: hit.length, sample: hit.slice(0, 5) });
    }
    return jsonResponse({ success: true, evaluations: matches });
  }

  // Reviewed queue
  if (path === "/api/applications/reviewed" || path === "/api/v1/applications/reviewed") {
    if (method === "GET") {
      const { results } = await env.DB.prepare(
        "SELECT id, job_key AS key, title, company, apply_url, platform, state, message, created_at, updated_at FROM application_queue WHERE user_id = ? ORDER BY id DESC LIMIT 100"
      ).bind(uid).all();
      return jsonResponse({
        enabled: true,
        mode: "review_only_edge",
        tasks: results || [],
        daily_count: (results || []).filter((t) => t.state === "submitted").length,
        daily_goal: 150,
        cursor: String((results || []).length),
      });
    }
    if (method === "POST") {
      const body = await readJsonBody(request, {});
      if (body?.action === "preview") {
        const ids = Array.isArray(body?.job_ids) ? body.job_ids : [];
        return jsonResponse({ previews: ids.map((id) => ({ key: id, ready: true, mode: "review_only_edge" })) });
      }
      if (body?.action === "queue" && Array.isArray(body?.items)) {
        const now = nowIso();
        for (const item of body.items.slice(0, 25)) {
          await env.DB.prepare(
            `INSERT INTO application_queue (user_id, job_key, title, company, apply_url, platform, state, message, created_at, updated_at)
             VALUES (?, ?, ?, ?, ?, ?, 'needs_manual', 'Queued on Cloudflare Edge: open employer form to complete submission.', ?, ?)
             ON CONFLICT(user_id, job_key) DO NOTHING`
          ).bind(uid, String(item.key || item.stable_id), String(item.title || "Role"), String(item.company || "Company"), String(item.apply_url || ""), String(item.platform || "ATS"), now, now).run();
        }
        return jsonResponse({ success: true });
      }
      return jsonResponse({ error: "Unsupported reviewed queue action." }, 400);
    }
  }

  // Mailbox & audit & delete account
  if (path.startsWith("/api/v1/mailbox")) {
    return jsonResponse({ connected: false, supported: false, reason: "Gmail OAuth arrival checks are configured for local desktop OAuth." });
  }
  if (path === "/api/privacy/audit-logs" && method === "GET") {
    const { results } = await env.DB.prepare("SELECT * FROM audit_logs WHERE user_id = ? ORDER BY id DESC LIMIT 100").bind(uid).all();
    return jsonResponse({ audit_logs: results || [] });
  }
  if (path === "/api/privacy/delete-account" && method === "POST") {
    await env.DB.prepare("DELETE FROM users WHERE id = ?").bind(uid).run();
    return jsonResponse({ success: true, message: "All personal data erased permanently." });
  }

  // Safe fallbacks for optional dashboard sub-widgets
  if (path.startsWith("/api/discovery/credentials") || path.startsWith("/api/v1/paid-apis")) {
    return jsonResponse({ providers: [], credentials: [] });
  }

  return jsonResponse({ error: `Not found: ${path}` }, 404);
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const pathname = url.pathname;

    try {
      if (pathname.startsWith("/api/")) {
        const res = await handleApi(request, env, ctx, url);
        return addSecurityHeaders(res, pathname);
      }

      if (pathname === "/") {
        const assetUrl = new URL("/static/index.html", url.origin);
        const res = await env.ASSETS.fetch(new Request(assetUrl.toString(), request));
        return addSecurityHeaders(res, pathname);
      }

      const assetRes = await env.ASSETS.fetch(request);
      return addSecurityHeaders(assetRes, pathname);
    } catch (err) {
      return addSecurityHeaders(
        jsonResponse({ error: "Internal server error", detail: String(err?.message || err) }, 500),
        pathname
      );
    }
  },
};
