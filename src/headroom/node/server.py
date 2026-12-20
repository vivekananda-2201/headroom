"""Neutral Voice Node daemon (:5097 VPC TLS) managing LiveKit rooms, SIP dispatch, and trunks."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import shutil
import ssl
from typing import Any
import uuid

from aiohttp import web
import httpx

from headroom import __version__
from headroom.node.sip_sync import HeadroomSipManager, OUTBOUND_TRUNK_NAME

log = logging.getLogger("headroom.node.server")

_SIP_CODE_STATUS = {
    486: "busy",
    600: "busy",
    408: "no_answer",
    480: "no_answer",
    487: "no_answer",
}
_NON_RETRYABLE_TWIRP = frozenset(
    {"failed_precondition", "invalid_argument", "not_found", "permission_denied", "unauthenticated"}
)
_ALLOWED_LOG_SERVICES = frozenset({"headroom-node", "headroom-voice", "livekit-sip"})


def _read_proc_cpu_times() -> tuple[int, int] | None:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            first = fh.readline().split()
        if len(first) < 5 or first[0] != "cpu":
            return None
        nums = [int(v) for v in first[1:]]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        total = sum(nums)
        return total, idle
    except Exception:
        return None


def _read_meminfo_mb() -> tuple[int | None, int | None]:
    try:
        vals: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    vals[parts[0]] = int(parts[1])
        total_kb = vals.get("MemTotal:")
        avail_kb = vals.get("MemAvailable:")
        if total_kb is None or avail_kb is None:
            return None, None
        total_mb = total_kb // 1024
        used_mb = max(0, (total_kb - avail_kb) // 1024)
        return used_mb, total_mb
    except Exception:
        return None, None


class _HostTelemetry:
    """Zero-dependency non-blocking host telemetry sampler using Linux /proc + stdlib."""

    def __init__(self) -> None:
        self._last_cpu = _read_proc_cpu_times()

    def sample(self) -> dict[str, float | int | None]:
        cpu_pct: float | None = None
        cur = _read_proc_cpu_times()
        if cur is not None:
            if self._last_cpu is not None:
                dt = cur[0] - self._last_cpu[0]
                di = cur[1] - self._last_cpu[1]
                if dt > 0:
                    cpu_pct = round(max(0.0, min(100.0, (1.0 - (di / dt)) * 100.0)), 1)
            self._last_cpu = cur
        ram_used_mb, ram_total_mb = _read_meminfo_mb()
        try:
            disk_free_gb: float | None = round(shutil.disk_usage("/").free / (1024 ** 3), 2)
        except Exception:
            disk_free_gb = None
        try:
            load_1m: float | None = round(os.getloadavg()[0], 2)
        except Exception:
            load_1m = None
        return {
            "cpu_percent": cpu_pct,
            "ram_used_mb": ram_used_mb,
            "ram_total_mb": ram_total_mb,
            "disk_free_gb": disk_free_gb,
            "load_1m": load_1m,
        }


def build_log_command(service: str, lines: int) -> list[str]:
    """Build strict allowlisted argv list for service logs (never uses shell=True)."""
    svc = str(service or "").strip()
    if svc not in _ALLOWED_LOG_SERVICES:
        raise ValueError(f"Unsupported log service: {svc!r}")
    count = max(1, min(1000, int(lines or 200)))
    if svc == "livekit-sip":
        return ["docker", "logs", "--tail", str(count), "livekit-sip"]
    return ["journalctl", "-u", svc, "-n", str(count), "--no-pager", "-o", "short-iso"]


async def _fetch_gce_external_ip(client: httpx.AsyncClient) -> str:
    override = os.getenv("HEADROOM_SIP_PUBLIC_IP", "").strip()
    if override:
        return override
    try:
        resp = await client.get(
            "http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip",
            headers={"Metadata-Flavor": "Google"},
            timeout=1.5,
        )
        if resp.status_code == 200:
            return resp.text.strip()
    except Exception:
        pass
    return ""


def classify_sip_failure(exc: Exception) -> tuple[str, str]:
    """Map SIP/Twirp exceptions from create_sip_participant into terminal call status + reason."""
    reason = str(exc)[:300]
    sip_code_raw = getattr(exc, "sip_status_code", None)
    if sip_code_raw is None:
        meta = getattr(exc, "metadata", None)
        if isinstance(meta, dict):
            sip_code_raw = meta.get("sip_status_code")
    sip_code: int | None = None
    if sip_code_raw is not None:
        try:
            sip_code = int(str(sip_code_raw).strip())
        except ValueError:
            sip_code = None
    if sip_code is not None and sip_code in _SIP_CODE_STATUS:
        return _SIP_CODE_STATUS[sip_code], reason
    low = reason.lower()
    if any(tok in low for tok in ("486", "600", "busy")):
        return "busy", reason
    if any(tok in low for tok in ("408", "480", "487", "no-answer", "no_answer", "request timeout", "temporarily unavailable", "canceled", "cancelled")):
        return "no_answer", reason
    twirp_code = str(getattr(exc, "code", "") or "").lower()
    if twirp_code in _NON_RETRYABLE_TWIRP:
        return "failed", reason
    return "failed", reason


class HeadroomNodeService:
    """Generic LiveKit + SIP control bridge with zero product-specific logic."""

    def __init__(
        self,
        *,
        token: str,
        worker_port: int = 8085,
        worker_limit: int = 15,
        release_tag: str = "",
        agent_name: str = "headroom-voice",
        outbound_trunk_id: str = "",
        outbound_address: str = "",
        outbound_username: str = "",
        outbound_password: str = "",
        primary_internal_url: str = "",
        worker_token: str = "",
        primary_ca_file: str = "",
        lk_api: Any | None = None,
        http_client: httpx.AsyncClient | None = None,
        primary_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if len(token.strip()) < 16:
            raise ValueError("HEADROOM_NODE_TOKEN must contain at least 16 characters")
        self.token = token.strip()
        self.worker_url = f"http://127.0.0.1:{worker_port}/"
        self.worker_limit = int(worker_limit)
        self.release_tag = release_tag or __version__
        self.agent_name = agent_name
        self.outbound_trunk_id = outbound_trunk_id.strip()
        self.outbound_address = outbound_address.strip()
        self.outbound_username = outbound_username.strip()
        self.outbound_password = outbound_password
        self.primary_internal_url = primary_internal_url.strip().rstrip("/")
        self.worker_token = worker_token.strip()
        self.primary_ca_file = primary_ca_file.strip()
        self.boot_id = uuid.uuid4().hex
        self.draining = False
        self.jobs: dict[str, dict[str, Any]] = {}
        self.call_rooms: dict[str, tuple[str, str]] = {}  # call_id -> (room_name, participant_identity)
        self.sip_public_ip = ""
        self._telemetry = _HostTelemetry()
        self._lk = lk_api
        self._http = http_client
        self._primary_http = primary_http_client
        self._owns_primary_http = primary_http_client is None
        self._dial_tasks: set[asyncio.Task[Any]] = set()

    async def start(self) -> None:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=6.0)
        if self._primary_http is None and self.primary_internal_url and self.worker_token:
            self._primary_http = httpx.AsyncClient(
                timeout=12.0,
                verify=(self.primary_ca_file or True),
                headers={"Authorization": f"Bearer {self.worker_token}"},
            )
            self._owns_primary_http = True
        if self._lk is None:
            from livekit import api

            self._lk = api.LiveKitAPI(
                url=os.getenv("LIVEKIT_URL", "ws://127.0.0.1:7880"),
                api_key=os.environ["LIVEKIT_API_KEY"],
                api_secret=os.environ["LIVEKIT_API_SECRET"],
            )
        if not self.sip_public_ip:
            self.sip_public_ip = await _fetch_gce_external_ip(self._http)
        if not self.outbound_trunk_id:
            await self._discover_outbound_trunk()

    async def _discover_outbound_trunk(self) -> str:
        if self._lk is None:
            return ""
        try:
            from livekit import api

            existing = await self._lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
            match = next((t for t in existing.items if t.name == OUTBOUND_TRUNK_NAME), None)
            if match is not None:
                self.outbound_trunk_id = str(match.sip_trunk_id)
                log.info("Auto-discovered %s (%s)", OUTBOUND_TRUNK_NAME, self.outbound_trunk_id)
                return self.outbound_trunk_id
        except Exception:
            log.debug("Outbound trunk auto-discovery skipped")
        return ""

    async def stop(self) -> None:
        tasks = list(self._dial_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._primary_http is not None and self._owns_primary_http:
            await self._primary_http.aclose()
        if self._http is not None:
            await self._http.aclose()
        if self._lk is not None:
            await self._lk.aclose()

    def _check_auth(self, request: web.Request) -> None:
        raw = request.headers.get("Authorization", "")
        parts = raw.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not hmac.compare_digest(parts[1].strip(), self.token):
            raise web.HTTPUnauthorized(text='{"error":"unauthorized"}', content_type="application/json")

    async def _worker_alive(self) -> bool:
        try:
            assert self._http is not None
            resp = await self._http.get(self.worker_url, timeout=2.0)
            return resp.is_success
        except Exception:
            return False

    def active_calls_count(self) -> int:
        return len({str(j["call_id"]) for j in self.jobs.values() if j.get("active")})

    async def _reconcile_active_jobs(self) -> None:
        if self._lk is None:
            return
        seen: set[str] = set()
        live_jobs: list[dict[str, Any]] = []
        for job in self.jobs.values():
            cid = str(job.get("call_id") or "")
            if cid and cid not in seen and job.get("active") and job.get("status") != "dialing":
                seen.add(cid)
                live_jobs.append(job)
        if not live_jobs:
            return
        from livekit import api

        try:
            res = await self._lk.room.list_rooms(api.ListRoomsRequest())
            live_names = {r.name for r in res.rooms}
        except Exception:
            return
        for job in live_jobs:
            if job["room_name"] not in live_names:
                job["active"] = False
                job["status"] = "completed"
                self.call_rooms.pop(str(job["call_id"]), None)

    async def handle_ready(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        usable = await self._worker_alive()
        if not self.sip_public_ip and self._http is not None:
            self.sip_public_ip = await _fetch_gce_external_ip(self._http)
        await self._reconcile_active_jobs()
        active = self.active_calls_count()
        metrics = self._telemetry.sample()
        return web.json_response(
            {
                "usable": usable,
                "ready": bool(usable and not self.draining),
                "draining": self.draining,
                "boot_id": self.boot_id,
                "release": self.release_tag,
                "version": __version__,
                "worker_limit": self.worker_limit,
                "active_calls": active,
                "tasks": active,
                "sip_public_ip": self.sip_public_ip,
                **metrics,
            }
        )

    async def handle_logs(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        service = str(request.query.get("service") or "headroom-node").strip()
        raw_lines = request.query.get("lines", "200")
        try:
            lines = max(1, min(1000, int(raw_lines)))
        except ValueError:
            return web.json_response({"error": "invalid_lines", "detail": "lines must be an integer"}, status=400)
        try:
            cmd = build_log_command(service, lines)
        except ValueError as exc:
            return web.json_response({"error": "invalid_service", "detail": str(exc)}, status=400)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return web.json_response(
                    {"error": "log_timeout", "detail": f"Timed out reading logs for {service}"},
                    status=504,
                )
        except FileNotFoundError:
            return web.json_response(
                {"error": "log_unavailable", "detail": f"Log reader binary unavailable for {service}"},
                status=503,
            )

        out_text = stdout_b.decode("utf-8", errors="replace")
        err_text = stderr_b.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            low_err = err_text.lower()
            if "permission denied" in low_err or "insufficient permissions" in low_err or "no journal files were opened" in low_err:
                detail = (
                    "livekit-sip uses Docker json-file logs and headroom-node runs without root/docker group access. "
                    "Switch livekit-sip log driver to journald during maintenance to enable viewing here."
                    if service == "livekit-sip"
                    else f"Insufficient permissions to read {service} journal logs."
                )
                return web.json_response({"ok": False, "error": "permission_denied", "service": service, "detail": detail}, status=403)
            return web.json_response(
                {"ok": False, "error": "log_error", "service": service, "detail": (err_text or out_text).strip()[:400]},
                status=502,
            )

        combined = (out_text + ("\n" + err_text if err_text and service == "livekit-sip" else "")).splitlines()
        return web.json_response(
            {
                "ok": True,
                "service": service,
                "lines": combined[-lines:],
                "truncated": len(combined) > lines,
            }
        )

    async def handle_drain(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        body = await request.json()
        self.draining = bool(body.get("drain", True))
        return web.json_response({"draining": self.draining, "active_calls": self.active_calls_count()})

    async def _report_call_failure(self, call_id: str, *, status: str, reason: str) -> bool:
        """Report pre-answer SIP/dispatch failure to Primary VM so lease releases with ₹0 billing."""
        if not self.primary_internal_url or not self.worker_token or self._primary_http is None:
            log.warning("Cannot report pre-answer %s for %s: Primary callback not configured", status, call_id)
            return False
        url = f"{self.primary_internal_url}/internal/v1/worker/calls/{call_id}/complete"
        payload = {
            "status": status,
            "outcome": status.upper(),
            "failure_reason": reason[:300],
            "duration_seconds": 0,
            "language": "",
            "extracted_data": {},
            "turns": [],
            "usage": {},
            "latency": {},
            "recording_ref": None,
        }
        headers = {"Authorization": f"Bearer {self.worker_token}"}
        for attempt in range(2):
            try:
                resp = await self._primary_http.post(url, json=payload, headers=headers, timeout=12.0)
                if resp.is_success:
                    log.info("Reported pre-answer %s for %s to Primary VM", status, call_id)
                    return True
                log.warning("Primary callback for %s returned HTTP %d (attempt %d)", call_id, resp.status_code, attempt + 1)
            except Exception as exc:
                log.warning("Primary callback error for %s (attempt %d): %s", call_id, attempt + 1, exc)
            if attempt == 0:
                await asyncio.sleep(0.5)
        return False

    async def _dial_and_dispatch(
        self,
        *,
        call_id: str,
        attempt_id: str,
        from_number: str,
        to_number: str,
        agent_name: str,
        metadata: str,
        room_name: str,
        sip_identity: str,
    ) -> None:
        from livekit import api

        assert self._lk is not None
        job = self.jobs[attempt_id]
        try:
            await self._lk.room.create_room(api.CreateRoomRequest(name=room_name, empty_timeout=60))
            sip_req = api.CreateSIPParticipantRequest(
                sip_trunk_id=self.outbound_trunk_id,
                sip_call_to=to_number,
                sip_number=from_number,
                room_name=room_name,
                participant_identity=sip_identity,
                participant_name=to_number,
                play_dialtone=False,
                wait_until_answered=True,
            )
            await self._lk.sip.create_sip_participant(sip_req)
            job["status"] = "answered"
            await self._lk.agent_dispatch.create_dispatch(
                api.CreateAgentDispatchRequest(agent_name=agent_name, room=room_name, metadata=metadata)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status, reason = classify_sip_failure(exc)
            log.warning("Outbound dial/dispatch failed for %s (%s): %s", call_id, status, reason)
            job["active"] = False
            job["status"] = status
            self.call_rooms.pop(call_id, None)
            try:
                await self._lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
            except Exception:
                pass
            await self._report_call_failure(call_id, status=status, reason=reason)

    async def handle_dispatch_job(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        body = await request.json()
        call_id = str(body.get("call_id") or "").strip()
        attempt_id = str(body.get("attempt_id") or call_id).strip()
        from_number = str(body.get("from_number") or "").strip()
        to_number = str(body.get("to_number") or "").strip()
        agent_name = str(body.get("agent_name") or self.agent_name).strip()
        metadata = json.dumps(body.get("metadata") or {"call_id": call_id, "direction": "outbound"})
        room_name = f"hrc-out-{call_id}"
        sip_identity = f"sip-{call_id}"

        if not call_id or not to_number:
            return web.json_response({"status": "failed", "reason": "missing call_id or to_number"}, status=400)
        if not self.outbound_trunk_id:
            await self._discover_outbound_trunk()
        if not self.outbound_trunk_id:
            return web.json_response({"status": "failed", "reason": "outbound_trunk_id not configured"}, status=503)

        assert self._lk is not None
        self.jobs[attempt_id] = {"call_id": call_id, "room_name": room_name, "active": True, "status": "dialing"}
        self.jobs[call_id] = self.jobs[attempt_id]
        self.call_rooms[call_id] = (room_name, sip_identity)

        task = asyncio.create_task(
            self._dial_and_dispatch(
                call_id=call_id,
                attempt_id=attempt_id,
                from_number=from_number,
                to_number=to_number,
                agent_name=agent_name,
                metadata=metadata,
                room_name=room_name,
                sip_identity=sip_identity,
            )
        )
        self._dial_tasks.add(task)
        task.add_done_callback(self._dial_tasks.discard)
        return web.json_response({"status": "dialing", "room_name": room_name, "attempt_id": attempt_id}, status=202)

    async def handle_job_status(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        key = request.match_info["attempt"]
        job = self.jobs.get(key)
        if job is None:
            return web.json_response({"active": False, "status": "unknown"}, status=404)
        # Double-check room existence on LiveKit only after room creation/answer (not mid-setup).
        if job.get("active") and job.get("status") != "dialing" and self._lk is not None:
            from livekit import api

            try:
                res = await self._lk.room.list_rooms(api.ListRoomsRequest(names=[job["room_name"]]))
                if not res.rooms:
                    job["active"] = False
                    job["status"] = "completed"
            except Exception:
                pass
        return web.json_response({"active": bool(job["active"]), "status": str(job["status"])})

    async def handle_transfer(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        from livekit import api

        call_id = request.match_info["call_id"]
        body = await request.json()
        destination = str(body.get("destination") or "").strip()
        if not destination:
            return web.json_response({"ok": False, "error": "missing destination"}, status=400)
        info = self.call_rooms.get(call_id)
        if info is None:
            return web.json_response({"ok": False, "error": "call room not tracked"}, status=404)
        room_name, participant_identity = info
        transfer_to = destination if destination.startswith("tel:") or destination.startswith("sip:") else f"tel:{destination}"
        assert self._lk is not None
        await self._lk.sip.transfer_sip_participant(
            api.TransferSIPParticipantRequest(
                room_name=room_name,
                participant_identity=participant_identity,
                transfer_to=transfer_to,
                play_dialtone=True,
            )
        )
        return web.json_response({"ok": True, "transferred_to": transfer_to})

    async def handle_list_trunks(self, request: web.Request) -> web.Response:
        """Read-only LiveKit trunk & dispatch-rule inspector (passwords strictly redacted)."""
        self._check_auth(request)
        from livekit import api

        assert self._lk is not None
        in_res = await self._lk.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())
        out_res = await self._lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())
        rule_res = await self._lk.sip.list_dispatch_rule(api.ListSIPDispatchRuleRequest())
        inbound = [
            {
                "id": str(t.sip_trunk_id),
                "name": str(t.name),
                "numbers": sorted(str(n) for n in t.numbers),
                "krisp_enabled": bool(getattr(t, "krisp_enabled", False)),
            }
            for t in in_res.items
        ]
        outbound = [
            {
                "id": str(t.sip_trunk_id),
                "name": str(t.name),
                "address": str(t.address),
                "numbers": sorted(str(n) for n in t.numbers),
                "auth_username": str(getattr(t, "auth_username", "") or ""),
                "has_password": bool(getattr(t, "auth_password", "")),
                "password_len": len(str(getattr(t, "auth_password", "") or "")),
            }
            for t in out_res.items
        ]
        rules = [
            {
                "id": str(r.sip_dispatch_rule_id),
                "name": str(r.name),
                "trunk_ids": list(r.trunk_ids),
                "agents": [a.agent_name for a in r.room_config.agents] if r.HasField("room_config") else [],
            }
            for r in rule_res.items
        ]
        return web.json_response({"inbound": inbound, "outbound": outbound, "dispatch_rules": rules})

    async def handle_hangup(self, request: web.Request) -> web.Response:
        """Clean hangup: delete the LiveKit room ONLY so headroom-voice finalizes recording, usage, and lease."""
        self._check_auth(request)
        from livekit import api

        call_id = request.match_info["call_id"]
        body = await request.json() if request.can_read_body else {}
        info = self.call_rooms.get(call_id)
        room_name = info[0] if info is not None else str((body or {}).get("room_name") or "").strip()
        if not room_name:
            return web.json_response({"ok": False, "error": "call room not tracked"}, status=404)
        assert self._lk is not None
        await self._lk.room.delete_room(api.DeleteRoomRequest(room=room_name))
        return web.json_response({"ok": True, "call_id": call_id, "room_name": room_name})

    async def handle_sync_trunks(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        body = await request.json()
        routing_slots = [str(s) for s in (body.get("routing_slots") or [])]
        outbound_numbers = [str(n) for n in (body.get("outbound_numbers") or [])]
        agent_name = str(body.get("agent_name") or self.agent_name).strip()
        assert self._lk is not None
        mgr = HeadroomSipManager(self._lk)
        res = await mgr.sync(
            routing_slots=routing_slots,
            outbound_numbers=outbound_numbers,
            agent_name=agent_name,
            outbound_address=self.outbound_address,
            outbound_username=self.outbound_username,
            outbound_password=self.outbound_password,
        )
        if res.get("outbound_trunk_id"):
            self.outbound_trunk_id = str(res["outbound_trunk_id"])
        return web.json_response({"ok": True, **res})


def create_node_app(service: HeadroomNodeService) -> web.Application:
    app = web.Application()

    async def _on_startup(_app: web.Application) -> None:
        await service.start()

    async def _on_cleanup(_app: web.Application) -> None:
        await service.stop()

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_get("/internal/v1/ready", service.handle_ready)
    app.router.add_get("/internal/v1/logs", service.handle_logs)
    app.router.add_post("/internal/v1/drain", service.handle_drain)
    app.router.add_post("/internal/v1/jobs", service.handle_dispatch_job)
    app.router.add_get("/internal/v1/jobs/{attempt}", service.handle_job_status)
    app.router.add_post("/internal/v1/calls/{call_id}/transfer", service.handle_transfer)
    app.router.add_post("/internal/v1/calls/{call_id}/hangup", service.handle_hangup)
    app.router.add_get("/internal/v1/trunks", service.handle_list_trunks)
    app.router.add_post("/internal/v1/trunks/sync", service.handle_sync_trunks)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="headroom node")
    parser.add_argument("--host", default=os.getenv("HEADROOM_NODE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("HEADROOM_NODE_PORT", "5097")))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    svc = HeadroomNodeService(
        token=os.environ["HEADROOM_NODE_TOKEN"],
        worker_port=int(os.getenv("HEADROOM_WORKER_PORT", "8085")),
        worker_limit=int(os.getenv("HEADROOM_WORKER_MAX_CALLS", "15")),
        release_tag=os.getenv("HEADROOM_RELEASE_ID", __version__),
        agent_name=os.getenv("HEADROOM_AGENT_NAME", "headroom-voice"),
        outbound_trunk_id=os.getenv("HEADROOM_OUTBOUND_TRUNK_ID", ""),
        outbound_address=os.getenv("VOBIZ_OUTBOUND_SIP_DOMAIN", ""),
        outbound_username=os.getenv("VOBIZ_USERNAME", ""),
        outbound_password=os.getenv("VOBIZ_PASSWORD", ""),
        primary_internal_url=os.getenv("HEADROOM_PRIMARY_INTERNAL_URL", ""),
        worker_token=os.getenv("HEADROOM_WORKER_TOKEN", ""),
        primary_ca_file=os.getenv("HEADROOM_PRIMARY_CA_FILE", ""),
    )
    ssl_ctx: ssl.SSLContext | None = None
    cert_file = os.getenv("HEADROOM_NODE_TLS_CERT", "").strip()
    key_file = os.getenv("HEADROOM_NODE_TLS_KEY", "").strip()
    if cert_file and key_file:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)
    web.run_app(create_node_app(svc), host=args.host, port=args.port, ssl_context=ssl_ctx)


if __name__ == "__main__":
    main()
