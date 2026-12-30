"""
User Authentication, Password Hashing, and Secure Session Management.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from src.storage.db import get_db_connection, get_db_path, init_db, log_audit
from src.storage.pg_compat import is_integrity_error
from src.utils.logger import logger

PBKDF2_ITERATIONS = 600_000


def hash_password(password: str) -> str:
    """Hash password using PBKDF2-HMAC-SHA256 with a unique cryptographic salt."""
    salt = os.urandom(16)
    pw_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return f"{PBKDF2_ITERATIONS}${salt.hex()}${pw_hash.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    """Verify password against stored salt$hash using constant-time comparison."""
    try:
        parts = hashed.split("$")
        if len(parts) == 3 and parts[0] == str(PBKDF2_ITERATIONS):
            iterations = PBKDF2_ITERATIONS
            parts = parts[1:]
        elif len(parts) == 2:
            iterations = 100_000  # Legacy credentials are upgraded on login.
        else:
            return False
        salt = bytes.fromhex(parts[0])
        expected_hash = bytes.fromhex(parts[1])
        candidate_hash = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, iterations
        )
        return hmac.compare_digest(candidate_hash, expected_hash)
    except (TypeError, ValueError, AttributeError):
        logger.warning("Invalid password record")
        return False


def create_user(
    email: str,
    password: str,
    db_path: str | None = None,
) -> tuple[bool, int | None, str]:
    """
    Register a new user account.
    Returns (success, user_id, message).
    """
    clean_email = email.strip().lower()
    if not clean_email or "@" not in clean_email or len(clean_email) < 5:
        return False, None, "Invalid email address format."
    if len(password) < 6:
        return False, None, "Password must be at least 6 characters."

    init_db(db_path)
    now = datetime.now().isoformat()
    hashed = hash_password(password)

    try:
        with get_db_connection(db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO users (email, password_hash, created_at, updated_at, is_active)
                VALUES (?, ?, ?, ?, 1)
                """,
                (clean_email, hashed, now, now),
            )
            user_id = cur.lastrowid

            # Create empty candidate_profile and job_preferences for the new user
            conn.execute(
                """
                INSERT OR IGNORE INTO candidate_profiles (
                    user_id, full_name, email, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, clean_email.split("@")[0].title(), clean_email, now, now),
            )

            conn.execute(
                """
                INSERT OR IGNORE INTO job_preferences (
                    user_id, created_at, updated_at
                ) VALUES (?, ?, ?)
                """,
                (user_id, now, now),
            )

            conn.commit()

        # Audit log with cryptographic hash chain
        log_audit(
            user_id=user_id,
            action="USER_REGISTER",
            resource_type="users",
            resource_id=str(user_id),
            details="User registered successfully",
            db_path=db_path,
        )
        return True, user_id, "User registered successfully."
    except Exception as exc:
        if is_integrity_error(exc):
            return False, None, "A user with this email already exists."
        logger.error("Database error registering user (%s)", type(exc).__name__)
        return False, None, "Registration could not be completed."


# Brute-force protection tracking
_FAILED_LOGIN_ATTEMPTS: dict[str, list[datetime]] = {}
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_SECONDS = 900  # 15 minutes


def is_rate_limited(key: str) -> tuple[bool, int]:
    """Check if key (e.g. email) has exceeded max failed attempts within lockout window."""
    now = datetime.now()
    attempts = _FAILED_LOGIN_ATTEMPTS.get(key, [])
    recent_attempts = [
        t for t in attempts if (now - t).total_seconds() < LOCKOUT_SECONDS
    ]
    if recent_attempts:
        _FAILED_LOGIN_ATTEMPTS[key] = recent_attempts
    else:
        _FAILED_LOGIN_ATTEMPTS.pop(key, None)

    if len(recent_attempts) >= MAX_FAILED_ATTEMPTS:
        oldest = recent_attempts[0]
        remaining = int(LOCKOUT_SECONDS - (now - oldest).total_seconds())
        return True, max(1, remaining)
    return False, 0


def record_failed_attempt(key: str) -> None:
    """Record a failed login attempt timestamp."""
    now = datetime.now()
    if key not in _FAILED_LOGIN_ATTEMPTS:
        if len(_FAILED_LOGIN_ATTEMPTS) >= 8192:
            _FAILED_LOGIN_ATTEMPTS.pop(next(iter(_FAILED_LOGIN_ATTEMPTS)))
        _FAILED_LOGIN_ATTEMPTS[key] = []
    _FAILED_LOGIN_ATTEMPTS[key].append(now)


def clear_failed_attempts(key: str) -> None:
    """Clear failed login attempts after successful authentication."""
    _FAILED_LOGIN_ATTEMPTS.pop(key, None)


def reset_all_login_attempts() -> None:
    """Reset attempt trackers across all keys (for tests)."""
    _FAILED_LOGIN_ATTEMPTS.clear()


def authenticate_user(
    email: str,
    password: str,
    client_ip: str = "",
    db_path: str | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """
    Authenticate a user by email and password with brute-force rate-limiting.
    Returns (success, user_dict, message).
    """
    clean_email = email.strip().lower()
    if not clean_email:
        return False, None, "Email address is required."

    # Check brute-force lockout
    locked, remaining_sec = is_rate_limited(clean_email)
    if locked:
        logger.warning(f"Login temporarily limited for {remaining_sec}s remaining.")
        return (
            False,
            None,
            f"Too many failed login attempts. Account temporarily locked for {remaining_sec} seconds.",
        )

    init_db(db_path)

    with get_db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id, email, password_hash, is_active FROM users WHERE LOWER(email) = ?",
            (clean_email,),
        ).fetchone()

        if not row:
            record_failed_attempt(clean_email)
            return False, None, "Invalid email or password."

        if not row["is_active"]:
            return False, None, "User account is inactive."

        if not verify_password(password, row["password_hash"]):
            record_failed_attempt(clean_email)
            return False, None, "Invalid email or password."

        if row["password_hash"].count("$") == 1:
            conn.execute(
                "UPDATE users SET password_hash=? WHERE id=? AND password_hash=?",
                (hash_password(password), row["id"], row["password_hash"]),
            )
        # Successful authentication: clear lockout history
        clear_failed_attempts(clean_email)

        user_data = {
            "id": row["id"],
            "email": row["email"],
            "is_active": bool(row["is_active"]),
        }
        return True, user_data, "Authentication successful."


def _session_key(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def create_session(
    user_id: int, email: str, ttl_hours: int = 48, db_path: str | None = None
) -> str:
    """Return a bearer token only after its digest has been committed."""
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    expires_at = now + timedelta(hours=ttl_hours)
    init_db(db_path)
    with get_db_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM user_sessions WHERE expires_at <= ?", (now.isoformat(),)
        )
        conn.execute(
            "INSERT INTO user_sessions (token, user_id, email, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                _session_key(token),
                user_id,
                email,
                expires_at.isoformat(),
                now.isoformat(),
            ),
        )
    return token


def validate_session(
    token: str | None, db_path: str | None = None
) -> dict[str, Any] | None:
    """Check revocation and account state on every request, including across processes."""
    if not token or len(token) != 43:
        return None
    try:
        with get_db_connection(db_path) as conn:
            row = conn.execute(
                """SELECT s.user_id, s.email, s.expires_at FROM user_sessions s
                   JOIN users u ON u.id=s.user_id WHERE s.token=? AND u.is_active=1""",
                (_session_key(token),),
            ).fetchone()
            if (
                row
                and (expiry := datetime.fromisoformat(row["expires_at"]))
                > datetime.now()
            ):
                return {
                    "user_id": row["user_id"],
                    "email": row["email"],
                    "expires_at": expiry,
                }
    except Exception as exc:
        logger.warning("Session validation failed (%s)", type(exc).__name__)
    return None


def revoke_session(token: str | None, db_path: str | None = None) -> bool:
    if not token:
        return False
    with get_db_connection(db_path) as conn:
        return bool(
            conn.execute(
                "DELETE FROM user_sessions WHERE token = ?", (_session_key(token),)
            ).rowcount
        )


def revoke_all_user_sessions(user_id: int, db_path: str | None = None) -> bool:
    with get_db_connection(db_path) as conn:
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
    return True
