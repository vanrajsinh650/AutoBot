"""Phase 3 Free Dataset & Open-Source Discovery Connectors."""

from src.discovery.sources.datasets.career_scout import CareerScoutConnector, JobScrapperConnector, detect_ats_links_in_html
from src.discovery.sources.datasets.catalog import (
    AtsScrapersConnector,
    CompanyDatasetConnector,
    FreeHireCompatConnector,
    GitHubDirectoryConnector,
    JobBoardsRepoConnector,
    LastRoundConnector,
    LatmayConnector,
    OpenApplyConnector,
    OpenAtsFeedConnector,
    OpenJobsDataConnector,
    PendingVerificationConnector,
    StoreSignalConnector,
)
from src.discovery.sources.datasets.web_index import CommonCrawlConnector, WebDataCommonsConnector

__all__ = [
    "AtsScrapersConnector",
    "CareerScoutConnector",
    "CommonCrawlConnector",
    "CompanyDatasetConnector",
    "FreeHireCompatConnector",
    "GitHubDirectoryConnector",
    "JobBoardsRepoConnector",
    "JobScrapperConnector",
    "LastRoundConnector",
    "LatmayConnector",
    "OpenApplyConnector",
    "OpenAtsFeedConnector",
    "OpenJobsDataConnector",
    "PendingVerificationConnector",
    "StoreSignalConnector",
    "WebDataCommonsConnector",
    "detect_ats_links_in_html",
]
