"""
Generalized SSRF & Link Security validation for public career sites and ATS redirects.
Reuses AutoBot's RFC 6052 / RFC 8215 / RFC 1918 egress IP checks.
"""

import ipaddress
import socket
from urllib.parse import urlparse

from src.discovery.security import SSRFValidationError, is_ip_safe_for_egress

BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain", "metadata.google.internal", "169.254.169.254"}


def validate_public_http_url(url: str, *, allow_http: bool = False) -> str:
    """
    Validate any candidate career or application URL against SSRF rules.
    Enforces HTTPS by default (optional HTTP only when explicitly requested),
    blocks localhost/internal hostnames, and checks every DNS-resolved IP with is_ip_safe_for_egress.
    """
    clean = str(url or "").strip()
    if not clean:
        raise SSRFValidationError("URL cannot be empty.")

    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        raise SSRFValidationError(f"Prohibited URL scheme '{scheme}' in '{clean}'.")

    hostname = (parsed.hostname or "").lower().strip()
    if not hostname:
        raise SSRFValidationError(f"URL '{clean}' has no hostname.")
    if hostname in BLOCKED_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise SSRFValidationError(f"SSRF Blocked: Internal hostname '{hostname}'.")

    # Reject literal private/loopback IP hostnames immediately
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not is_ip_safe_for_egress(hostname):
            raise SSRFValidationError(f"SSRF Blocked: Prohibited IP literal '{hostname}'.")

    # DNS resolution egress check
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
        resolved = {item[4][0] for item in addr_info}
    except OSError:
        resolved = set()

    for ip_str in resolved:
        if not is_ip_safe_for_egress(ip_str):
            raise SSRFValidationError(f"SSRF Blocked: Hostname '{hostname}' resolved to unsafe IP '{ip_str}'.")

    return clean
