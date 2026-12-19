"""Strictly async HMAC-signed webhook delivery, inbound context fetch, and tool proxy."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
import uuid

import httpx

from .leases import utc_now
from .platform_store import PlatformStore
from .security import sign_webhook, validate_outbound_url

log = logging.getLogger(__name__)


class WebhookDispatcher:
    """Delivers HMAC-SHA256 signed events and proxies live tool/context HTTP requests."""

    def __init__(
        self,
        platform_store: PlatformStore,
        *,
        webhook_timeout_seconds: float = 8.0,
        inbound_context_timeout_seconds: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.pstore = platform_store
        self.webhook_timeout = webhook_timeout_seconds
        self.context_timeout = inbound_context_timeout_seconds
        self._injected_client = client
        self._client: httpx.AsyncClient | None = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.webhook_timeout, follow_redirects=False)
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._injected_client is None:
            await self._client.aclose()
            self._client = None

    def _signed_headers(
        self,
        *,
        secret: str,
        event_type: str,
        raw_body: bytes,
        delivery_id: str | None = None,
    ) -> dict[str, str]:
        ts = str(int(time.time()))
        did = delivery_id or f"dlv_{uuid.uuid4().hex[:14]}"
        sig = sign_webhook(secret, ts, raw_body)
        return {
            "Content-Type": "application/json",
            "X-Headroom-Event": event_type,
            "X-Headroom-Timestamp": ts,
            "X-Headroom-Delivery-Id": did,
            "X-Headroom-Signature": sig,
        }

    async def fetch_inbound_context(
        self,
        *,
        url: str,
        allowed_origins: list[str],
        webhook_secret: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        safe_url = validate_outbound_url(url, allowed_origins=allowed_origins)
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = self._signed_headers(secret=webhook_secret, event_type="call.context", raw_body=raw_body)
        resp = await self._get_client().post(
            safe_url,
            content=raw_body,
            headers=headers,
            timeout=self.context_timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("Inbound context webhook must return a JSON object")
        return data

    async def execute_tool_webhook(
        self,
        *,
        url: str,
        allowed_origins: list[str],
        webhook_secret: str,
        payload: dict[str, Any],
        timeout_ms: int = 4000,
    ) -> dict[str, Any]:
        safe_url = validate_outbound_url(url, allowed_origins=allowed_origins)
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = self._signed_headers(secret=webhook_secret, event_type="tool.execute", raw_body=raw_body)
        timeout_s = max(0.5, min(float(timeout_ms) / 1000.0, 12.0))
        resp = await self._get_client().post(
            safe_url,
            content=raw_body,
            headers=headers,
            timeout=timeout_s,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {"result": data}

    async def flush_outbox_once(self, *, batch_size: int = 20) -> int:
        due = await asyncio.to_thread(self.pstore.due_outbox_events, limit=batch_size, now=utc_now())
        if not due:
            return 0
        delivered = 0
        for row in due:
            delivery_id = str(row["id"])
            attempts = int(row.get("attempts") or 0)
            max_attempts = int(row.get("max_attempts") or 8)
            try:
                safe_url = validate_outbound_url(
                    str(row["target_url"]),
                    allowed_origins=list(row.get("allowed_webhook_hosts") or []),
                )
                raw_body = json.dumps(row["payload"], separators=(",", ":")).encode("utf-8")
                headers = self._signed_headers(
                    secret=str(row["webhook_secret"]),
                    event_type=str(row["event_type"]),
                    raw_body=raw_body,
                    delivery_id=delivery_id,
                )
                resp = await self._get_client().post(
                    safe_url,
                    content=raw_body,
                    headers=headers,
                    timeout=self.webhook_timeout,
                )
                if 200 <= resp.status_code < 300:
                    await asyncio.to_thread(self.pstore.mark_outbox_delivered, delivery_id, resp.status_code, utc_now())
                    delivered += 1
                else:
                    await asyncio.to_thread(
                        self.pstore.mark_outbox_failed,
                        delivery_id,
                        http_status=resp.status_code,
                        error=resp.text[:300],
                        attempts=attempts,
                        max_attempts=max_attempts,
                        now=utc_now(),
                    )
            except Exception as exc:
                log.warning("Outbox delivery %s failed: %s", delivery_id, exc)
                await asyncio.to_thread(
                    self.pstore.mark_outbox_failed,
                    delivery_id,
                    http_status=None,
                    error=str(exc),
                    attempts=attempts,
                    max_attempts=max_attempts,
                    now=utc_now(),
                )
        return delivered
