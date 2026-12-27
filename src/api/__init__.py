"""
AutoBot Modular API Package.

Separates job discovery & ingestion into three distinct API domains plus
core platform APIs:
  1. `src.api.linkedin`   — `/api/v1/linkedin/*`  (resume-driven LinkedIn scraping)
  2. `src.api.free_ats`   — `/api/v1/free-ats/*`  (unified 60+ free ATS boards & feeds)
  3. `src.api.paid_apis`  — `/api/v1/paid-apis/*` (key-gated / paid external APIs)
  4. `src.api.platform`   — `/api/v1/{auth,profile,matching,applications,notifications,system}/*`
"""

from aiohttp import web

from src.api import free_ats, linkedin, paid_apis, platform


def register_all_routes(app: web.Application) -> None:
    """Register all v1 separated APIs and backward-compatible legacy routes."""
    linkedin.register_routes(app)
    free_ats.register_routes(app)
    paid_apis.register_routes(app)
    platform.register_routes(app)


__all__ = ["free_ats", "linkedin", "paid_apis", "platform", "register_all_routes"]
