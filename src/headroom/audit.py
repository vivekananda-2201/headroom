"""Immutable admin audit logging with strict secret redaction."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from aiohttp import web

from .platform_store import PlatformStore

_ACTOR_SAFE_RE = re.compile(r"[^a-zA-Z0-9._:@ \-]+")
_SECRET_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "key_hash",
    "authorization",
    "credential",
    "private_key",
)


def redact_secrets(value: Any) -> Any:
    """Recursively mask sensitive keys before persisting audit diffs or returning diagnostics."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            low = str(k).lower()
            if any(tok in low for tok in _SECRET_KEY_TOKENS):
                out[str(k)] = "[REDACTED]" if v not in (None, "", False) else v
            else:
                out[str(k)] = redact_secrets(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item) for item in value]
    return value


def actor_from_request(request: web.Request | None) -> str:
    """Extract optional in-memory X-Headroom-Actor header for audit attribution."""
    if request is None:
        return "system"
    raw = str(request.headers.get("X-Headroom-Actor") or "").strip()
    if not raw:
        return "local-admin"
    cleaned = _ACTOR_SAFE_RE.sub("", raw).strip()
    return (cleaned or "local-admin")[:64]


async def record_audit(
    pstore: PlatformStore,
    *,
    actor: str,
    action: str,
    target_type: str,
    target_id: str,
    before: Any = None,
    after: Any = None,
    note: str = "",
    status: str = "ok",
) -> None:
    """Write a redacted audit log row asynchronously without blocking the event loop."""
    await asyncio.to_thread(
        pstore.insert_audit_log,
        actor=actor[:64] or "local-admin",
        action=action[:80],
        target_type=target_type[:40],
        target_id=target_id[:160],
        before=redact_secrets(before) if before is not None else None,
        after=redact_secrets(after) if after is not None else None,
        note=str(note or "")[:300],
        status=status[:24] or "ok",
    )
