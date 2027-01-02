"""Resend email delivery.

Replaces the SMTP/Mailpit path: rendered HTML + text are sent through Resend's API
instead of queued to an RQ worker over SMTP.

Every email has an HTML part and an optional plain-text part, so it reads well in
any client. Failures are logged, not raised: notification is best-effort.
"""
import logging
from typing import Optional

import resend

from .config import Settings

log = logging.getLogger(__name__)


def send(settings: Settings, to: str, subject: str, html: str, text: Optional[str] = None):
    """Send one email via Resend. Returns the Resend SendResponse (has .id)."""
    resend.api_key = settings.resend_api_key
    params = {
        "from": settings.resend_from_email,
        "to": [to],
        "subject": subject,
        "html": html,
    }
    if text:
        params["text"] = text
    try:
        return resend.Emails.send(params)
    except Exception:  # noqa: BLE001 - email is best-effort; never break the API
        log.exception("Resend could not send email to %s: %s", to, subject)
        raise
