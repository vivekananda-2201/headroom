"""v0.3.0 full Control Center admin routes (loopback-only) + GET /v1/policy/effective."""

from __future__ import annotations

import asyncio
import csv
from datetime import timedelta
import io
import json
import os
import secrets
import time
from typing import Any, Awaitable, Callable

from aiohttp import web

from .audit import actor_from_request, record_audit
from .calls import CallOrchestrator
from .config import Config
from .controller import FleetController
from .leases import HeadroomError, parse_iso, utc_now
from .migrations import routing_slot_numbers
from .platform_store import PlatformStore, TERMINAL_CALL_STATUSES
from .policy import RuntimePolicyManager
from .recordings import RecordingStore
from .security import (
    generate_app_credentials,
    normalize_e164,
    sign_admin_recording_token,
    validate_admin_url,
    verify_admin_recording_token,
)

_EPHEMERAL_ADMIN_SIGN_KEY = secrets.token_hex(32)
_STARTED_AT_MONO = time.monotonic()
_ALLOWED_DIRS = frozenset({"inbound", "outbound", "both"})
_ALLOWED_BUDGET_MODES = frozenset({"warn", "block"})


def _admin_signing_secret(config: Config) -> str:
    admin_env = config.server.auth.admin_token_env
    expected = os.getenv(admin_env, "").strip() if admin_env else ""
    return expected or _EPHEMERAL_ADMIN_SIGN_KEY


def enforce_safe_lock(policy_manager: RuntimePolicyManager | None) -> None:
    """Reject mutations with HTTP 423 Locked when governance.read_only_safe_lock is active."""
    if policy_manager is not None and policy_manager.current.governance.read_only_safe_lock:
        err = HeadroomError("Read-only safe lock is active. Disable safe lock before making changes.")
        err.status_code = 423
        err.code = "safe_lock_active"
        raise err


def current_slot_range(config: Config, pstore: PlatformStore) -> tuple[int, int]:
    """Return active (start, count) routing slot range from headroom_kv or config defaults."""
    stored = pstore.state.get_kv("routing_slot_range")
    if isinstance(stored, dict):
        try:
            start = int(stored.get("start") or config.platform.routing_slot_start)
            count = int(stored.get("count") or config.platform.routing_slot_count)
            if start >= 1000 and 1 <= count <= 500:
                return start, count
        except (TypeError, ValueError):
            pass
    return int(config.platform.routing_slot_start), int(config.platform.routing_slot_count)


async def sync_trunks_across_nodes(
    config: Config,
    pstore: PlatformStore,
    controller: FleetController,
    *,
    only_node_id: str | None = None,
) -> dict[str, Any]:
    start, count = await asyncio.to_thread(current_slot_range, config, pstore)
    slots = list(routing_slot_numbers(start, count))
    active_nums = [
        str(n["e164"])
        for n in await asyncio.to_thread(pstore.list_numbers, active_only=True)
        if n["direction"] in ("outbound", "both")
    ]
    results: dict[str, Any] = {}
    for node in config.nodes:
        if only_node_id and node.id != only_node_id:
            continue
        if node.unified_node_port is None:
            continue
        try:
            results[node.id] = await controller.nodes.sync_trunks(
                node,
                routing_slots=slots,
                outbound_numbers=active_nums,
            )
        except Exception as exc:
            results[node.id] = {"error": str(exc)}
    return results


def _validate_app_urls_payload(body: dict[str, Any]) -> None:
    if "allowed_webhook_hosts" in body:
        hosts = body.get("allowed_webhook_hosts")
        if not isinstance(hosts, list):
            raise HeadroomError("'allowed_webhook_hosts' must be a list of URLs")
        for h in hosts:
            try:
                validate_admin_url(str(h), allow_empty=False)
            except ValueError as exc:
                raise HeadroomError(f"Invalid allowed_webhook_hosts entry: {exc}") from exc
    if "default_complete_url" in body:
        try:
            validate_admin_url(str(body.get("default_complete_url") or ""), allow_empty=True)
        except ValueError as exc:
            raise HeadroomError(f"Invalid default_complete_url: {exc}") from exc


