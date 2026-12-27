"""Unified Free ATS API module — consolidates 60+ free ATS adapters & keyless feeds into one API."""

from src.api.free_ats.routes import register_routes

__all__ = ["register_routes"]
