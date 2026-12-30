"""Core Platform APIs (Auth, Profile, Matching, Applications, Notifications, System)."""

from aiohttp import web

from src.api.platform import (
    applications,
    auth,
    extension,
    mailbox,
    matching,
    notifications,
    profile,
    system,
)


def register_routes(app: web.Application) -> None:
    auth.register_routes(app)
    profile.register_routes(app)
    mailbox.register_routes(app)
    matching.register_routes(app)
    applications.register_routes(app)
    extension.register_routes(app)
    notifications.register_routes(app)
    system.register_routes(app)


__all__ = [
    "applications",
    "auth",
    "extension",
    "mailbox",
    "matching",
    "notifications",
    "profile",
    "register_routes",
    "system",
]