def register_admin_v030_routes(
    app: web.Application,
    *,
    config: Config,
    pstore: PlatformStore,
    controller: FleetController,
    calls: CallOrchestrator,
    recordings: RecordingStore,
    runtime_state: dict[str, Any],
    policy_manager: RuntimePolicyManager | None,
    require_admin: Callable[[web.Request, Config], None],
    require_app: Callable[[web.Request, PlatformStore], Awaitable[dict[str, Any]]],
    json_body: Callable[..., Awaitable[dict[str, Any]]],
) -> None:
    """Attach v0.3.0 full control admin endpoints and app-facing read-only effective policy."""

    # ---------------- App-Facing Read-Only Effective Policy ----------------

    async def get_effective_policy(request: web.Request) -> web.Response:
        await require_app(request, pstore)
        now = utc_now()
        allow_list = await asyncio.to_thread(pstore.list_test_allowlist, active_only=True, now=now)
        if policy_manager is None:
            return web.json_response(
                {
                    "timezone": config.schedule.tz.key,
                    "state": controller.current_policy_state(now).to_dict(),
                    "active_test_allowlist_count": len(allow_list),
                }
            )
        return web.json_response(policy_manager.effective_policy_dict(now, test_allowlist_count=len(allow_list)))

    # ---------------- Policy Export / Import & Governance ----------------

    async def admin_export_policy(request: web.Request) -> web.Response:
        require_admin(request, config)
        now = utc_now()
        slot_start, slot_count = await asyncio.to_thread(current_slot_range, config, pstore)
        payload = {
            "version": "0.3.0",
            "exported_at": now.isoformat(),
            "policy": policy_manager.current.to_dict() if policy_manager is not None else None,
            "routing_slot_range": {"start": slot_start, "count": slot_count},
            "node_overrides": await asyncio.to_thread(pstore.list_node_overrides),
        }
        return web.json_response(payload)

    async def admin_import_policy(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        if policy_manager is None:
            return web.json_response({"error": "policy_manager_unavailable"}, status=503)
        body = await json_body(request, required=True)
        # Guard 4: validate strictly through validate_policy_payload via policy_manager.update();
        # never accept raw KV keys or secrets.
        policy_in = body.get("policy") if isinstance(body.get("policy"), dict) else body
        if not isinstance(policy_in, dict):
            raise HeadroomError("Import payload must contain a 'policy' object")
        before = policy_manager.current.to_dict()
        now = utc_now()
        snap = await asyncio.to_thread(controller.store.fleet_snapshot, tuple(n.id for n in config.nodes), 0, now)
        try:
            updated, pstate = await asyncio.to_thread(
                policy_manager.update, policy_in, total_capacity=snap.total_capacity, now=now
            )
        except ValueError as exc:
            return web.json_response({"error": "validation_error", "detail": str(exc)}, status=400)
        controller.request_urgent_wake()
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="policy.import",
            target_type="policy",
            target_id="runtime_policy",
            before=before,
            after=updated.to_dict(),
            note=str(body.get("note") or "Imported runtime policy"),
        )
        return web.json_response({"ok": True, "policy": updated.to_dict(), "policy_state": pstate.to_dict()})

    async def admin_set_safe_lock(request: web.Request) -> web.Response:
        require_admin(request, config)
        if policy_manager is None:
            return web.json_response({"error": "policy_manager_unavailable"}, status=503)
        body = await json_body(request, required=True)
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            raise HeadroomError("'enabled' must be a boolean")
        before = policy_manager.current.governance.to_dict()
        merged = policy_manager.current.to_dict()
        merged["governance"] = {**before, "read_only_safe_lock": enabled}
        updated, pstate = await asyncio.to_thread(policy_manager.update, merged, now=utc_now())
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="governance.safe_lock",
            target_type="governance",
            target_id="read_only_safe_lock",
            before={"enabled": before["read_only_safe_lock"]},
            after={"enabled": enabled},
            note=str(body.get("note") or ""),
        )
        return web.json_response({"ok": True, "policy": updated.to_dict(), "policy_state": pstate.to_dict()})

    async def admin_diagnostics(request: web.Request) -> web.Response:
        require_admin(request, config)
        slot_start, slot_count = await asyncio.to_thread(current_slot_range, config, pstore)
        try:
            db_bytes = os.path.getsize(config.store.sqlite_path) if config.store.sqlite_path != ":memory:" else 0
        except OSError:
            db_bytes = 0
        return web.json_response(
            {
                "uptime_seconds": int(max(0.0, time.monotonic() - _STARTED_AT_MONO)),
                "pid": os.getpid(),
                "config_read_only": True,
                "store_backend": config.store.backend,
                "db_bytes": db_bytes,
                "routing_slot_range": {"start": slot_start, "count": slot_count},
                "running": bool(runtime_state.get("running", False)),
                "is_leader": bool(runtime_state.get("is_leader", False)),
                "auth_required": bool(config.server.auth.require_auth),
                "safe_lock": bool(policy_manager.current.governance.read_only_safe_lock) if policy_manager else False,
            }
        )

    # ---------------- Audit Log ----------------

    async def admin_list_audit(request: web.Request) -> web.Response:
        require_admin(request, config)
        try:
            limit = int(request.query.get("limit", "50"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            limit, offset = 50, 0
        res = await asyncio.to_thread(
            pstore.list_audit_log,
            limit=limit,
            offset=offset,
            action=request.query.get("action") or None,
            target_type=request.query.get("target_type") or None,
            actor=request.query.get("actor") or None,
            search=request.query.get("search") or None,
        )
        return web.json_response(res)

    # ---------------- Node Overrides & LiveKit Trunk Inspector ----------------

    async def admin_put_node_overrides(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        node_id = request.match_info["node_id"]
        if config.node(node_id) is None:
            return web.json_response({"error": "not_found", "detail": f"Unknown node {node_id!r}"}, status=404)
        body = await json_body(request, required=True)
        before = await asyncio.to_thread(pstore.get_node_override, node_id)
        updated = await asyncio.to_thread(pstore.upsert_node_override, node_id, body, now=utc_now())
        if "cordoned" in body:
            await controller.set_admin_drain(node_id, bool(body["cordoned"]), utc_now())
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="node.override",
            target_type="node",
            target_id=node_id,
            before=before,
            after=updated,
            note=str(body.get("manual_capacity_note") or ""),
        )
        return web.json_response({"ok": True, "override": updated})

    async def admin_node_trunks(request: web.Request) -> web.Response:
        require_admin(request, config)
        node_id = request.match_info["node_id"]
        ncfg = config.node(node_id)
        if ncfg is None:
            return web.json_response({"error": "not_found", "detail": f"Unknown node {node_id!r}"}, status=404)
        try:
            data = await controller.nodes.list_trunks(ncfg)
            return web.json_response({"ok": True, "node_id": node_id, **data})
        except Exception as exc:
            return web.json_response({"ok": False, "error": "node_unreachable", "detail": str(exc)}, status=502)

    # ---------------- Global DNC ----------------

    async def admin_list_dnc(request: web.Request) -> web.Response:
        require_admin(request, config)
        return web.json_response({"items": await asyncio.to_thread(pstore.list_dnc_global)})

    async def admin_upsert_dnc(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        body = await json_body(request, required=True)
        try:
            e164 = normalize_e164(str(body.get("e164") or ""))
        except ValueError as exc:
            raise HeadroomError(str(exc)) from exc
        exp_raw = body.get("expires_at")
        exp_iso: str | None = None
        if exp_raw not in (None, ""):
            parsed = parse_iso(str(exp_raw))
            if parsed is None:
                raise HeadroomError("'expires_at' must be valid ISO-8601 or null")
            exp_iso = parsed.isoformat()
        actor = actor_from_request(request)
        row = await asyncio.to_thread(
            pstore.upsert_dnc_global,
            e164=e164,
            reason=str(body.get("reason") or ""),
            added_by=actor,
            expires_at=exp_iso,
            now=utc_now(),
        )
        await record_audit(
            pstore, actor=actor, action="dnc.upsert", target_type="dnc", target_id=e164, after=row
        )
        return web.json_response({"ok": True, "item": row}, status=201)

    async def admin_delete_dnc(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        e164 = normalize_e164(request.match_info["e164"])
        deleted = await asyncio.to_thread(pstore.delete_dnc_global, e164)
        if not deleted:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore, actor=actor_from_request(request), action="dnc.delete", target_type="dnc", target_id=e164
        )
        return web.json_response({"ok": True, "e164": e164})

    # ---------------- Off-Hours Test-Number Bypass Allowlist ----------------

    async def admin_list_allowlist(request: web.Request) -> web.Response:
        require_admin(request, config)
        return web.json_response({"items": await asyncio.to_thread(pstore.list_test_allowlist)})

    async def admin_upsert_allowlist(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        body = await json_body(request, required=True)
        try:
            e164 = normalize_e164(str(body.get("e164") or ""))
        except ValueError as exc:
            raise HeadroomError(str(exc)) from exc
        now = utc_now()
        exp_raw = body.get("expires_at")
        if exp_raw:
            parsed = parse_iso(str(exp_raw))
            if parsed is None or parsed <= now:
                raise HeadroomError("'expires_at' must be a future ISO-8601 timestamp")
            exp_iso = parsed.isoformat()
        else:
            ttl_min = int(body.get("ttl_minutes") or 60)
            ttl_min = max(5, min(1440, ttl_min))
            exp_iso = (now + timedelta(minutes=ttl_min)).isoformat()
        app_id = str(body.get("app_id") or "").strip().lower() or None
        if app_id and await asyncio.to_thread(pstore.get_app, app_id) is None:
            raise HeadroomError(f"Unknown app_id {app_id!r}")
        actor = actor_from_request(request)
        row = await asyncio.to_thread(
            pstore.upsert_test_allowlist,
            e164=e164,
            label=str(body.get("label") or "QA test number"),
            app_id=app_id,
            max_calls_per_hour=int(body.get("max_calls_per_hour") or 5),
            expires_at=exp_iso,
            added_by=actor,
            now=now,
        )
        await record_audit(
            pstore,
            actor=actor,
            action="test_allowlist.upsert",
            target_type="test_allowlist",
            target_id=e164,
            after=row,
            note="Off-hours outbound test allowlist entry",
        )
        return web.json_response({"ok": True, "item": row}, status=201)

    async def admin_delete_allowlist(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        e164 = normalize_e164(request.match_info["e164"])
        deleted = await asyncio.to_thread(pstore.delete_test_allowlist, e164)
        if not deleted:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="test_allowlist.delete",
            target_type="test_allowlist",
            target_id=e164,
        )
        return web.json_response({"ok": True, "e164": e164})

    # ---------------- Apps Edit / Activate / Rotate Secrets ----------------

    async def admin_update_app(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        app_id = request.match_info["app_id"].strip().lower()
        existing = await asyncio.to_thread(pstore.get_app, app_id)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        body = await json_body(request, required=True)
        _validate_app_urls_payload(body)
        if "allowed_directions" in body and str(body["allowed_directions"]).lower() not in _ALLOWED_DIRS:
            raise HeadroomError("'allowed_directions' must be 'inbound', 'outbound', or 'both'")
        if "budget_mode" in body and str(body["budget_mode"]).lower() not in _ALLOWED_BUDGET_MODES:
            raise HeadroomError("'budget_mode' must be 'warn' or 'block'")
        before = {k: v for k, v in existing.items() if k not in ("api_key_hash", "webhook_secret")}
        updated = await asyncio.to_thread(pstore.update_app, app_id, body, now=utc_now())
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="app.update",
            target_type="app",
            target_id=app_id,
            before=before,
            after=updated,
        )
        return web.json_response({"ok": True, "app": updated})

    async def admin_activate_app(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        app_id = request.match_info["app_id"].strip().lower()
        row = await asyncio.to_thread(pstore.set_app_active, app_id, True, now=utc_now())
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="app.activate",
            target_type="app",
            target_id=app_id,
            after={"active": True},
        )
        return web.json_response({"ok": True, "app": row})

    async def admin_rotate_app_key(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        app_id = request.match_info["app_id"].strip().lower()
        api_key, prefix, key_hash, _ = generate_app_credentials(app_id)
        row = await asyncio.to_thread(
            pstore.rotate_app_key, app_id, api_key_prefix=prefix, api_key_hash=key_hash, now=utc_now()
        )
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="app.rotate_key",
            target_type="app",
            target_id=app_id,
            after={"api_key_prefix": prefix},
        )
        return web.json_response({"ok": True, "app": row, "api_key": api_key})

    async def admin_rotate_webhook_secret(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        app_id = request.match_info["app_id"].strip().lower()
        _, _, _, wh_secret = generate_app_credentials(app_id)
        row = await asyncio.to_thread(
            pstore.rotate_app_webhook_secret, app_id, webhook_secret=wh_secret, now=utc_now()
        )
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="app.rotate_webhook_secret",
            target_type="app",
            target_id=app_id,
            after={"webhook_secret": "[ROTATED]"},
        )
        return web.json_response({"ok": True, "app": row, "webhook_secret": wh_secret})

    # ---------------- DIDs Edit / Daily Reset & Routing Slots ----------------

    async def admin_update_number(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        e164 = normalize_e164(request.match_info["e164"])
        existing = await asyncio.to_thread(pstore.get_number, e164)
        if existing is None:
            return web.json_response({"error": "not_found"}, status=404)
        body = await json_body(request, required=True)
        ctx_url = str(body.get("context_webhook_url", existing.get("context_webhook_url") or "") or "").strip()
        try:
            validate_admin_url(ctx_url, allow_empty=True)
        except ValueError as exc:
            raise HeadroomError(f"Invalid context_webhook_url: {exc}") from exc
        app_id = str(body.get("app_id", existing["app_id"])).strip().lower()
        if await asyncio.to_thread(pstore.get_app, app_id) is None:
            raise HeadroomError(f"Unknown app_id {app_id!r}")
        direction = str(body.get("direction", existing["direction"])).strip().lower()
        if direction not in _ALLOWED_DIRS:
            raise HeadroomError("'direction' must be 'inbound', 'outbound', or 'both'")
        updated = await asyncio.to_thread(
            pstore.upsert_number,
            e164=e164,
            app_id=app_id,
            label=str(body.get("label", existing.get("label") or "")),
            direction=direction,
            daily_limit=max(1, int(body.get("daily_limit", existing.get("daily_limit") or 250))),
            context_webhook_url=ctx_url,
            vobiz_app_id=str(body.get("vobiz_app_id", existing.get("vobiz_app_id") or "")),
            active=bool(body.get("active", existing.get("active", True))),
            now=utc_now(),
        )
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="number.update",
            target_type="number",
            target_id=e164,
            before=existing,
            after=updated,
        )
        return web.json_response({"ok": True, "number": updated})

    async def admin_reset_number_daily(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        e164 = normalize_e164(request.match_info["e164"])
        if await asyncio.to_thread(pstore.get_number, e164) is None:
            return web.json_response({"error": "not_found"}, status=404)
        body = await json_body(request, required=False)
        actor = actor_from_request(request)
        res = await asyncio.to_thread(
            pstore.reset_number_daily_count, e164, actor=actor, reason=str(body.get("reason") or ""), now=utc_now()
        )
        await record_audit(
            pstore,
            actor=actor,
            action="number.reset_daily",
            target_type="number",
            target_id=e164,
            after=res,
            note=str(body.get("reason") or ""),
        )
        return web.json_response({"ok": True, **res})

    async def admin_release_slot(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        slot = request.match_info["slot"].strip()
        updated = await asyncio.to_thread(pstore.release_routing_slot, slot, utc_now())
        if updated is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore, actor=actor_from_request(request), action="routing_slot.release", target_type="slot", target_id=slot, after=updated
        )
        return web.json_response({"ok": True, "slot": updated})

    async def admin_resize_slots(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        body = await json_body(request, required=True)
        try:
            start = int(body.get("start") or 0)
            count = int(body.get("count") or 0)
        except (TypeError, ValueError) as exc:
            raise HeadroomError("'start' and 'count' must be integers") from exc
        if start < 1000 or start > 999999 or count < 1 or count > 500:
            raise HeadroomError("'start' must be 1000..999999 and 'count' must be 1..500")
        try:
            _, added, removed = await asyncio.to_thread(
                pstore.resize_routing_slots, start=start, count=count, now=utc_now()
            )
        except ValueError as exc:
            # Guard 3: refuse shrinking any reserved/claimed slot with 409.
            return web.json_response({"error": "slot_in_use", "detail": str(exc)}, status=409)
        sync_results = await sync_trunks_across_nodes(config, pstore, controller)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="routing_slot.resize",
            target_type="slot_pool",
            target_id=f"{start}+{count}",
            after={"start": start, "count": count, "added": len(added), "removed": len(removed), "trunk_sync": sync_results},
        )
        return web.json_response(
            {"ok": True, "start": start, "count": count, "added": added, "removed": removed, "trunk_sync": sync_results}
        )

    # ---------------- Calls Search, CSV Export, Signed Recording, Hangup vs Force-Fail ----------------

    async def admin_list_calls(request: web.Request) -> web.StreamResponse:
        require_admin(request, config)
        fmt = str(request.query.get("format") or "json").strip().lower()
        try:
            limit = int(request.query.get("limit", "200" if fmt == "csv" else "50"))
            offset = int(request.query.get("offset", "0"))
        except ValueError:
            limit, offset = 50, 0
        res = await asyncio.to_thread(
            pstore.query_calls,
            limit=limit,
            offset=offset,
            app_id=request.query.get("app_id") or None,
            tenant_id=request.query.get("tenant_id") or None,
            direction=request.query.get("direction") or None,
            status=request.query.get("status") or None,
            outcome=request.query.get("outcome") or None,
            date_from=request.query.get("date_from") or None,
            date_to=request.query.get("date_to") or None,
            search=request.query.get("search") or None,
        )
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                ["call_id", "app_id", "tenant_id", "direction", "status", "from_number", "to_number", "outcome", "duration_seconds", "avg_latency_ms", "cost_inr", "language", "created_at"]
            )
            for item in res["items"]:
                cost = (item.get("usage") or {}).get("estimated_cost_inr", 0.0)
                writer.writerow(
                    [
                        item["call_id"], item["app_id"], item["tenant_id"], item["direction"],
                        item["status"], item["from_number"], item["to_number"], item["outcome"],
                        item["duration_seconds"], item["avg_latency_ms"] or "", cost,
                        item["language"], item["created_at"],
                    ]
                )
            return web.Response(
                text=buf.getvalue(),
                content_type="text/csv",
                headers={"Content-Disposition": 'attachment; filename="headroom-calls.csv"'},
            )
        return web.json_response(res)

    async def admin_recording_url(request: web.Request) -> web.Response:
        # Guard 1: short-lived HMAC-signed URL so HTML5 <audio> seeks cleanly even with in-memory token auth.
        require_admin(request, config)
        call_id = request.match_info["call_id"]
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)
        if not rec.get("recording_ref"):
            return web.json_response({"error": "recording_not_found"}, status=404)
        exp = int(time.time()) + 600
        sig = sign_admin_recording_token(_admin_signing_secret(config), call_id, exp)
        return web.json_response(
            {
                "url": f"/api/v1/admin/calls/{call_id}/recording?exp={exp}&sig={sig}",
                "expires_at_epoch": exp,
            }
        )

    async def admin_get_recording(request: web.Request) -> web.StreamResponse:
        call_id = request.match_info["call_id"]
        exp_raw = request.query.get("exp", "")
        sig = request.query.get("sig", "")
        if exp_raw and sig:
            if not verify_admin_recording_token(_admin_signing_secret(config), call_id, exp_raw, sig):
                return web.json_response({"error": "forbidden"}, status=403)
        else:
            require_admin(request, config)
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)
        ref = str(rec.get("recording_ref") or "")
        if ref.startswith(("http://", "https://")):
            raise web.HTTPFound(location=ref)
        local_path = await asyncio.to_thread(recordings.local_file_path, rec["app_id"], call_id)
        if local_path is None:
            return web.json_response({"error": "recording_not_found"}, status=404)
        return web.FileResponse(
            path=local_path,
            headers={"Accept-Ranges": "bytes", "Content-Type": "audio/ogg"},
        )

    async def admin_hangup_call(request: web.Request) -> web.Response:
        # Guard 2: clean hangup deletes LiveKit room ONLY (allowed even under safe lock!).
        require_admin(request, config)
        call_id = request.match_info["call_id"]
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)
        if rec["status"] in TERMINAL_CALL_STATUSES:
            return web.json_response({"ok": True, "already_terminal": True, "status": rec["status"]})
        node_cfg = config.node(str(rec.get("node_id") or ""))
        if node_cfg is None:
            return web.json_response({"ok": False, "error": "node_unavailable"}, status=503)
        try:
            res = await controller.nodes.hangup_call(node_cfg, call_id, room_name=str(rec.get("room_name") or ""))
        except Exception as exc:
            return web.json_response({"ok": False, "error": "hangup_failed", "detail": str(exc)}, status=502)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="call.hangup",
            target_type="call",
            target_id=call_id,
            after={"node_id": node_cfg.id, "room_name": rec.get("room_name")},
            note="Clean room delete requested; worker finalizes call",
        )
        return web.json_response({"ok": True, **res})

    async def admin_force_fail_call(request: web.Request) -> web.Response:
        # Guard 2: emergency path for dead/wedged workers — marks failed, frees lease/slot, enqueues webhook.
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        call_id = request.match_info["call_id"]
        body = await json_body(request, required=False)
        reason = str(body.get("reason") or "force_failed_by_admin")[:240]
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)
        updated, already_done = await calls.complete_call(
            call_id,
            status="failed",
            outcome="FAILED",
            failure_reason=reason,
            duration_seconds=0,
            language=str(rec.get("language") or "English"),
            extracted_data={},
            turns=[],
            usage={},
            latency={},
            recording_ref=None,
        )
        if rec.get("routing_slot"):
            await asyncio.to_thread(pstore.release_routing_slot, str(rec["routing_slot"]), utc_now())
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="call.force_fail",
            target_type="call",
            target_id=call_id,
            before={"status": rec["status"], "lease_id": rec.get("lease_id"), "routing_slot": rec.get("routing_slot")},
            after={"status": "failed", "already_completed": already_done},
            note=reason,
        )
        return web.json_response({"ok": True, "call_id": call_id, "already_completed": already_done, "status": (updated or {}).get("status")})

    async def admin_transfer_call(request: web.Request) -> web.Response:
        require_admin(request, config)
        enforce_safe_lock(policy_manager)
        call_id = request.match_info["call_id"]
        body = await json_body(request, required=True)
        dest = normalize_e164(str(body.get("destination") or ""))
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)
        node_cfg = config.node(str(rec.get("node_id") or ""))
        if node_cfg is None:
            return web.json_response({"error": "node_unavailable"}, status=503)
        res = await controller.nodes.transfer_call(node_cfg, call_id, dest)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="call.transfer",
            target_type="call",
            target_id=call_id,
            after={"destination": dest},
        )
        return web.json_response({"ok": True, **res})

    app.router.add_get("/v1/policy/effective", get_effective_policy)
    app.router.add_get("/v1/admin/policy/export", admin_export_policy)
    app.router.add_post("/v1/admin/policy/import", admin_import_policy)
    app.router.add_post("/v1/admin/governance/safe-lock", admin_set_safe_lock)
    app.router.add_get("/v1/admin/diagnostics", admin_diagnostics)
    app.router.add_get("/v1/admin/audit", admin_list_audit)

    app.router.add_put("/v1/admin/nodes/{node_id}/overrides", admin_put_node_overrides)
    app.router.add_get("/v1/admin/nodes/{node_id}/trunks", admin_node_trunks)

    app.router.add_get("/v1/admin/dnc-global", admin_list_dnc)
    app.router.add_post("/v1/admin/dnc-global", admin_upsert_dnc)
    app.router.add_delete("/v1/admin/dnc-global/{e164}", admin_delete_dnc)

    app.router.add_get("/v1/admin/test-allowlist", admin_list_allowlist)
    app.router.add_post("/v1/admin/test-allowlist", admin_upsert_allowlist)
    app.router.add_delete("/v1/admin/test-allowlist/{e164}", admin_delete_allowlist)

    app.router.add_put("/v1/admin/apps/{app_id}", admin_update_app)
    app.router.add_post("/v1/admin/apps/{app_id}/activate", admin_activate_app)
    app.router.add_post("/v1/admin/apps/{app_id}/rotate-key", admin_rotate_app_key)
    app.router.add_post("/v1/admin/apps/{app_id}/rotate-webhook-secret", admin_rotate_webhook_secret)

    app.router.add_put("/v1/admin/numbers/{e164}", admin_update_number)
    app.router.add_post("/v1/admin/numbers/{e164}/reset-daily", admin_reset_number_daily)
    app.router.add_post("/v1/admin/routing-slots/{slot}/release", admin_release_slot)
    app.router.add_post("/v1/admin/routing-slots/resize", admin_resize_slots)

    app.router.add_get("/v1/admin/calls", admin_list_calls)
    app.router.add_post("/v1/admin/calls/{call_id}/recording-url", admin_recording_url)
    app.router.add_get("/v1/admin/calls/{call_id}/recording", admin_get_recording)
    app.router.add_post("/v1/admin/calls/{call_id}/hangup", admin_hangup_call)
    app.router.add_post("/v1/admin/calls/{call_id}/force-fail", admin_force_fail_call)
    app.router.add_post("/v1/admin/calls/{call_id}/transfer", admin_transfer_call)
