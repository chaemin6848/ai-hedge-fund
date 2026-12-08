"""Notifications — tell a human what a live fund just did.

Set AIHF_NOTIFY_WEBHOOK to a Slack or Discord incoming-webhook URL (or
anything that accepts a JSON POST) and every live tick, failure, halt and
liquidation is posted there. A notification never stops a trade: delivery
failures are returned, logged by the caller, and otherwise ignored.
"""

from __future__ import annotations

import os

import requests

WEBHOOK_ENV = "AIHF_NOTIFY_WEBHOOK"


def notify(text: str, *, url: str | None = None, timeout: float = 5.0) -> str | None:
    """Post *text*; returns None on success (or when no webhook is set),
    else what went wrong."""
    url = url or os.environ.get(WEBHOOK_ENV)
    if not url:
        return None
    try:
        # Slack reads "text", Discord reads "content"; each ignores the other.
        response = requests.post(url, json={"text": text, "content": text}, timeout=timeout)
        if response.status_code >= 400:
            return f"HTTP {response.status_code}"
    except requests.RequestException as exc:
        return f"{type(exc).__name__}: {exc}"
    return None
