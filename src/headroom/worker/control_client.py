"""Async VPC TLS client from headroom-voice worker -> Primary /internal/v1/worker/*."""

from __future__ import annotations

import os
from typing import Any

import httpx


class WorkerControlClient:
    """Talks strictly to Headroom Primary internal worker endpoints (zero product URLs/secrets)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_file: str | None = None,
        timeout_seconds: float = 12.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self._injected = client is not None
        self._client = client or httpx.AsyncClient(
            timeout=timeout_seconds,
            verify=(ca_file or True),
            headers={"Authorization": f"Bearer {self.token}"},
        )

    @classmethod
    def from_env(cls) -> "WorkerControlClient":
        base_url = os.environ["HEADROOM_PRIMARY_INTERNAL_URL"].strip()
        token = os.environ["HEADROOM_WORKER_TOKEN"].strip()
        ca_file = os.getenv("HEADROOM_PRIMARY_CA_FILE", "").strip() or None
        return cls(base_url, token, ca_file=ca_file)

    async def close(self) -> None:
        if not self._injected:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def claim_call(
        self,
        *,
        call_id: str | None = None,
        routing_slot: str | None = None,
        room_name: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"room_name": room_name}
        if call_id:
            payload["call_id"] = call_id
        if routing_slot:
            payload["routing_slot"] = str(routing_slot).strip().lstrip("+")
        resp = await self._client.post(f"{self.base_url}/internal/v1/worker/calls/claim", json=payload, headers=self._headers())
        resp.raise_for_status()
        return dict(resp.json())

    async def mark_answered(self, call_id: str, *, room_name: str = "") -> None:
        resp = await self._client.post(
            f"{self.base_url}/internal/v1/worker/calls/{call_id}/answered",
            json={"room_name": room_name},
            headers=self._headers(),
        )
        resp.raise_for_status()

    async def tool_proxy(
        self,
        call_id: str,
        *,
        tool_name: str,
        args: dict[str, Any],
        state: dict[str, Any],
    ) -> dict[str, Any]:
        resp = await self._client.post(
            f"{self.base_url}/internal/v1/worker/calls/{call_id}/tool-proxy",
            json={"tool_name": tool_name, "args": args, "state": state},
            headers=self._headers(),
            timeout=15.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def request_transfer(self, call_id: str, *, destination: str = "") -> dict[str, Any]:
        resp = await self._client.post(
            f"{self.base_url}/internal/v1/worker/calls/{call_id}/transfer",
            json={"destination": destination},
            headers=self._headers(),
            timeout=12.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def upload_recording(self, call_id: str, ogg_bytes: bytes) -> str | None:
        resp = await self._client.put(
            f"{self.base_url}/internal/v1/worker/calls/{call_id}/recording",
            content=ogg_bytes,
            headers={**self._headers(), "Content-Type": "audio/ogg"},
            timeout=30.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data.get("recording_ref") or "") or None

    async def complete_call(self, call_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(
            f"{self.base_url}/internal/v1/worker/calls/{call_id}/complete",
            json=payload,
            headers=self._headers(),
            timeout=15.0,
        )
        resp.raise_for_status()
        return dict(resp.json())
