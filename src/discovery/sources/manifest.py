"""
Source Manifest Loader & Syncer (`config/sources.yaml` + `config/discovery_policy.yaml`).
Maintains the complete manifest in SQLite `source_registry` with licensing,
credentials, budget limits, and availability status.
"""

from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Dict

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SOURCES_MANIFEST_PATH = PROJECT_ROOT / "config" / "sources.yaml"
POLICY_PATH = PROJECT_ROOT / "config" / "discovery_policy.yaml"
PROVIDERS_PATH = PROJECT_ROOT / "config" / "ats_providers.yaml"


def load_discovery_policy(path: Path = POLICY_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"budget": {"monthly_paid_limit_usd": 0.0, "allow_paid_requests": False}}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_ats_providers(path: Path = PROVIDERS_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("providers", {})


def load_source_manifest(path: Path = SOURCES_MANIFEST_PATH) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("sources", {})


def sync_manifest_to_db(conn: sqlite3.Connection, path: Path = SOURCES_MANIFEST_PATH) -> int:
    """Persist all manifest entries into `source_registry` with live credential checks."""
    sources = load_source_manifest(path)
    now = datetime.now().isoformat()
    count = 0
    for sid, spec in sources.items():
        cred_env = spec.get("credential_env", "")
        has_creds = bool(os.environ.get(cred_env)) if cred_env else True
        avail = spec.get("availability") or (
            "missing_credentials" if spec.get("requires_credentials") and not has_creds else "available"
        )
        enabled = 1 if spec.get("enabled_by_default", False) and avail == "available" else 0
        conn.execute(
            """
            INSERT INTO source_registry (
                source_id, name, category, license, commercial_allowed, requires_credentials,
                paid, enabled, frequency, availability, config_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                name = excluded.name,
                category = excluded.category,
                license = excluded.license,
                commercial_allowed = excluded.commercial_allowed,
                requires_credentials = excluded.requires_credentials,
                paid = excluded.paid,
                frequency = excluded.frequency,
                availability = excluded.availability,
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            (
                sid,
                spec.get("name", sid),
                spec.get("category", "dataset"),
                spec.get("license", "Unknown"),
                int(bool(spec.get("commercial_allowed", True))),
                int(bool(spec.get("requires_credentials", False))),
                int(bool(spec.get("paid", False))),
                enabled,
                spec.get("frequency", "daily"),
                avail,
                json.dumps(spec),
                now,
            ),
        )
        count += 1
    return count
