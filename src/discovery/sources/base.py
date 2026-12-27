"""
Unified Discovery Connector contract for all datasets, external APIs,
open-source discovery engines, and hiring-signal sources.
Connectors NEVER write directly to canonical_jobs; they return DiscoveryCandidate
and BoardCandidate records routed through DiscoveryOrchestrator.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class BoardCandidate:
    company_name: str
    company_domain: str = ""
    board_url: str = ""
    api_url: str = ""
    provider: str = ""
    tenant_key: str = ""
    source_id: str = ""


@dataclass(frozen=True)
class DiscoveryCandidate:
    source_id: str
    source_record_id: str
    company_name: str
    title: str
    raw_url: str
    apply_url_hint: str = ""
    company_domain: str = ""
    ats_provider_hint: str = ""
    ats_tenant_hint: str = ""
    ats_job_id_hint: str = ""
    requisition_id_hint: str = ""
    location: str = ""
    country: str = ""
    workplace_type: str = "on-site"
    employment_type: str = "full-time"
    description: str = ""
    signal_kind: str = "job_posting"  # "job_posting" vs "hiring_announcement"
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ConnectorResult:
    source_id: str
    boards: List[BoardCandidate] = field(default_factory=list)
    jobs: List[DiscoveryCandidate] = field(default_factory=list)
    status: str = "ok"  # "ok", "skipped_budget", "skipped_credentials", "pending_verification", "error"
    message: str = ""
    records_consumed: int = 0
    estimated_cost_usd: float = 0.0


class BaseDiscoveryConnector(ABC):
    """Abstract connector implemented by every Phase 3, 4, and 6 discovery source."""

    source_id: str = ""

    def __init__(self, source_id: str = "", config: Optional[Dict[str, Any]] = None):
        if source_id:
            self.source_id = source_id
        self.config = config or {}

    @abstractmethod
    async def discover(self, **kwargs: Any) -> ConnectorResult:
        """Return candidate boards and/or job sightings without mutating canonical DB."""
        raise NotImplementedError
