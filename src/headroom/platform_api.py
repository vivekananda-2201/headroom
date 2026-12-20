"""Unified Voice & AI REST API, Vobiz webhooks, admin CRUD, and VPC-only worker routes."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from typing import Any

from aiohttp import web

from .admin_api import (
    _validate_app_urls_payload,
    current_slot_range,
    enforce_safe_lock,
    register_admin_v030_routes,
    sync_trunks_across_nodes,
)
from .ai import AiService
from .audit import actor_from_request, record_audit
from .calls import CallOrchestrator
from .config import Config
from .controller import FleetController
from .leases import HeadroomError, utc_now
from .log_stream import LogRingBufferHandler
from .platform_store import PlatformStore
from .policy import RuntimePolicyManager
from .recordings import RecordingStore
from .security import generate_app_credentials, ist_date_str, normalize_e164, validate_admin_url, verify_recording_token
from .telephony_vobiz import verify_vobiz_token
from .usage import summarize_usage_rows
from .webhooks import WebhookDispatcher


def _bearer(request: web.Request) -> str | None:
    raw = request.headers.get("Authorization", "")
    parts = raw.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def _require_admin_token(request: web.Request, config: Config) -> None:
    if not config.server.auth.require_auth:
        return
    token = _bearer(request)
    admin_env = config.server.auth.admin_token_env
    expected = os.getenv(admin_env, "").strip() if admin_env else ""
    if not token or not expected or not hmac.compare_digest(token, expected):
        raise web.HTTPForbidden(
            text=json.dumps({"error": "forbidden", "detail": "Admin token required"}),
            content_type="application/json",
        )


def _require_worker_token(request: web.Request, config: Config) -> None:
    token = _bearer(request)
    expected = os.getenv(config.platform.worker_token_env, "").strip()
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "unauthorized", "detail": "Valid worker token required"}),
            content_type="application/json",
        )


async def _require_app(request: web.Request, pstore: PlatformStore) -> dict[str, Any]:
    token = _bearer(request)
    if not token:
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "unauthorized", "detail": "Missing app Bearer API key"}),
            content_type="application/json",
        )
    app = await asyncio.to_thread(pstore.authenticate_app_key, token)
    if app is None:
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "unauthorized", "detail": "Invalid or inactive app API key"}),
            content_type="application/json",
        )
    return app


async def _json_body(request: web.Request, *, required: bool = True) -> dict[str, Any]:
    raw = await request.read()
    if not raw:
        if required:
            raise HeadroomError("Request JSON body is required")
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HeadroomError(f"Invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise HeadroomError("JSON body must be an object")
    return parsed


def register_platform_routes(
    app: web.Application,
    *,
    config: Config,
    pstore: PlatformStore,
    controller: FleetController,
    calls: CallOrchestrator,
    webhooks: WebhookDispatcher,
    recordings: RecordingStore,
    ai_service: AiService,
    runtime_state: dict[str, Any],
    policy_manager: RuntimePolicyManager | None = None,
    log_handler: LogRingBufferHandler | None = None,
) -> None:
    """Attach unified Voice & AI platform endpoints alongside existing legacy Headroom routes."""

    async def v1_health(_request: web.Request) -> web.Response:
        ok = bool(runtime_state.get("running", False) and runtime_state.get("is_leader", False))
        return web.json_response(
            {
                "ok": ok,
                "status": "ok" if ok else "starting",
                "ready_nodes": int(runtime_state.get("ready_nodes", 0)),
                "in_service": bool(runtime_state.get("in_service", False)),
            },
            status=200 if ok else 503,
        )

    # ---------------- App-Facing Calls, AI & Usage ----------------

    async def outbound_call(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        body = await _json_body(request, required=True)
        payload, code = await calls.initiate_outbound(caller_app, body)
        return web.json_response(payload, status=code)

    async def get_call(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        call_id = request.match_info["call_id"]
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None or rec["app_id"] != caller_app["app_id"]:
            return web.json_response({"error": "not_found", "detail": "Call not found"}, status=404)
        usage = await asyncio.to_thread(pstore.get_usage_for_call, call_id)
        return web.json_response(
            {
                "call_id": rec["call_id"],
                "external_call_id": rec["external_call_id"],
                "app_id": rec["app_id"],
                "tenant_id": rec["tenant_id"],
                "direction": rec["direction"],
                "status": rec["status"],
                "from_number": rec["from_number"],
                "to_number": rec["to_number"],
                "ist_date": rec["ist_date"],
                "language": rec["language"],
                "outcome": rec["outcome"],
                "failure_reason": rec["failure_reason"],
                "duration_seconds": rec["duration_seconds"],
                "extracted_data": rec["extracted_data"],
                "turns": rec["turns"],
                "avg_latency_ms": rec["avg_latency_ms"],
                "interrupted_turns": rec["interrupted_turns"],
                "false_interrupts": rec["false_interrupts"],
                "recording_url": recordings.signed_url(caller_app["webhook_secret"], call_id, rec["recording_ref"]),
                "usage": usage,
                "metadata": rec["metadata"],
            }
        )

    async def get_recording(request: web.Request) -> web.StreamResponse:
        call_id = request.match_info["call_id"]
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None:
            return web.json_response({"error": "not_found"}, status=404)

        exp_raw = request.query.get("exp", "")
        sig = request.query.get("sig", "")
        if exp_raw and sig:
            owner = await asyncio.to_thread(pstore.get_app, rec["app_id"])
            if owner is None or not verify_recording_token(owner["webhook_secret"], call_id, exp_raw, sig):
                return web.json_response({"error": "forbidden"}, status=403)
        else:
            caller_app = await _require_app(request, pstore)
            if caller_app["app_id"] != rec["app_id"]:
                return web.json_response({"error": "forbidden"}, status=403)

        ref = str(rec.get("recording_ref") or "")
        if ref.startswith(("http://", "https://")):
            raise web.HTTPFound(location=ref)
        local_path = await asyncio.to_thread(recordings.local_file_path, rec["app_id"], call_id)
        if local_path is None:
            return web.json_response({"error": "recording_not_found"}, status=404)
        return web.FileResponse(
            path=local_path,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Type": "audio/ogg",
            },
        )

    async def transfer_call(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        call_id = request.match_info["call_id"]
        body = await _json_body(request, required=False)
        rec = await asyncio.to_thread(pstore.get_call, call_id)
        if rec is None or rec["app_id"] != caller_app["app_id"]:
            return web.json_response({"error": "not_found", "detail": "Call not found"}, status=404)
        dest = str(body.get("destination") or (rec["blueprint"].get("tools") or {}).get("transfer_number") or "").strip()
        if not dest:
            return web.json_response({"ok": False, "error": "No transfer destination configured"}, status=400)
        node_cfg = config.node(str(rec.get("node_id") or ""))
        if node_cfg is None:
            return web.json_response({"ok": False, "error": "Voice node unavailable"}, status=503)
        res = await controller.nodes.transfer_call(node_cfg, call_id, dest)
        return web.json_response(res)

    async def ai_studio_copilot(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        body = await _json_body(request, required=True)
        tenant_id = str(body.get("tenant_id") or "default").strip()
        try:
            result = await ai_service.studio_copilot(app_id=caller_app["app_id"], tenant_id=tenant_id, body=body)
        except Exception as exc:
            return web.json_response({"error": "ai_error", "detail": str(exc)}, status=502)
        return web.json_response(result)

    async def ai_analyze_call(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        body = await _json_body(request, required=True)
        tenant_id = str(body.get("tenant_id") or "default").strip()
        try:
            result = await ai_service.analyze_call(app_id=caller_app["app_id"], tenant_id=tenant_id, body=body)
        except Exception as exc:
            return web.json_response({"error": "ai_error", "detail": str(exc)}, status=502)
        return web.json_response(result)

    async def usage_summary(request: web.Request) -> web.Response:
        caller_app = await _require_app(request, pstore)
        tenant_id = request.query.get("tenant_id") or None
        date_from = request.query.get("from") or None
        date_to = request.query.get("to") or None
        rows = await asyncio.to_thread(
            pstore.usage_summary,
            app_id=caller_app["app_id"],
            tenant_id=tenant_id,
            date_from=date_from,
            date_to=date_to,
        )
        return web.json_response(summarize_usage_rows(rows))

    # ---------------- Vobiz Telephony Webhooks ----------------

    async def _read_vobiz_params(request: web.Request) -> dict[str, Any]:
        params: dict[str, Any] = dict(request.query)
        if request.method == "POST":
            ctype = request.content_type or ""
            if "json" in ctype:
                try:
                    params.update(await _json_body(request, required=False))
                except HeadroomError:
                    pass
            else:
                post = await request.post()
                for k, v in post.items():
                    params[k] = str(v)
        return params

    async def vobiz_inbound(request: web.Request) -> web.Response:
        expected_tok = os.getenv(config.telephony.vobiz_webhook_token_env, "").strip()
        provided_tok = request.query.get("token") or request.headers.get("X-Vobiz-Token")
        if not verify_vobiz_token(expected_tok, provided_tok):
            return web.Response(text="Forbidden", status=403)
        params = await _read_vobiz_params(request)
        xml_body = await calls.handle_inbound_vobiz(params)
        return web.Response(text=xml_body, content_type="application/xml")

    async def vobiz_status(request: web.Request) -> web.Response:
        expected_tok = os.getenv(config.telephony.vobiz_webhook_token_env, "").strip()
        provided_tok = request.query.get("token") or request.headers.get("X-Vobiz-Token")
        if not verify_vobiz_token(expected_tok, provided_tok):
            return web.Response(text="Forbidden", status=403)
        params = await _read_vobiz_params(request)
        await calls.handle_vobiz_status(params)
        return web.json_response({"ok": True})

    # ---------------- VPC-Only Worker Control Plane ----------------

    async def worker_claim(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        body = await _json_body(request, required=True)
        claimed = await calls.claim_worker_call(
            call_id=body.get("call_id"),
            routing_slot=body.get("routing_slot"),
            room_name=str(body.get("room_name") or ""),
        )
        if claimed is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        return web.json_response(claimed)

    async def worker_answered(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        call_id = request.match_info["call_id"]
        body = await _json_body(request, required=False)
        rec = await asyncio.to_thread(pstore.mark_call_answered, call_id, room_name=str(body.get("room_name") or ""), now=utc_now())
        if rec is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        return web.json_response({"ok": True, "call_id": call_id, "status": rec["status"]})

    async def worker_tool_proxy(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        call_id = request.match_info["call_id"]
        body = await _json_body(request, required=True)
        tool_name = str(body.get("tool_name") or "").strip()
        call = await asyncio.to_thread(pstore.get_call, call_id)
        if call is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        owner = await asyncio.to_thread(pstore.get_app, call["app_id"])
        if owner is None:
            return web.json_response({"error": "app_not_found"}, status=404)

        tool_def = next((t for t in call["tool_webhooks"] if str(t.get("name")) == tool_name), None)
        if tool_def is None:
            return web.json_response({"ok": False, "error": f"Unknown tool {tool_name!r}"}, status=404)

        url_tmpl = str(tool_def.get("url") or "")
        target_url = url_tmpl.replace("{call_id}", call_id).replace("{external_call_id}", call["external_call_id"])
        try:
            result = await webhooks.execute_tool_webhook(
                url=target_url,
                allowed_origins=list(owner["allowed_webhook_hosts"]),
                webhook_secret=str(owner["webhook_secret"]),
                payload={
                    "call_id": call_id,
                    "external_call_id": call["external_call_id"],
                    "app_id": call["app_id"],
                    "tenant_id": call["tenant_id"],
                    "tool_name": tool_name,
                    "args": dict(body.get("args") or {}),
                    "variables": call["variables"],
                    "state": dict(body.get("state") or {}),
                },
                timeout_ms=int(tool_def.get("timeout_ms") or 4000),
            )
            extracted = result.get("extracted_fields")
            if isinstance(extracted, dict) and extracted:
                await asyncio.to_thread(pstore.update_call_extracted_data, call_id, extracted, utc_now())
            return web.json_response(result)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=502)

    async def worker_transfer(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        call_id = request.match_info["call_id"]
        body = await _json_body(request, required=False)
        call = await asyncio.to_thread(pstore.get_call, call_id)
        if call is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        dest = str(body.get("destination") or (call["blueprint"].get("tools") or {}).get("transfer_number") or "").strip()
        if not dest:
            return web.json_response({"ok": False, "error": "No transfer destination configured"}, status=400)
        node_cfg = config.node(str(call.get("node_id") or ""))
        if node_cfg is None:
            return web.json_response({"ok": False, "error": "Voice node unavailable"}, status=503)
        res = await controller.nodes.transfer_call(node_cfg, call_id, dest)
        return web.json_response(res)

    async def worker_recording(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        call_id = request.match_info["call_id"]
        call = await asyncio.to_thread(pstore.get_call, call_id)
        if call is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        data = await request.read()
        if not data:
            return web.json_response({"error": "empty_recording"}, status=400)
        try:
            ref = await recordings.save(call["app_id"], call_id, data)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        await asyncio.to_thread(pstore.set_call_recording, call_id, ref, utc_now())
        return web.json_response({"ok": True, "call_id": call_id, "recording_ref": ref, "bytes": len(data)})

    async def worker_complete(request: web.Request) -> web.Response:
        _require_worker_token(request, config)
        call_id = request.match_info["call_id"]
        body = await _json_body(request, required=True)
        updated, already_done = await calls.complete_call(
            call_id,
            status=str(body.get("status") or "completed"),
            outcome=str(body.get("outcome") or ""),
            failure_reason=str(body.get("failure_reason") or ""),
            duration_seconds=int(body.get("duration_seconds") or 0),
            language=str(body.get("language") or ""),
            extracted_data=dict(body.get("extracted_data") or {}),
            turns=list(body.get("turns") or []),
            usage=dict(body.get("usage") or {}),
            latency=dict(body.get("latency") or {}),
            recording_ref=body.get("recording_ref"),
        )
        if updated is None:
            return web.json_response({"error": "call_not_found"}, status=404)
        return web.json_response({"ok": True, "call_id": call_id, "already_completed": already_done})

    # ---------------- Admin CRUD (Loopback only, Nginx returns 403 publicly) ----------------

    async def admin_list_apps(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        return web.json_response({"apps": await asyncio.to_thread(pstore.list_apps)})

    async def admin_create_app(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        body = await _json_body(request, required=True)
        app_id = str(body.get("app_id") or "").strip().lower()
        name = str(body.get("name") or app_id).strip()
        if not app_id:
            raise HeadroomError("'app_id' is required")
        _validate_app_urls_payload(body)
        api_key, prefix, key_hash, wh_secret = generate_app_credentials(app_id)
        row = await asyncio.to_thread(
            pstore.upsert_app,
            app_id=app_id,
            name=name,
            api_key_prefix=prefix,
            api_key_hash=key_hash,
            webhook_secret=wh_secret,
            allowed_webhook_hosts=list(body.get("allowed_webhook_hosts") or []),
            default_complete_url=str(body.get("default_complete_url") or ""),
            rate_limit_cps=float(body.get("rate_limit_cps") or 1.0),
            max_concurrent_calls=int(body.get("max_concurrent_calls") or 3),
            trai_enforce=bool(body.get("trai_enforce", True)),
            active=bool(body.get("active", True)),
            now=utc_now(),
        )
        await record_audit(
            pstore, actor=actor_from_request(request), action="app.create", target_type="app", target_id=app_id, after=row
        )
        return web.json_response(
            {"app": row, "api_key": api_key, "webhook_secret": wh_secret},
            status=201,
        )

    async def admin_list_numbers(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        app_id = request.query.get("app_id") or None
        return web.json_response({"numbers": await asyncio.to_thread(pstore.list_numbers, app_id=app_id)})

    async def admin_upsert_number(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        body = await _json_body(request, required=True)
        e164 = normalize_e164(str(body.get("e164") or ""))
        app_id = str(body.get("app_id") or "").strip().lower()
        if not app_id or await asyncio.to_thread(pstore.get_app, app_id) is None:
            raise HeadroomError(f"Unknown app_id {app_id!r}")
        ctx_url = str(body.get("context_webhook_url") or "").strip()
        try:
            validate_admin_url(ctx_url, allow_empty=True)
        except ValueError as exc:
            raise HeadroomError(f"Invalid context_webhook_url: {exc}") from exc
        row = await asyncio.to_thread(
            pstore.upsert_number,
            e164=e164,
            app_id=app_id,
            label=str(body.get("label") or ""),
            direction=str(body.get("direction") or "both"),
            daily_limit=int(body.get("daily_limit") or 250),
            context_webhook_url=ctx_url,
            vobiz_app_id=str(body.get("vobiz_app_id") or ""),
            active=bool(body.get("active", True)),
            now=utc_now(),
        )
        await record_audit(
            pstore, actor=actor_from_request(request), action="number.upsert", target_type="number", target_id=e164, after=row
        )
        return web.json_response({"number": row}, status=201)

    async def admin_deactivate_app(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        app_id = request.match_info["app_id"].strip().lower()
        row = await asyncio.to_thread(pstore.set_app_active, app_id, False, now=utc_now())
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore, actor=actor_from_request(request), action="app.deactivate", target_type="app", target_id=app_id, after={"active": False}
        )
        return web.json_response({"ok": True, "app": row})

    async def admin_delete_number(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        e164 = normalize_e164(request.match_info["e164"])
        deleted = await asyncio.to_thread(pstore.delete_number, e164)
        if not deleted:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore, actor=actor_from_request(request), action="number.delete", target_type="number", target_id=e164
        )
        return web.json_response({"ok": True, "e164": e164})

    async def admin_list_slots(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        start, count = await asyncio.to_thread(current_slot_range, config, pstore)
        return web.json_response({"start": start, "count": count, "slots": await asyncio.to_thread(pstore.list_routing_slots)})

    async def admin_sync_trunks(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        body = await _json_body(request, required=False)
        only_node = str(body.get("node_id") or "").strip() or None
        results = await sync_trunks_across_nodes(config, pstore, controller, only_node_id=only_node)
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="trunks.sync",
            target_type="trunks",
            target_id=only_node or "all",
            after=results,
        )
        return web.json_response({"results": results})

    # ---------------- Control Center APIs (/v1/admin/*, loopback-only) ----------------

    async def admin_overview(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        now = utc_now()
        today_ist = ist_date_str(now)
        pstate = controller.current_policy_state(now)
        node_order = tuple(n.id for n in config.nodes)

        snap = await asyncio.to_thread(
            controller.store.fleet_snapshot, node_order, pstate.reserved_inbound_slots, now
        )
        node_records = {
            rec.node_id: rec for rec in await asyncio.to_thread(controller.store.list_nodes, node_order)
        }
        node_overrides = await asyncio.to_thread(pstore.list_node_overrides)
        nodes_out: list[dict[str, Any]] = []
        for row in snap.nodes:
            nid = str(row["id"])
            ncfg = config.node(nid)
            rec = node_records.get(nid)
            spec = ncfg.provider.settings if ncfg else {}
            cooldown_rem = 0
            if rec and rec.cooldown_until and rec.cooldown_until > now:
                cooldown_rem = int((rec.cooldown_until - now).total_seconds())
            nodes_out.append(
                {
                    **row,
                    "provider_type": ncfg.provider.type if ncfg else "static",
                    "instance": str(spec.get("instance") or ""),
                    "zone": str(spec.get("zone") or ""),
                    "machine_type": (rec.machine_type if rec else None) or "",
                    "idle_since": rec.idle_since.isoformat() if (rec and rec.idle_since) else None,
                    "cooldown_until": rec.cooldown_until.isoformat() if (rec and rec.cooldown_until) else None,
                    "cooldown_remaining_seconds": cooldown_rem,
                    "unified_node_port": ncfg.unified_node_port if ncfg else None,
                    "override": node_overrides.get(nid),
                    "telemetry": controller.latest_telemetry.get(nid),
                }
            )

        leases_raw = await asyncio.to_thread(
            controller.store.list_leases, state_filter="live", now=now
        )
        leases_out = [l.to_dict() for l in leases_raw]
        slots_out = await asyncio.to_thread(pstore.list_routing_slots)
        calls_out = await asyncio.to_thread(pstore.list_recent_calls, limit=50)
        apps_out = await asyncio.to_thread(pstore.list_apps)
        numbers_out = await asyncio.to_thread(pstore.list_numbers_with_daily_counts, today_ist)
        usage_rows = await asyncio.to_thread(
            pstore.usage_summary, date_from=today_ist, date_to=today_ist
        )
        outbox_out = await asyncio.to_thread(pstore.list_outbox_attention, limit=50)
        global_inflight, _ = await asyncio.to_thread(pstore.inflight_counts, now=now)
        pacer_out = calls.pacer.snapshot(effective_inflight=global_inflight)
        slot_start, slot_count = await asyncio.to_thread(current_slot_range, config, pstore)
        dnc_out = await asyncio.to_thread(pstore.list_dnc_global)
        allow_out = await asyncio.to_thread(pstore.list_test_allowlist, now=now)

        return web.json_response(
            {
                "server_time_utc": now.isoformat(),
                "ist_date": today_ist,
                "policy_state": pstate.to_dict(),
                "policy": policy_manager.current.to_dict() if policy_manager is not None else None,
                "pacer": pacer_out,
                "routing_slot_range": {"start": slot_start, "count": slot_count},
                "fleet": {
                    "total_capacity": snap.total_capacity,
                    "ready_nodes": snap.ready_nodes,
                    "active_inbound": snap.active_inbound,
                    "active_outbound": snap.active_outbound,
                    "provisional_inbound": snap.provisional_inbound,
                    "provisional_outbound": snap.provisional_outbound,
                    "available_inbound_headroom": snap.available_inbound_headroom,
                    "available_outbound_slots": snap.available_outbound_slots,
                    "nodes_waking": snap.nodes_waking,
                },
                "nodes": nodes_out,
                "leases": leases_out,
                "routing_slots": slots_out,
                "calls": calls_out,
                "apps": apps_out,
                "numbers": numbers_out,
                "dnc_global": dnc_out,
                "test_allowlist": allow_out,
                "usage_summary_today": summarize_usage_rows(usage_rows),
                "outbox": outbox_out,
            }
        )

    async def admin_get_policy(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        now = utc_now()
        if policy_manager is None:
            return web.json_response({"error": "policy_manager_unavailable"}, status=503)
        await asyncio.to_thread(policy_manager.refresh)
        return web.json_response(
            {
                "policy": policy_manager.current.to_dict(),
                "policy_state": policy_manager.evaluate(now).to_dict(),
            }
        )

    async def admin_put_policy(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        if policy_manager is None:
            return web.json_response({"error": "policy_manager_unavailable"}, status=503)
        body = await _json_body(request, required=True)
        before = policy_manager.current.to_dict()
        # Allow emergency kill-switch toggles even when read_only_safe_lock is active.
        only_kill_switches = bool(body) and set(body.keys()) <= {"kill_switches"}
        if not only_kill_switches:
            enforce_safe_lock(policy_manager)
        merged_input = {**before, **body} if only_kill_switches else body
        now = utc_now()
        snap = await asyncio.to_thread(
            controller.store.fleet_snapshot, tuple(n.id for n in config.nodes), 0, now
        )
        try:
            updated, pstate = await asyncio.to_thread(
                policy_manager.update, merged_input, total_capacity=snap.total_capacity, now=now
            )
        except ValueError as exc:
            return web.json_response({"error": "validation_error", "detail": str(exc)}, status=400)
        controller.request_urgent_wake()
        await record_audit(
            pstore,
            actor=actor_from_request(request),
            action="policy.kill_switch" if only_kill_switches else "policy.update",
            target_type="policy",
            target_id="runtime_policy",
            before=before,
            after=updated.to_dict(),
        )
        return web.json_response({"ok": True, "policy": updated.to_dict(), "policy_state": pstate.to_dict()})

    async def admin_node_start(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        node_id = request.match_info["node_id"]
        res = await controller.manual_start_node(node_id, utc_now())
        await record_audit(
            pstore, actor=actor_from_request(request), action="node.start", target_type="node", target_id=node_id, after=res
        )
        return web.json_response(res, status=202)

    async def admin_node_drain(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        node_id = request.match_info["node_id"]
        body = await _json_body(request, required=True)
        drain_flag = body.get("drain")
        if type(drain_flag) is not bool:
            raise HeadroomError("'drain' must be a boolean")
        res = await controller.set_admin_drain(node_id, drain_flag, utc_now())
        await record_audit(
            pstore, actor=actor_from_request(request), action="node.drain", target_type="node", target_id=node_id, after=res
        )
        return web.json_response(res, status=200)

    async def admin_node_stop(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        node_id = request.match_info["node_id"]
        body = await _json_body(request, required=False)
        drain_first = bool(body.get("drain_first", False))
        res = await controller.manual_stop_node(node_id, drain_first=drain_first, now=utc_now())
        await record_audit(
            pstore, actor=actor_from_request(request), action="node.stop", target_type="node", target_id=node_id, after=res
        )
        return web.json_response(res, status=200)

    async def admin_node_qualify(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        node_id = request.match_info["node_id"]
        await controller.trigger_manual_qualification(node_id, utc_now())
        await record_audit(
            pstore, actor=actor_from_request(request), action="node.qualify", target_type="node", target_id=node_id
        )
        return web.json_response({"node_id": node_id, "status": "started"}, status=202)

    async def admin_lease_release(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        lease_id = request.match_info["lease_id"]
        res = await controller.manual_release_lease(lease_id, utc_now())
        await record_audit(
            pstore, actor=actor_from_request(request), action="lease.release", target_type="lease", target_id=lease_id, after=res
        )
        return web.json_response(res, status=200)

    async def admin_outbox_retry(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        enforce_safe_lock(policy_manager)
        delivery_id = request.match_info["delivery_id"]
        res = await asyncio.to_thread(pstore.retry_outbox_event, delivery_id, utc_now())
        if res is None:
            return web.json_response({"error": "not_found"}, status=404)
        await record_audit(
            pstore, actor=actor_from_request(request), action="outbox.retry", target_type="outbox", target_id=delivery_id, after=res
        )
        return web.json_response({"ok": True, **res}, status=200)

    async def admin_logs_history(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        if log_handler is None:
            return web.json_response({"logs": []})
        try:
            limit = int(request.query.get("limit", "300"))
        except ValueError:
            limit = 300
        level = request.query.get("level", "")
        search = request.query.get("search", "")
        return web.json_response({"logs": log_handler.history(limit=limit, level=level, search=search)})

    async def admin_logs_stream(request: web.Request) -> web.StreamResponse:
        _require_admin_token(request, config)
        level = request.query.get("level", "")
        search = request.query.get("search", "")
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)
        if log_handler is None:
            await resp.write(b": log handler unavailable\n\n")
            return resp
        sub = log_handler.subscribe()
        try:
            await resp.write(b": connected\n\n")
            _, queue = sub
            while True:
                try:
                    entry = await asyncio.wait_for(queue.get(), timeout=15.0)
                    if log_handler.matches(entry, level=level, search=search):
                        data = json.dumps(entry, ensure_ascii=False)
                        await resp.write(f"data: {data}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            log_handler.unsubscribe(sub)
        return resp

    async def admin_node_logs(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        node_id = request.match_info["node_id"]
        ncfg = config.node(node_id)
        if ncfg is None:
            return web.json_response({"error": "not_found", "detail": f"Unknown node {node_id!r}"}, status=404)
        service = str(request.query.get("service") or "headroom-node").strip()
        try:
            lines = max(1, min(1000, int(request.query.get("lines", "200"))))
        except ValueError:
            lines = 200
        try:
            res = await controller.nodes.fetch_logs(ncfg, service=service, lines=lines)
        except Exception as exc:
            return web.json_response({"ok": False, "error": "node_unreachable", "detail": str(exc)}, status=502)
        return web.json_response(res["data"], status=res["status_code"])

    app.router.add_get("/v1/admin/overview", admin_overview)
    app.router.add_get("/v1/admin/policy", admin_get_policy)
    app.router.add_put("/v1/admin/policy", admin_put_policy)
    app.router.add_post("/v1/admin/nodes/{node_id}/start", admin_node_start)
    app.router.add_post("/v1/admin/nodes/{node_id}/drain", admin_node_drain)
    app.router.add_post("/v1/admin/nodes/{node_id}/stop", admin_node_stop)
    app.router.add_post("/v1/admin/nodes/{node_id}/qualify", admin_node_qualify)
    app.router.add_post("/v1/admin/leases/{lease_id}/release", admin_lease_release)
    app.router.add_post("/v1/admin/outbox/{delivery_id}/retry", admin_outbox_retry)
    app.router.add_get("/v1/admin/logs", admin_logs_history)
    app.router.add_get("/v1/admin/logs/stream", admin_logs_stream)
    app.router.add_get("/v1/admin/nodes/{node_id}/logs", admin_node_logs)

    app.router.add_get("/v1/health", v1_health)
    app.router.add_post("/v1/calls/outbound", outbound_call)
    app.router.add_get("/v1/calls/{call_id}", get_call)
    app.router.add_get("/v1/calls/{call_id}/recording", get_recording)
    app.router.add_post("/v1/calls/{call_id}/transfer", transfer_call)
    app.router.add_post("/v1/ai/studio-copilot", ai_studio_copilot)
    app.router.add_post("/v1/ai/analyze-call", ai_analyze_call)
    app.router.add_get("/v1/usage/summary", usage_summary)

    app.router.add_post("/v1/telephony/vobiz/inbound", vobiz_inbound)
    app.router.add_get("/v1/telephony/vobiz/inbound", vobiz_inbound)
    app.router.add_post("/v1/telephony/vobiz/status", vobiz_status)
    app.router.add_get("/v1/telephony/vobiz/status", vobiz_status)

    app.router.add_post("/internal/v1/worker/calls/claim", worker_claim)
    app.router.add_post("/internal/v1/worker/calls/{call_id}/answered", worker_answered)
    app.router.add_post("/internal/v1/worker/calls/{call_id}/tool-proxy", worker_tool_proxy)
    app.router.add_post("/internal/v1/worker/calls/{call_id}/transfer", worker_transfer)
    app.router.add_put("/internal/v1/worker/calls/{call_id}/recording", worker_recording)
    app.router.add_post("/internal/v1/worker/calls/{call_id}/complete", worker_complete)

    app.router.add_get("/v1/admin/apps", admin_list_apps)
    app.router.add_post("/v1/admin/apps", admin_create_app)
    app.router.add_delete("/v1/admin/apps/{app_id}", admin_deactivate_app)
    app.router.add_get("/v1/admin/numbers", admin_list_numbers)
    app.router.add_post("/v1/admin/numbers", admin_upsert_number)
    app.router.add_delete("/v1/admin/numbers/{e164}", admin_delete_number)
    app.router.add_get("/v1/admin/routing-slots", admin_list_slots)
    app.router.add_post("/v1/admin/trunks/sync", admin_sync_trunks)

    register_admin_v030_routes(
        app,
        config=config,
        pstore=pstore,
        controller=controller,
        calls=calls,
        recordings=recordings,
        runtime_state=runtime_state,
        policy_manager=policy_manager,
        require_admin=_require_admin_token,
        require_app=_require_app,
        json_body=_json_body,
    )
