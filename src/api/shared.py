"""
Shared API utilities, auth context, SSE execution manager, and unified resume ingestion.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from src.storage.auth import validate_session
from src.storage.db import (
    get_db_connection,
    is_admin_user,
)
from src.utils.config import get_config
from src.utils.security import sanitize_for_logs

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SUPPORTED_RESUME_EXTENSIONS = (".pdf", ".docx", ".doc", ".txt")
MAX_RESUME_BYTES = 15 * 1024 * 1024


def resolve_path(path_input: str | Path) -> Path:
    p = Path(path_input)
    if not p.is_absolute() and not p.exists() and (PROJECT_ROOT / p).exists():
        return PROJECT_ROOT / p
    return p


def get_active_config():
    """Return AppConfig while respecting monkeypatches on `src.web.routes.get_config`."""
    routes_mod = sys.modules.get("src.web.routes")
    if routes_mod is not None:
        fn = getattr(routes_mod, "get_config", None)
        if fn is not None and fn is not get_config:
            return fn()
    return get_config()


class AgentExecutionManager:
    """Manages background agent execution tasks and broadcasts live telemetry via SSE."""

    def __init__(self):
        self.active_task: asyncio.Task | None = None
        self.is_running: bool = False
        self.current_node: str = "idle"
        self.user_id: int | None = None
        self.subscribers: dict[web.StreamResponse, int | None] = {}
        self.recent_logs: list[dict[str, Any]] = []

    def status_for(self, user_id: int) -> dict[str, str]:
        if self.is_running and self.user_id == user_id:
            return {"state": "running", "node": self.current_node}
        return {"state": "idle", "node": "idle"}

    def broadcast(self, event_type: str, data: dict[str, Any]) -> None:
        """Enqueue an event to all connected SSE clients with PII sanitization."""
        safe_data = sanitize_for_logs(data)
        payload = {
            "type": event_type,
            "data": safe_data,
            "timestamp": datetime.now().isoformat(),
        }
        self.recent_logs.append(payload)
        if len(self.recent_logs) > 200:
            self.recent_logs.pop(0)

        event_user = safe_data.get("user_id") if isinstance(safe_data, dict) else None
        for ws, sub_user in list(self.subscribers.items()):
            if event_user is not None and sub_user != event_user:
                continue
            try:
                msg = f"event: {event_type}\ndata: {json.dumps(safe_data)}\n\n".encode()

                async def _send(res=ws, m=msg):
                    try:
                        await res.write(m)
                    except (ConnectionError, RuntimeError):
                        self.subscribers.pop(res, None)

                asyncio.create_task(_send())
            except (ConnectionError, RuntimeError, TypeError, ValueError):
                self.subscribers.pop(ws, None)


execution_manager = AgentExecutionManager()


def get_current_user_id(request: web.Request, allow_fallback: bool = True) -> int | None:
    """Extract user_id from session token/cookie or request context."""
    routes_mod = sys.modules.get("src.web.routes")
    if routes_mod is not None:
        fn = getattr(routes_mod, "get_current_user_id", None)
        if fn is not None and fn is not get_current_user_id:
            return fn(request)

    # Middleware already validated the session, including local-mode restrictions.
    from src.web.server import USER_ID_KEY
    if request.get(USER_ID_KEY) is not None:
        return request[USER_ID_KEY]
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else request.cookies.get("auth_token")
    if token:
        session = validate_session(token)
        return session["user_id"] if session else None
    return None


SYSTEM_BROWSER_HEALTH: dict[str, Any] = {
    "active_engine": "chromium",
    "default_engine": "chromium",
    "process_status": "ready",
    "last_health_check": datetime.now().isoformat(),
    "fallback_active": False,
    "fallback_status": "standby",
    "experimental_enabled": False,
}


def get_current_browser_health(user_id: int | None = None) -> dict[str, Any]:
    """Calculate and return system browser telemetry."""
    obscura_bin = PROJECT_ROOT / "bin" / "obscura"
    binary_present = obscura_bin.exists()

    SYSTEM_BROWSER_HEALTH["last_health_check"] = datetime.now().isoformat()
    SYSTEM_BROWSER_HEALTH["process_status"] = "running" if execution_manager.is_running else "ready"
    is_admin = is_admin_user(user_id) if user_id else False

    return {
        "active_engine": SYSTEM_BROWSER_HEALTH["active_engine"],
        "default_engine": "chromium",
        "process_status": SYSTEM_BROWSER_HEALTH["process_status"],
        "last_health_check": SYSTEM_BROWSER_HEALTH["last_health_check"],
        "fallback_status": "fallback_active" if SYSTEM_BROWSER_HEALTH["fallback_active"] else "standby",
        "fallback_active": SYSTEM_BROWSER_HEALTH["fallback_active"],
        "experimental_backend": {
            "name": "obscura",
            "binary_present": binary_present,
            "version": "0.2.7",
            "enabled": SYSTEM_BROWSER_HEALTH["experimental_enabled"],
            "status": "ready" if (SYSTEM_BROWSER_HEALTH["experimental_enabled"] and binary_present) else "disabled",
        },
        "is_admin": is_admin,
        "active_application": execution_manager.is_running,
    }


def sanitize_redirect_url(url: str) -> str:
    """Return URL only if it is a safe http(s) redirect target; else empty string."""
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return ""
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/:@=+$,-._~")
    query = urllib.parse.quote(parts.query, safe="=&?+-_~%[]")
    fragment = urllib.parse.quote(parts.fragment, safe="")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, fragment))


def save_and_parse_resume_bytes(
    *,
    user_id: int,
    raw_filename: str,
    content_bytes: bytes,
    discover: bool = True,
) -> dict[str, Any]:
    """
    Validate, store (tenant-isolated 0600), parse (PDF/DOCX/DOC/TXT), and persist
    candidate profile + resume evidence chunks.
    """
    unquoted = urllib.parse.unquote(raw_filename or "resume.pdf").replace("\\", "/")
    sanitized_filename = os.path.basename(unquoted)
    if not sanitized_filename or sanitized_filename in (".", ".."):
        sanitized_filename = "resume.pdf"
    ext = Path(sanitized_filename).suffix.lower()
    if ext not in SUPPORTED_RESUME_EXTENSIONS:
        raise ValueError(f"Unsupported file format '{ext}'. Please upload a PDF, DOCX, DOC, or TXT file.")
    if len(content_bytes) > MAX_RESUME_BYTES:
        raise ValueError(f"Resume file exceeds maximum allowed size of {MAX_RESUME_BYTES // (1024 * 1024)}MB.")
    if ext == ".pdf" and not content_bytes.startswith(b"%PDF"):
        raise ValueError("Invalid PDF document: missing %PDF file header.")
    if ext == ".docx" and not content_bytes.startswith(b"PK\x03\x04"):
        raise ValueError("Invalid DOCX document: missing PK zip signature.")

    data_root = Path(os.environ.get("AUTOBOT_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
    user_storage = (data_root / "users" / str(user_id) / "resumes").resolve()
    user_storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(user_storage, 0o700)
    os.chmod(user_storage.parent, 0o700)

    from src.matching.pipeline import store_resume

    dest_path = user_storage / f"resume_{uuid.uuid4().hex}{ext}"
    with dest_path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content_bytes)
    try:
        try:
            result = store_resume(user_id, dest_path, sanitized_filename, discover=discover)
        except ValueError:
            if ext != ".pdf":
                raise
            # Keep unreadable PDFs inactive so an older valid version remains usable.
            with get_db_connection() as conn:
                version = conn.execute("""
                    INSERT INTO resume_versions(user_id,version_name,file_path,file_hash,
                        parsed_data,is_active,created_at) VALUES(?,?,?,?,?,0,?)
                """, (user_id,sanitized_filename,str(dest_path),hashlib.sha256(content_bytes).hexdigest(),
                      '{"status":"unreadable"}',datetime.now().isoformat())).lastrowid
            result = {"version":version,"pipeline":"blocked","chunks_count":0,"sections":[],
                      "structured_data":{},"warning":"No readable text. Upload a text-based resume to start matching."}
    except FileNotFoundError as exc:
        dest_path.unlink(missing_ok=True)
        raise ValueError("DOC reader unavailable. Export to DOCX or PDF.") from exc
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise
    return {
        "resume_version_id": result["version"],
        "filename": sanitized_filename,
        "path": str(dest_path),
        "size_bytes": len(content_bytes),
        "pipeline": "queued",
        **result,
    }
