"""Synchronous HTTP Control API for headroom fleet and lease operations."""

import asyncio
from dataclasses import dataclass
import hmac
import json
import os
from typing import Any

from aiohttp import web

from .ai import AiService
from .calls import CallOrchestrator
from .config import Config
from .controller import FleetController
from .leases import (
    Direction,
    HeadroomError,
    LeaseRecord,
    NoCapacityError,
    utc_now,
)
from .platform_api import register_platform_routes
from .platform_store import PlatformStore
from .recordings import RecordingStore
from .store import StateStore
from .webhooks import WebhookDispatcher


@dataclass(frozen=True)
class AuthContext:
    is_admin: bool
    workload: str | None


def _bearer_token(request: web.Request) -> str | None:
    raw = request.headers.get("Authorization", "")
    if not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _authenticate(request: web.Request, config: Config) -> AuthContext:
    if not config.server.auth.require_auth:
        return AuthContext(is_admin=True, workload=None)

    token = _bearer_token(request)
    if not token:
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "unauthorized", "detail": "Missing Bearer token"}),
            content_type="application/json",
        )

    admin_env = config.server.auth.admin_token_env
    if admin_env:
        expected_admin = os.getenv(admin_env, "").strip()
        if expected_admin and hmac.compare_digest(token, expected_admin):
            return AuthContext(is_admin=True, workload=None)

    for workload, env_var in config.server.auth.workload_token_envs.items():
        expected = os.getenv(env_var, "").strip()
        if expected and hmac.compare_digest(token, expected):
            return AuthContext(is_admin=False, workload=workload)

    raise web.HTTPUnauthorized(
        text=json.dumps({"error": "unauthorized", "detail": "Invalid Bearer token"}),
        content_type="application/json",
    )


def _require_admin(auth: AuthContext) -> None:
    if not auth.is_admin:
        raise web.HTTPForbidden(
            text=json.dumps({"error": "forbidden", "detail": "Admin token required for fleet operations"}),
            content_type="application/json",
        )


def _require_workload_match(auth: AuthContext, workload: str) -> None:
    if auth.is_admin:
        return
    if auth.workload != workload:
        raise web.HTTPForbidden(
            text=json.dumps(
                {
                    "error": "forbidden",
                    "detail": f"Workload token {auth.workload!r} cannot access workload {workload!r}",
                }
            ),
            content_type="application/json",
        )


def _attach_node_url(config: Config, lease: LeaseRecord) -> dict[str, Any]:
    node = config.node(lease.node_id)
    enriched = lease.with_node_url(node.lease_url if node is not None else None)
    return enriched.to_dict()


