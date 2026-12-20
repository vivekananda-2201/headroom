"""Async HTTP client implementing the minimal 3-endpoint Voice Node contract."""

from dataclasses import dataclass
import os
from typing import Any
from urllib.parse import quote

import httpx

from .config import NodeConfig


@dataclass(frozen=True)
class NodeReadyStatus:
    """Normalized payload from GET /internal/v1/ready."""

    usable: bool
    ready: bool
    draining: bool
    boot_id: str
    release: str
    worker_limit: int
    active_calls: int

    def to_health_dict(self) -> dict[str, Any]:
        return {
            "usable": self.usable,
            "ready": self.ready,
            "draining": self.draining,
            "boot_id": self.boot_id,
            "release": self.release,
            "worker_limit": self.worker_limit,
            "active_calls": self.active_calls,
        }


@dataclass(frozen=True)
class NodeDrainStatus:
    """Normalized payload from POST /internal/v1/drain."""

    draining: bool
    active_calls: int


class NodeClient:
    """HTTP client talking to voice nodes over /internal/v1/*."""

    def __init__(self, timeout_seconds: float = 5.0, client: httpx.AsyncClient | None = None) -> None:
        self._timeout = timeout_seconds
        self._injected_client = client
        self._clients_by_ca: dict[str | None, httpx.AsyncClient] = {}

    def _client_for(self, node: NodeConfig) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        ca_path: str | None = None
        if node.ca_file_env:
            env_val = os.getenv(node.ca_file_env, "").strip()
            if env_val:
                ca_path = env_val
        cached = self._clients_by_ca.get(ca_path)
        if cached is None:
            cached = httpx.AsyncClient(timeout=self._timeout, verify=ca_path or True)
            self._clients_by_ca[ca_path] = cached
        return cached

    def _headers_for(self, node: NodeConfig, *, unified: bool = False) -> dict[str, str]:
        env_var = node.unified_token_env if unified else node.token_env
        if not env_var:
            return {}
        token = os.getenv(env_var, "").strip()
        if not token:
            raise RuntimeError(f"Missing bearer token in environment variable {env_var!r} for node {node.id!r}")
        return {"Authorization": f"Bearer {token}"}

    def _unified_client_for(self, node: NodeConfig) -> httpx.AsyncClient:
        if self._injected_client is not None:
            return self._injected_client
        ca_path: str | None = None
        if node.unified_ca_file_env:
            env_val = os.getenv(node.unified_ca_file_env, "").strip()
            if env_val:
                ca_path = env_val
        cached = self._clients_by_ca.get(ca_path)
        if cached is None:
            cached = httpx.AsyncClient(timeout=self._timeout, verify=ca_path or True)
            self._clients_by_ca[ca_path] = cached
        return cached

    async def close(self) -> None:
        for client in self._clients_by_ca.values():
            await client.aclose()
        self._clients_by_ca.clear()

    async def ready(self, node: NodeConfig, *, unified: bool = False) -> NodeReadyStatus:
        client = self._unified_client_for(node) if unified else self._client_for(node)
        base_url = node.unified_url if unified else node.url
        resp = await client.request(
            "GET",
            f"{base_url}/internal/v1/ready",
            headers=self._headers_for(node, unified=unified),
        )
        resp.raise_for_status()
        data = resp.json()
        return NodeReadyStatus(
            usable=bool(data.get("usable", data.get("ready", False))),
            ready=bool(data["ready"]),
            draining=bool(data["draining"]),
            boot_id=str(data["boot_id"]),
            release=str(data.get("release") or data.get("version") or ""),
            worker_limit=int(data["worker_limit"]),
            active_calls=int(data["active_calls"]),
        )

    async def ready_raw(self, node: NodeConfig, *, unified: bool = True) -> dict[str, Any]:
        client = self._unified_client_for(node) if unified else self._client_for(node)
        base_url = node.unified_url if unified else node.url
        resp = await client.request(
            "GET",
            f"{base_url}/internal/v1/ready",
            headers=self._headers_for(node, unified=unified),
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def drain(self, node: NodeConfig, *, drain: bool) -> NodeDrainStatus:
        resp = await self._client_for(node).request(
            "POST",
            f"{node.url}/internal/v1/drain",
            headers=self._headers_for(node),
            json={"drain": bool(drain)},
        )
        resp.raise_for_status()
        data = resp.json()
        return NodeDrainStatus(
            draining=bool(data.get("draining", drain)),
            active_calls=int(data.get("active_calls", 0)),
        )

    async def job_active(self, node: NodeConfig, external_id: str, *, unified: bool = False) -> bool:
        encoded = quote(external_id, safe="")
        client = self._unified_client_for(node) if unified else self._client_for(node)
        base_url = node.unified_url if unified else node.url
        resp = await client.request(
            "GET",
            f"{base_url}/internal/v1/jobs/{encoded}",
            headers=self._headers_for(node, unified=unified),
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        data = resp.json()
        return bool(data.get("active", False))

    async def dispatch_job(self, node: NodeConfig, payload: dict[str, Any], *, timeout_seconds: float = 15.0) -> dict[str, Any]:
        resp = await self._unified_client_for(node).request(
            "POST",
            f"{node.unified_url}/internal/v1/jobs",
            headers=self._headers_for(node, unified=True),
            json=payload,
            timeout=timeout_seconds,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def transfer_call(self, node: NodeConfig, call_id: str, destination: str) -> dict[str, Any]:
        encoded = quote(call_id, safe="")
        resp = await self._unified_client_for(node).request(
            "POST",
            f"{node.unified_url}/internal/v1/calls/{encoded}/transfer",
            headers=self._headers_for(node, unified=True),
            json={"destination": destination},
            timeout=10.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def hangup_call(self, node: NodeConfig, call_id: str, *, room_name: str = "") -> dict[str, Any]:
        encoded = quote(call_id, safe="")
        resp = await self._unified_client_for(node).request(
            "POST",
            f"{node.unified_url}/internal/v1/calls/{encoded}/hangup",
            headers=self._headers_for(node, unified=True),
            json={"room_name": room_name},
            timeout=10.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def list_trunks(self, node: NodeConfig) -> dict[str, Any]:
        resp = await self._unified_client_for(node).request(
            "GET",
            f"{node.unified_url}/internal/v1/trunks",
            headers=self._headers_for(node, unified=True),
            timeout=10.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def sync_trunks(
        self,
        node: NodeConfig,
        *,
        routing_slots: list[str],
        outbound_numbers: list[str],
        agent_name: str = "headroom-voice",
    ) -> dict[str, Any]:
        resp = await self._unified_client_for(node).request(
            "POST",
            f"{node.unified_url}/internal/v1/trunks/sync",
            headers=self._headers_for(node, unified=True),
            json={
                "routing_slots": routing_slots,
                "outbound_numbers": outbound_numbers,
                "agent_name": agent_name,
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        return dict(resp.json())

    async def fetch_logs(self, node: NodeConfig, *, service: str, lines: int = 200) -> dict[str, Any]:
        """Fetch bounded logs from unified_node_port (5097) when configured, else node.port (Guard 2)."""
        use_unified = node.unified_node_port is not None
        client = self._unified_client_for(node) if use_unified else self._client_for(node)
        base_url = node.unified_url if use_unified else node.url
        resp = await client.request(
            "GET",
            f"{base_url}/internal/v1/logs",
            params={"service": service, "lines": str(max(1, min(1000, int(lines or 200))))},
            headers=self._headers_for(node, unified=use_unified),
            timeout=8.0,
        )
        data = resp.json() if resp.content else {}
        return {"status_code": resp.status_code, "data": dict(data) if isinstance(data, dict) else {}}
