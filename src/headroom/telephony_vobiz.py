"""Vobiz inbound/status XML helpers (numeric routing slot targeting, zero sipHeaders reliance)."""

from __future__ import annotations

import hmac
from xml.sax.saxutils import escape, quoteattr


def verify_vobiz_token(expected_token: str, provided_token: str | None) -> bool:
    """Verify Vobiz webhook shared token in constant time."""
    if not expected_token:
        return True
    if not provided_token:
        return False
    return hmac.compare_digest(expected_token.strip(), provided_token.strip())


def xml_dial_routing_slot(
    *,
    caller_id: str,
    routing_slot: str,
    sip_host: str,
    sip_port: int = 5060,
    timeout_seconds: int = 30,
) -> str:
    """Return Vobiz XML routing an inbound call deterministically to a numeric routing slot."""
    slot = str(routing_slot).strip().lstrip("+")
    if not slot.isdigit():
        raise ValueError(f"Routing slot must be numeric, got {routing_slot!r}")
    host_port = f"{sip_host.strip()}:{int(sip_port)}"
    sip_uri = f"sip:{slot}@{host_port}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f'<Dial callerId={quoteattr(caller_id)} timeout="{int(timeout_seconds)}">'
        f"<User>{escape(sip_uri)}</User>"
        "</Dial>"
        "</Response>"
    )


def xml_speak_and_hangup(message: str, *, language: str = "en-IN") -> str:
    """Return polite Vobiz Speak + Hangup XML for rejected, off-hours, or full-capacity calls."""
    safe = escape(message.strip() or "Thank you for calling. We are unavailable right now. Please try again shortly.")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f'<Speak language={quoteattr(language)}>{safe}</Speak>'
        "<Hangup/>"
        "</Response>"
    )
