"""
API Quota & Zero-Spend Budget Guard backed by `source_usage` table.
Ensures paid connectors never initiate billable requests without explicit budget
and pauses automatically when monthly free credits or USD limits are reached.
"""

from datetime import datetime
import sqlite3
from typing import Any, Dict, Tuple

from src.discovery.sources.manifest import load_discovery_policy, load_source_manifest


class BudgetGuard:
    """Enforces monthly credit quotas and zero-spend defaults per source."""

    def __init__(self, policy: Dict[str, Any] | None = None, manifest: Dict[str, Dict[str, Any]] | None = None):
        self.policy = policy or load_discovery_policy()
        self.manifest = manifest or load_source_manifest()

    @staticmethod
    def current_period() -> str:
        return datetime.now().strftime("%Y-%m")

    def can_consume(
        self,
        conn: sqlite3.Connection,
        source_id: str,
        requested_records: int = 1,
    ) -> Tuple[bool, str]:
        """Check whether a request is allowed under free allowance and monthly budget."""
        spec = self.manifest.get(source_id, {})
        budget_cfg = self.policy.get("budget", {})
        allow_paid = bool(budget_cfg.get("allow_paid_requests", False))
        monthly_limit_usd = float(budget_cfg.get("monthly_paid_limit_usd", 0.0))

        free_quota = int(spec.get("free_monthly_records", 0))
        is_paid_source = bool(spec.get("paid", False))
        period = self.current_period()

        row = conn.execute(
            "SELECT records_retrieved, estimated_cost_usd FROM source_usage WHERE source_id = ? AND period_ym = ?",
            (source_id, period),
        ).fetchone()
        used_records = int(row[0]) if row else 0

        total_spent_row = conn.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0.0) FROM source_usage WHERE period_ym = ?",
            (period,),
        ).fetchone()
        total_spent_usd = float(total_spent_row[0]) if total_spent_row else 0.0

        # Within free monthly allowance?
        if free_quota > 0 and (used_records + requested_records) <= free_quota:
            return True, "within_free_allowance"

        if not is_paid_source:
            return True, "free_source"

        if not allow_paid or monthly_limit_usd <= 0.0:
            return False, f"budget_paused_zero_spend (used={used_records}, free_quota={free_quota})"

        cost_per_1k = float(spec.get("cost_per_1k_overage_usd", 0.0))
        billable = max(0, (used_records + requested_records) - max(used_records, free_quota))
        est_cost = (billable / 1000.0) * cost_per_1k
        if (total_spent_usd + est_cost) > monthly_limit_usd:
            return False, f"monthly_paid_limit_reached (${total_spent_usd:.2f} / ${monthly_limit_usd:.2f})"

        return True, "within_paid_budget"

    def record_usage(
        self,
        conn: sqlite3.Connection,
        source_id: str,
        records_retrieved: int,
        requests_made: int = 1,
        estimated_cost_usd: float = 0.0,
    ) -> None:
        """Persist usage increment for the current calendar month."""
        period = self.current_period()
        now = datetime.now().isoformat()
        spec = self.manifest.get(source_id, {})
        quota_limit = int(spec.get("free_monthly_records", 0))
        conn.execute(
            """
            INSERT INTO source_usage (
                source_id, period_ym, records_retrieved, requests_made,
                estimated_cost_usd, quota_limit, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, period_ym) DO UPDATE SET
                records_retrieved = source_usage.records_retrieved + excluded.records_retrieved,
                requests_made = source_usage.requests_made + excluded.requests_made,
                estimated_cost_usd = source_usage.estimated_cost_usd + excluded.estimated_cost_usd,
                quota_limit = excluded.quota_limit,
                updated_at = excluded.updated_at
            """,
            (source_id, period, records_retrieved, requests_made, estimated_cost_usd, quota_limit, now),
        )
