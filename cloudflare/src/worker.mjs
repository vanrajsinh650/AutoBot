/**
 * AutoBot Cloudflare Edge Gateway (Workers Static Assets + Fail-Closed Authenticated Proxy)
 *
 * Security invariants:
 * - No shared anonymous/administrator workspace ever runs inside Cloudflare Workers.
 * - All user data, authentication, queueing, and application execution live in the
 *   authenticated Python backend configured via AUTOBOT_BACKEND_URL (HTTPS only).
 * - If AUTOBOT_BACKEND_URL is unconfigured or unreachable, all protected API routes
 *   fail closed (503 / 502) and never serve phantom "active" status or shared data.
 */

const CSP =
  "default-src 'self'; " +
  "script-src 'self' 'sha256-UNxUoCAnvsGJxRESxRUD5GVJhMXl0f2q3EM/1+nJ9y4='; " +
  "style-src 'self' 'unsafe-inline'; " +
  "img-src 'self' data: blob:; " +
  "connect-src 'self' blob:; " +
  "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'";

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

function unavailablePayload(message, code = "BACKEND_UNAVAILABLE") {
  return {
    error: message,
    code,
    authenticated: false,
    strict: true,
    execution_backend_connected: false,
    reviewed_apply: false,
    chromium_available: false,
    automatic_engine_active: false,
  };
}

async function handleApi(request, env, url) {
  const path = url.pathname;
  const method = request.method.toUpperCase();

  // Cross-origin guard on all API calls
  const origin = request.headers.get("Origin");
  const extensionRequest = origin === env.AUTOBOT_EXTENSION_ORIGIN &&
    /^chrome-extension:\/\/[a-p]{32}$/.test(origin || "") &&
    (path.startsWith("/api/v1/extension/") || ["/api/v1/auth/login", "/api/v1/auth/me"].includes(path));
  if (origin && !extensionRequest && origin !== `${url.protocol}//${url.host}`) {
    return jsonResponse({ error: "Cross-origin request refused." }, 403);
  }
  if (url.searchParams.has("token")) {
    return jsonResponse({ error: "Use a session cookie or bearer header." }, 401);
  }

  const rawBackend = String(env.AUTOBOT_BACKEND_URL || "").trim().replace(/\/+$/, "");

  // When no execution backend is connected, fail closed across API routes.
  if (!rawBackend) {
    if (path === "/api/v1/architecture" && method === "GET") {
      return jsonResponse(
        {
          service: "AutoBot",
          runtime: "cloudflare-edge-gateway",
          mode: "offline",
          execution_backend_connected: false,
          reviewed_apply: false,
          chromium_available: false,
          automatic_engine_active: false,
          strict_auth: true,
        },
        503
      );
    }
    return jsonResponse(
      unavailablePayload(
        "Execution backend is not configured. Connect the authenticated Python backend (AUTOBOT_BACKEND_URL).",
        "BACKEND_UNCONFIGURED"
      ),
      503
    );
  }

  if (!rawBackend.startsWith("https://")) {
    return jsonResponse(
      unavailablePayload("AUTOBOT_BACKEND_URL must use HTTPS.", "INVALID_BACKEND_URL"),
      502
    );
  }

  // Forward exclusively caller session credentials + server-side proxy secret;
  // never synthesize or trust caller-supplied user-ID headers.
  const headers = new Headers();
  for (const h of ["content-type", "authorization", "cookie", "accept"]) {
    const val = request.headers.get(h);
    if (val) headers.set(h, val);
  }
  if (extensionRequest) {
    headers.set("Origin", origin);
  }
  if (env.AUTOBOT_SERVICE_TOKEN) {
    headers.set("X-AutoBot-Service-Token", String(env.AUTOBOT_SERVICE_TOKEN));
  }

  const targetUrl = rawBackend + path + url.search;
  try {
    const init = {
      method,
      headers,
      body: method === "GET" || method === "HEAD" ? undefined : request.body,
    };
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
      init.signal = AbortSignal.timeout(25000);
    }
    const upstream = await fetch(targetUrl, init);
    const respHeaders = new Headers(upstream.headers);
    respHeaders.set("Cache-Control", "private, no-store");
    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: respHeaders,
    });
  } catch {
    return jsonResponse(
      unavailablePayload("Execution backend unreachable.", "BACKEND_UNREACHABLE"),
      502
    );
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const pathname = url.pathname;

    try {
      if (pathname.startsWith("/api/") || pathname === "/healthz" || pathname === "/readyz") {
        const res = await handleApi(request, env, url);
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
        jsonResponse({ error: "Internal server error" }, 500),
        pathname
      );
    }
  },
};
