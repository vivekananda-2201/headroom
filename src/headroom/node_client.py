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

    def _headers_for(self, node: NodeConfig) -> dict[str, str]:
        if not node.token_env:
            return {}
        token = os.getenv(node.token_env, "").strip()
        if not token:
            raise RuntimeError(f"Missing bearer token in environment variable {node.token_env!r} for node {node.id!r}")
        return {"Authorization": f"Bearer {token}"}

    async def close(self) -> None:
        for client in self._clients_by_ca.values():
            await client.aclose()
        self._clients_by_ca.clear()

    async def ready(self, node: NodeConfig) -> NodeReadyStatus:
        resp = await self._client_for(node).request(
            "GET",
            f"{node.url}/internal/v1/ready",
            headers=self._headers_for(node),
        )
        resp.raise_for_status()
        data = resp.json()
        return NodeReadyStatus(
            usable=bool(data["usable"]),
            ready=bool(data["ready"]),
            draining=bool(data["draining"]),
            boot_id=str(data["boot_id"]),
            release=str(data["release"]),
            worker_limit=int(data["worker_limit"]),
            active_calls=int(data["active_calls"]),
        )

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

    async def job_active(self, node: NodeConfig, external_id: str) -> bool:
        encoded = quote(external_id, safe="")
        resp = await self._client_for(node).request(
            "GET",
            f"{node.url}/internal/v1/jobs/{encoded}",
            headers=self._headers_for(node),
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        data = resp.json()
        return bool(data.get("active", False))
