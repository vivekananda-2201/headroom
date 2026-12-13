"""Shared test doubles: mock power provider, in-process Voice Node HTTP server, and config helper."""

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from aiohttp import web
from ruamel.yaml import YAML

from headroom.config import NodeConfig
from headroom.power.base import PowerInfo, PowerState


@dataclass
class MockVmRecord:
    state: PowerState = "TERMINATED"
    machine_type: str = "test-vcpu-8"
    starts: int = 0
    stops: int = 0
    fail_stop: bool = False


class MockPowerProvider:
    """In-memory programmable PowerProvider stub for unit & integration tests."""

    def __init__(self, initial: dict[str, MockVmRecord] | None = None) -> None:
        self.vms: dict[str, MockVmRecord] = initial or {}
        self.events: list[tuple[str, str]] = []

    def ensure(self, node_id: str) -> MockVmRecord:
        return self.vms.setdefault(node_id, MockVmRecord())

    def describe(self, node: NodeConfig) -> PowerInfo:
        vm = self.ensure(node.id)
        return PowerInfo(state=vm.state, machine_type=vm.machine_type)

    def start(self, node: NodeConfig) -> None:
        vm = self.ensure(node.id)
        vm.starts += 1
        vm.state = "RUNNING"
        self.events.append(("start", node.id))

    def stop(self, node: NodeConfig) -> None:
        vm = self.ensure(node.id)
        if vm.fail_stop:
            raise RuntimeError(f"Simulated power stop failure on {node.id}")
        vm.stops += 1
        vm.state = "TERMINATED"
        self.events.append(("stop", node.id))


@dataclass
class MockVoiceNodeState:
    usable: bool = True
    draining: bool = False
    boot_id: str = "boot-1"
    release: str = "rel-1.0"
    worker_limit: int = 10
    active_calls: int = 0
    jobs: dict[str, bool] = field(default_factory=dict)
    drain_calls: list[bool] = field(default_factory=list)
    fail_drain: bool = False


class MockVoiceNodeServer:
    """Lightweight asyncio HTTP server implementing /internal/v1/* Voice Node contract."""

    def __init__(self, node_id: str, expected_token: str | None = None, state: MockVoiceNodeState | None = None) -> None:
        self.node_id = node_id
        self.expected_token = expected_token
        self.state = state or MockVoiceNodeState()
        self._runner: web.AppRunner | None = None
        self.port: int = 0

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _check_auth(self, request: web.Request) -> None:
        if not self.expected_token:
            return
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {self.expected_token}":
            raise web.HTTPUnauthorized(text="Unauthorized")

    async def start(self) -> int:
        app = web.Application()

        async def handle_ready(request: web.Request) -> web.Response:
            self._check_auth(request)
            ready = bool(self.state.usable and not self.state.draining)
            return web.json_response(
                {
                    "usable": self.state.usable,
                    "ready": ready,
                    "draining": self.state.draining,
                    "boot_id": self.state.boot_id,
                    "release": self.state.release,
                    "worker_limit": self.state.worker_limit,
                    "active_calls": self.state.active_calls,
                }
            )

        async def handle_drain(request: web.Request) -> web.Response:
            self._check_auth(request)
            if self.state.fail_drain:
                raise web.HTTPInternalServerError(text="Simulated drain failure")
            body = await request.json()
            flag = bool(body.get("drain", False))
            self.state.drain_calls.append(flag)
            self.state.draining = flag
            return web.json_response(
                {
                    "draining": self.state.draining,
                    "active_calls": self.state.active_calls,
                }
            )

        async def handle_job(request: web.Request) -> web.Response:
            self._check_auth(request)
            ext_id = request.match_info["external_id"]
            if ext_id not in self.state.jobs:
                raise web.HTTPNotFound(text=json.dumps({"active": False}))
            return web.json_response({"active": bool(self.state.jobs[ext_id])})

        app.router.add_get("/internal/v1/ready", handle_ready)
        app.router.add_post("/internal/v1/drain", handle_drain)
        app.router.add_get("/internal/v1/jobs/{external_id}", handle_job)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server is not None
        self.port = int(site._server.sockets[0].getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


def write_test_config(path: Path, data: dict[str, Any]) -> Path:
    yaml = YAML()
    with path.open("w", encoding="utf-8") as fh:
        yaml.dump(data, fh)
    return path
