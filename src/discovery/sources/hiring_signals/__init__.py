"""Phase 6 Hiring Signals & Public Portal Discovery Connectors."""

from src.discovery.sources.hiring_signals.signals import (
    CompanyBlogConnector,
    GitHubHiringConnector,
    HackerNewsConnector,
    IndiaGovPortalConnector,
    PortalExternalLinksConnector,
    RedditHiringConnector,
    UniversityPortalConnector,
    USAJobsConnector,
    VenturePortfolioConnector,
    YCombinatorConnector,
)

__all__ = [
    "CompanyBlogConnector",
    "GitHubHiringConnector",
    "HackerNewsConnector",
    "IndiaGovPortalConnector",
    "PortalExternalLinksConnector",
    "RedditHiringConnector",
    "USAJobsConnector",
    "UniversityPortalConnector",
    "VenturePortfolioConnector",
    "YCombinatorConnector",
]
