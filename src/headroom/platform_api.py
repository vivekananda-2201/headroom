"""Unified Voice & AI REST API, Vobiz webhooks, admin CRUD, and VPC-only worker routes."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from typing import Any

from aiohttp import web

from .ai import AiService
from .calls import CallOrchestrator
from .config import Config
from .controller import FleetController
from .leases import HeadroomError, utc_now
from .migrations import routing_slot_numbers
from .platform_store import PlatformStore
from .recordings import RecordingStore
from .security import generate_app_credentials, normalize_e164, verify_recording_token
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
            language=str(body.get("language") or "English"),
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
        body = await _json_body(request, required=True)
        app_id = str(body.get("app_id") or "").strip().lower()
        name = str(body.get("name") or app_id).strip()
        if not app_id:
            raise HeadroomError("'app_id' is required")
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
        body = await _json_body(request, required=True)
        e164 = normalize_e164(str(body.get("e164") or ""))
        app_id = str(body.get("app_id") or "").strip().lower()
        if not app_id or await asyncio.to_thread(pstore.get_app, app_id) is None:
            raise HeadroomError(f"Unknown app_id {app_id!r}")
        row = await asyncio.to_thread(
            pstore.upsert_number,
            e164=e164,
            app_id=app_id,
            label=str(body.get("label") or ""),
            direction=str(body.get("direction") or "both"),
            daily_limit=int(body.get("daily_limit") or 250),
            context_webhook_url=str(body.get("context_webhook_url") or ""),
            vobiz_app_id=str(body.get("vobiz_app_id") or ""),
            active=bool(body.get("active", True)),
            now=utc_now(),
        )
        return web.json_response({"number": row}, status=201)

    async def admin_deactivate_app(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        app_id = request.match_info["app_id"].strip().lower()
        row = await asyncio.to_thread(pstore.set_app_active, app_id, False, now=utc_now())
        if row is None:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"ok": True, "app": row})

    async def admin_delete_number(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        e164 = normalize_e164(request.match_info["e164"])
        deleted = await asyncio.to_thread(pstore.delete_number, e164)
        if not deleted:
            return web.json_response({"error": "not_found"}, status=404)
        return web.json_response({"ok": True, "e164": e164})

    async def admin_list_slots(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        return web.json_response({"slots": await asyncio.to_thread(pstore.list_routing_slots)})

    async def admin_sync_trunks(request: web.Request) -> web.Response:
        _require_admin_token(request, config)
        slots = list(routing_slot_numbers(config.platform.routing_slot_start, config.platform.routing_slot_count))
        active_nums = [
            str(n["e164"])
            for n in await asyncio.to_thread(pstore.list_numbers, active_only=True)
            if n["direction"] in ("outbound", "both")
        ]
        results: dict[str, Any] = {}
        for node in config.nodes:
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
        return web.json_response({"results": results})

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
