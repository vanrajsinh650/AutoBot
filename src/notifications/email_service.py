"""
Transactional Email Notification Service for AutoBot.

Sends verified application confirmation receipts and manual-action alerts to the
candidate's email address when enabled via SMTP_* / EMAIL_* environment variables.
Never logs passwords or raw credentials.
"""

from __future__ import annotations

import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from src.utils.logger import logger


@dataclass(frozen=True)
class EmailConfig:
    enabled: bool
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    use_tls: bool
    from_address: str

    @classmethod
    def from_env(cls) -> EmailConfig:
        enabled = os.environ.get("EMAIL_ENABLED", "0").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        smtp_host = os.environ.get("SMTP_HOST", "").strip()
        try:
            smtp_port = int(os.environ.get("SMTP_PORT", "587") or 587)
        except ValueError:
            smtp_port = 0
        smtp_user = os.environ.get("SMTP_USER", "").strip()
        smtp_password = os.environ.get("SMTP_PASSWORD", "").strip()
        use_tls = os.environ.get("SMTP_USE_TLS", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        from_address = os.environ.get("EMAIL_FROM", "").strip() or smtp_user
        return cls(
            enabled=enabled,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_user=smtp_user,
            smtp_password=smtp_password,
            use_tls=use_tls,
            from_address=from_address,
        )

    @property
    def is_configured(self) -> bool:
        return bool(
            self.smtp_host
            and self.from_address
            and 0 < self.smtp_port <= 65535
            and bool(self.smtp_user) == bool(self.smtp_password)
            and (self.use_tls or self.smtp_host in {"localhost", "127.0.0.1", "::1"})
        )


class EmailNotificationService:
    """Delivers candidate confirmation emails via standard SMTP."""

    def __init__(self, config: EmailConfig | None = None):
        self.config = config or EmailConfig.from_env()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "configured": self.config.is_configured,
            "smtp_host": self.config.smtp_host or "",
            "smtp_port": self.config.smtp_port,
            "use_tls": self.config.use_tls,
            "from_address": self.config.from_address or "",
        }

    def send_application_confirmation(
        self,
        *,
        to_email: str,
        job_title: str,
        company: str,
        apply_url: str,
        submitted_at: str,
        submitted_fields: dict[str, Any] | None = None,
        proof_path: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Send an application submission receipt (or dry-run notice) to the candidate."""
        recipient = (to_email or "").strip()
        if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", recipient):
            return {"sent": False, "reason": "missing_recipient_email"}
        if not self.config.enabled:
            return {"sent": False, "reason": "email_notifications_disabled"}
        if not self.config.is_configured:
            return {"sent": False, "reason": "smtp_not_configured"}

        prefix = "[DRY RUN] " if dry_run else ""
        subject = f"{prefix}AutoBot Application Confirmation: {job_title} at {company}"
        lines: list[str] = [
            "Hello,",
            "",
            f"AutoBot recorded your {'simulated (dry-run)' if dry_run else 'submitted'} application:",
            f"  Role:       {job_title}",
            f"  Company:    {company}",
            f"  Portal URL: {apply_url}",
            f"  Timestamp:  {submitted_at}",
            "",
        ]
        if submitted_fields:
            lines.append("Submitted form values:")
            for k, v in submitted_fields.items():
                lines.append(f"  - {k}: {v}")
            lines.append("")
        if proof_path:
            lines.append(f"Proof screenshot attached/archived: {Path(proof_path).name}")

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.config.from_address
        msg["To"] = recipient
        msg.set_content("\n".join(lines))

        if proof_path:
            p = Path(proof_path)
            if p.is_file() and p.suffix.lower() == ".png":
                msg.add_attachment(
                    p.read_bytes(),
                    maintype="image",
                    subtype="png",
                    filename=p.name,
                )

        return self._deliver(msg, recipient)

    def send_test_email(self, *, to_email: str) -> dict[str, Any]:
        """Send a diagnostic test email to verify SMTP delivery."""
        recipient = (to_email or "").strip()
        if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+", recipient):
            return {"sent": False, "reason": "invalid_recipient_email"}
        if not self.config.is_configured:
            return {"sent": False, "reason": "smtp_not_configured"}

        msg = EmailMessage()
        msg["Subject"] = "AutoBot — Email Notification Check"
        msg["From"] = self.config.from_address
        msg["To"] = recipient
        msg.set_content(
            "Your AutoBot SMTP confirmation email configuration is working."
        )
        return self._deliver(msg, recipient)

    def _deliver(self, msg: EmailMessage, recipient: str) -> dict[str, Any]:
        try:
            with smtplib.SMTP(
                self.config.smtp_host, self.config.smtp_port, timeout=15
            ) as server:
                if self.config.use_tls:
                    server.starttls(context=ssl.create_default_context())
                if self.config.smtp_user and self.config.smtp_password:
                    server.login(self.config.smtp_user, self.config.smtp_password)
                server.send_message(msg, to_addrs=[recipient])
            logger.info("Application email accepted by SMTP.")
            return {"sent": True, "recipient": recipient}
        except (OSError, ValueError, smtplib.SMTPException) as exc:
            logger.warning("Email delivery failed (%s)", type(exc).__name__)
            return {"sent": False, "reason": "smtp_delivery_failed"}