async def _json_body(request: web.Request, *, required: bool = True) -> dict[str, Any]:
    raw = await request.read()
    if not raw:
        if required:
            raise HeadroomError("Request JSON body is required")
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HeadroomError(f"Invalid JSON payload: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HeadroomError("Request JSON body must be an object")
    return parsed


def create_app(
    config: Config,
    store: StateStore,
    controller: FleetController,
    runtime_state: dict[str, Any],
    *,
    platform_services: dict[str, Any] | None = None,
) -> web.Application:
    """Construct the aiohttp web.Application wired to StateStore and FleetController."""

    @web.middleware
    async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        try:
            return await handler(request)
        except NoCapacityError as exc:
            controller.request_urgent_wake()
            return web.json_response(
                exc.to_payload(),
                status=exc.status_code,
                headers={"Retry-After": str(exc.retry_after_seconds)},
            )
        except HeadroomError as exc:
            return web.json_response(exc.to_payload(), status=exc.status_code)

    app = web.Application(middlewares=[error_middleware], client_max_size=55 * 1024 * 1024)

    async def health(_request: web.Request) -> web.Response:
        is_ok = bool(runtime_state.get("running", False) and runtime_state.get("is_leader", False))
        payload = {
            "status": "ok" if is_ok else "starting",
            "is_leader": bool(runtime_state.get("is_leader", False)),
            "in_service": bool(runtime_state.get("in_service", False)),
            "ready_nodes": int(runtime_state.get("ready_nodes", 0)),
        }
        return web.json_response(payload, status=200 if is_ok else 503)

    async def status(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        _require_admin(auth)
        now = utc_now()
        node_order = tuple(n.id for n in config.nodes)
        snap = await asyncio.to_thread(
            store.fleet_snapshot,
            node_order,
            config.scaling.reserved_inbound_slots,
            now,
        )
        in_service = config.schedule.allows(now, warmup=True)
        effective_min_warm = (
            config.scaling.min_warm_nodes if in_service else config.scaling.off_hours_min_warm_nodes
        )
        return web.json_response(
            {
                "in_service": in_service,
                "min_warm_nodes": effective_min_warm,
                "total_capacity": snap.total_capacity,
                "ready_nodes": snap.ready_nodes,
                "active_inbound": snap.active_inbound,
                "active_outbound": snap.active_outbound,
                "provisional_inbound": snap.provisional_inbound,
                "provisional_outbound": snap.provisional_outbound,
                "available_inbound_headroom": snap.available_inbound_headroom,
                "available_outbound_slots": snap.available_outbound_slots,
                "nodes_waking": snap.nodes_waking,
            }
        )

    async def acquire_lease(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        body = await _json_body(request, required=True)

        direction_raw = body.get("direction")
        if direction_raw not in ("inbound", "outbound"):
            raise HeadroomError("'direction' must be 'inbound' or 'outbound'")
        direction: Direction = direction_raw

        workload = str(body.get("workload", "")).strip()
        if not workload:
            raise HeadroomError("'workload' must be a non-empty string")
        _require_workload_match(auth, workload)

        external_id = str(body.get("external_id", "")).strip()
        if not external_id:
            raise HeadroomError("'external_id' must be a non-empty string")

        provisional = body.get("provisional", False)
        if type(provisional) is not bool:
            raise HeadroomError("'provisional' must be a boolean")

        ttl_raw = body.get("ttl_seconds", config.scaling.default_lease_ttl_seconds)
        if type(ttl_raw) is not int or ttl_raw < 1 or ttl_raw > config.scaling.max_lease_lifetime_seconds:
            raise HeadroomError(
                f"'ttl_seconds' must be an integer between 1 and {config.scaling.max_lease_lifetime_seconds}"
            )

        if "provisional_ttl_seconds" in body and body["provisional_ttl_seconds"] is not None:
            prov_ttl_raw = body["provisional_ttl_seconds"]
            if type(prov_ttl_raw) is not int or prov_ttl_raw < 1 or prov_ttl_raw > config.scaling.max_lease_lifetime_seconds:
                raise HeadroomError("'provisional_ttl_seconds' must be a positive integer")
            provisional_ttl = prov_ttl_raw
        elif "ttl_seconds" in body:
            provisional_ttl = min(ttl_raw, config.scaling.default_provisional_ttl_seconds)
        else:
            provisional_ttl = config.scaling.default_provisional_ttl_seconds

        preferred_node_id = body.get("preferred_node_id")
        if preferred_node_id is not None:
            preferred_node_id = str(preferred_node_id).strip() or None
            if preferred_node_id and config.node(preferred_node_id) is None:
                raise HeadroomError(f"Unknown preferred_node_id {preferred_node_id!r}")

        node_order = tuple(n.id for n in config.nodes)
        outcome = await asyncio.to_thread(
            store.acquire_lease,
            node_order=node_order,
            direction=direction,
            workload=workload,
            external_id=external_id,
            active_ttl_seconds=ttl_raw,
            provisional=provisional,
            provisional_ttl_seconds=provisional_ttl,
            reserved_inbound_slots=config.scaling.reserved_inbound_slots,
            retry_after_seconds=config.scaling.retry_after_seconds,
            preferred_node_id=preferred_node_id,
            now=utc_now(),
        )
        if outcome.needs_urgent_wake:
            controller.request_urgent_wake()
        return web.json_response(_attach_node_url(config, outcome.lease), status=201 if outcome.created else 200)

    async def activate_lease(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        lease_id = request.match_info["lease_id"]
        body = await _json_body(request, required=False)

        ttl_raw = body.get("ttl_seconds")
        if ttl_raw is not None and (type(ttl_raw) is not int or ttl_raw < 1 or ttl_raw > config.scaling.max_lease_lifetime_seconds):
            raise HeadroomError(
                f"'ttl_seconds' must be an integer between 1 and {config.scaling.max_lease_lifetime_seconds}"
            )

        now = utc_now()
        existing = await asyncio.to_thread(store.get_lease, lease_id, now)
        if existing is None:
            return web.json_response({"error": "lease_not_found", "detail": f"Lease {lease_id!r} not found"}, status=404)
        _require_workload_match(auth, existing.workload)

        updated = await asyncio.to_thread(store.activate_lease, lease_id, ttl_raw, now)
        return web.json_response(_attach_node_url(config, updated), status=200)

    async def heartbeat_lease(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        lease_id = request.match_info["lease_id"]
        body = await _json_body(request, required=False)

        ttl_raw = body.get("ttl_seconds")
        if ttl_raw is not None and (type(ttl_raw) is not int or ttl_raw < 1 or ttl_raw > config.scaling.max_lease_lifetime_seconds):
            raise HeadroomError(
                f"'ttl_seconds' must be an integer between 1 and {config.scaling.max_lease_lifetime_seconds}"
            )

        now = utc_now()
        existing = await asyncio.to_thread(store.get_lease, lease_id, now)
        if existing is None:
            return web.json_response({"error": "lease_not_found", "detail": f"Lease {lease_id!r} not found"}, status=404)
        _require_workload_match(auth, existing.workload)

        updated = await asyncio.to_thread(store.heartbeat_lease, lease_id, ttl_raw, now)
        return web.json_response(_attach_node_url(config, updated), status=200)

    async def delete_lease(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        lease_id = request.match_info["lease_id"]
        now = utc_now()
        existing = await asyncio.to_thread(store.get_lease, lease_id, now)
        if existing is None:
            return web.json_response({"error": "lease_not_found", "detail": f"Lease {lease_id!r} not found"}, status=404)
        _require_workload_match(auth, existing.workload)

        released = await asyncio.to_thread(store.release_lease, lease_id, now)
        return web.json_response(_attach_node_url(config, released), status=200)

    async def list_leases(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        node_id = request.query.get("node_id") or None
        direction = request.query.get("direction") or None
        if direction and direction not in ("inbound", "outbound"):
            raise HeadroomError("Query 'direction' must be 'inbound' or 'outbound'")
        req_workload = request.query.get("workload") or None
        if not auth.is_admin:
            if req_workload is not None:
                _require_workload_match(auth, req_workload)
            req_workload = auth.workload
        state_filter = request.query.get("state", "live")
        if state_filter not in ("live", "all", "provisional", "active", "released", "expired"):
            raise HeadroomError("Invalid query 'state'")

        rows = await asyncio.to_thread(
            store.list_leases,
            node_id=node_id,
            direction=direction,
            workload=req_workload,
            state_filter=state_filter,
            now=utc_now(),
        )
        return web.json_response({"leases": [_attach_node_url(config, row) for row in rows]})

    async def list_nodes(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        snap = await asyncio.to_thread(
            store.fleet_snapshot,
            tuple(n.id for n in config.nodes),
            config.scaling.reserved_inbound_slots,
            utc_now(),
        )
        if auth.is_admin:
            return web.json_response({"nodes": snap.nodes})
        # Workload callers see only node routing/capacity readiness fields (no cross-workload telemetry).
        safe_nodes = [
            {
                "id": node["id"],
                "ready": bool(node["ready"]),
                "schedulable": bool(node["schedulable"]),
                "draining": bool(node["draining"] or node["admin_draining"] or node["node_draining"]),
                "boot_id": node["boot_id"],
                "verified_capacity": int(node["verified_capacity"]),
                "free_slots": int(node["free_slots"]),
            }
            for node in snap.nodes
        ]
        return web.json_response({"nodes": safe_nodes})

    async def drain_node(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        _require_admin(auth)
        node_id = request.match_info["node_id"]
        body = await _json_body(request, required=True)
        drain_flag = body.get("drain")
        if type(drain_flag) is not bool:
            raise HeadroomError("'drain' must be a boolean")
        result = await controller.set_admin_drain(node_id, drain_flag, utc_now())
        return web.json_response(result, status=200)

    async def qualify_node(request: web.Request) -> web.Response:
        auth = _authenticate(request, config)
        _require_admin(auth)
        node_id = request.match_info["node_id"]
        await controller.trigger_manual_qualification(node_id, utc_now())
        return web.json_response({"node_id": node_id, "status": "started"}, status=202)

    app.router.add_get(config.server.status_path, health)
    app.router.add_get("/v1/status", status)
    app.router.add_post("/v1/leases", acquire_lease)
    app.router.add_post("/v1/leases/{lease_id}/activate", activate_lease)
    app.router.add_post("/v1/leases/{lease_id}/heartbeat", heartbeat_lease)
    app.router.add_delete("/v1/leases/{lease_id}", delete_lease)
    app.router.add_get("/v1/leases", list_leases)
    app.router.add_get("/v1/nodes", list_nodes)
    app.router.add_post("/v1/nodes/{node_id}/drain", drain_node)
    app.router.add_post("/v1/nodes/{node_id}/qualify", qualify_node)
    if platform_services is not None:
        register_platform_routes(
            app,
            config=config,
            pstore=platform_services["pstore"],
            controller=controller,
            calls=platform_services["calls"],
            webhooks=platform_services["webhooks"],
            recordings=platform_services["recordings"],
            ai_service=platform_services["ai_service"],
            runtime_state=runtime_state,
            policy_manager=platform_services.get("policy_manager"),
            log_handler=platform_services.get("log_handler"),
        )
    return app
