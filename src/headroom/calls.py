"""Unified inbound/outbound call orchestration, completion webhooks, and reconciliation."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from .blueprint import (
    compile_end_call_schema,
    compile_system_prompt,
    normalize_blueprint,
    normalize_claim_guards,
    validate_blueprint,
)
from .config import Config, NodeConfig
from .controller import FleetController
from .leases import HeadroomError, NoCapacityError, utc_now
from .pacing import GlobalPacer
from .platform_store import PlatformStore, TERMINAL_CALL_STATUSES
from .policy import RuntimePolicyManager
from .recordings import RecordingStore
from .security import in_trai_window, ist_date_str, normalize_e164, validate_outbound_url
from .telephony_vobiz import xml_dial_routing_slot, xml_speak_and_hangup
from .usage import estimate_call_cost_inr, percentile
from .webhooks import WebhookDispatcher

log = logging.getLogger(__name__)


class CallOrchestrator:
    """Coordinates leases, global pacing, Vobiz routing slots, node dispatch, and webhooks."""

    def __init__(
        self,
        config: Config,
        platform_store: PlatformStore,
        controller: FleetController,
        pacer: GlobalPacer,
        webhooks: WebhookDispatcher,
        recordings: RecordingStore,
        *,
        policy_manager: RuntimePolicyManager | None = None,
    ) -> None:
        self.config = config
        self.pstore = platform_store
        self.store = platform_store.state
        self.controller = controller
        self.pacer = pacer
        self.webhooks = webhooks
        self.recordings = recordings
        self.policy_manager = policy_manager

    def _validate_app_urls(
        self,
        app: dict[str, Any],
        on_complete_url: str,
        tool_webhooks: list[dict[str, Any]],
    ) -> None:
        allowed = list(app.get("allowed_webhook_hosts") or [])
        if on_complete_url:
            try:
                validate_outbound_url(on_complete_url, allowed_origins=allowed)
            except ValueError as exc:
                raise HeadroomError(f"on_complete_url rejected: {exc}", extra={"code": "forbidden_url"}) from exc
        for tw in tool_webhooks:
            raw_url = str(tw.get("url") or "").strip()
            if not raw_url:
                raise HeadroomError(f"tool_webhook {tw.get('name')!r} missing 'url'")
            probe_url = raw_url.replace("{call_id}", "hrc_probe").replace("{external_call_id}", "ext_probe")
            try:
                validate_outbound_url(probe_url, allowed_origins=allowed)
            except ValueError as exc:
                raise HeadroomError(f"tool_webhook {tw.get('name')!r} url rejected: {exc}") from exc

    async def initiate_outbound(self, app: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Validate, pace, lease in-process, dispatch to headroom-node, and guarantee terminal webhook."""
        external_call_id = str(body.get("external_call_id") or "").strip()
        tenant_id = str(body.get("tenant_id") or "").strip()
        if not external_call_id or not tenant_id:
            raise HeadroomError("'external_call_id' and 'tenant_id' are required")

        # Idempotent replay check before pacing or leasing.
        existing = await asyncio.to_thread(self.pstore.get_call_by_external, app["app_id"], external_call_id)
        if existing is not None:
            return self._call_summary_response(existing), 200

        try:
            to_number = normalize_e164(str(body.get("to") or ""))
        except ValueError as exc:
            raise HeadroomError(str(exc)) from exc

        preferred_from: str | None = None
        if body.get("from_number"):
            try:
                preferred_from = normalize_e164(str(body["from_number"]))
            except ValueError as exc:
                raise HeadroomError(str(exc)) from exc

        enforce_trai = bool(body.get("enforce_trai_window", app["trai_enforce"]))
        override_on = os.getenv(self.config.telephony.trai_override_env, "").strip().lower() in ("1", "true", "yes")
        now = utc_now()
        pol = self.policy_manager.current if self.policy_manager is not None else None

        # Per-app allowed directions guard.
        app_dirs = str(app.get("allowed_directions") or "both").lower()
        if app_dirs not in ("both", "outbound"):
            err = HeadroomError(f"App {app['app_id']!r} is not allowed to place outbound calls")
            err.status_code = 403
            err.code = "direction_forbidden"
            raise err

        # Emergency kill switch & global DNC always checked first (even for allowlisted numbers).
        if pol is not None and pol.kill_switches.pause_outbound:
            err = HeadroomError(pol.kill_switches.maintenance_message or "Outbound calling is paused by emergency kill switch")
            err.status_code = 503
            err.code = "kill_switch_outbound"
            raise err

        dnc_row = await asyncio.to_thread(self.pstore.is_dnc_global, to_number, now)
        if dnc_row is not None:
            err = HeadroomError(f"Destination {to_number} is on the global DNC blocklist")
            err.status_code = 422
            err.code = "global_dnc_blocked"
            raise err

        if enforce_trai and not override_on:
            if self.policy_manager is not None:
                pstate = self.policy_manager.evaluate(now)
                if not pstate.outbound_allowed:
                    allowed_test, allow_row, _ = await asyncio.to_thread(
                        self.pstore.check_test_allowlist, to_number, app_id=app["app_id"], now=now
                    )
                    if allowed_test and allow_row is not None:
                        await asyncio.to_thread(
                            self.pstore.insert_audit_log,
                            actor=f"app:{app['app_id']}",
                            action="test_allowlist.used",
                            target_type="test_allowlist",
                            target_id=to_number,
                            after={"external_call_id": external_call_id, "label": allow_row.get("label", "")},
                            note="Permitted off-hours outbound test call via allowlist",
                            now=now,
                        )
                    else:
                        code = pstate.outbound_block_reason or "trai_window_closed"
                        if code == "holiday_shutdown":
                            msg = (
                                "Outbound calling blocked for full shutdown"
                                + (f" ({pstate.active_holiday_name})" if pstate.active_holiday_name else "")
                            )
                        elif code == "holiday_off_hours":
                            msg = (
                                "Outbound calling blocked for holiday/day-off"
                                + (f" ({pstate.active_holiday_name})" if pstate.active_holiday_name else "")
                            )
                        elif code == "maintenance_window":
                            msg = (
                                "Outbound calling blocked for maintenance"
                                + (f" ({pstate.active_holiday_name})" if pstate.active_holiday_name else "")
                            )
                        else:
                            msg = f"Outbound calling blocked outside {pstate.schedule_label}"
                        err = HeadroomError(msg)
                        err.status_code = 422
                        err.code = code
                        raise err
            elif not in_trai_window(
                now,
                start_hhmm=self.config.platform.trai_window_start,
                end_hhmm=self.config.platform.trai_window_end,
            ):
                err = HeadroomError(
                    f"Outbound calling blocked outside {self.config.platform.trai_window_start}-{self.config.platform.trai_window_end} IST"
                )
                err.status_code = 422
                err.code = "trai_window_closed"
                raise err

        raw_tools = list(body.get("tool_webhooks") or [])
        on_complete_url = str(body.get("on_complete_url") or app.get("default_complete_url") or "").strip()
        self._validate_app_urls(app, on_complete_url, raw_tools)

        blueprint = normalize_blueprint(
            body.get("blueprint"),
            direction="outbound",
            tool_webhooks=raw_tools,
            caller_history_prompt=body.get("caller_history"),
        )
        bp_errors = validate_blueprint(blueprint)
        if bp_errors:
            raise HeadroomError("Invalid blueprint", extra={"details": bp_errors})

        cid_strategy = pol.pacing.caller_id_strategy if pol is not None else "least_used"
        number_row = await asyncio.to_thread(
            self.pstore.pick_outbound_number,
            app_id=app["app_id"],
            preferred_e164=preferred_from,
            strategy=cid_strategy,
            now=now,
        )
        if number_row is None:
            raise HeadroomError(
                "No eligible outbound number below IST daily_limit",
                extra={"code": "daily_number_limit", "retry_after_seconds": 60},
            )
        from_number = str(number_row["e164"])

        # Guard 1: effective_inflight = live leases + unleased queued calls (never double-count).
        global_inflight, app_inflight = await asyncio.to_thread(
            self.pstore.inflight_counts, app_id=app["app_id"], now=now
        )
        allowed, reason, retry_s = self.pacer.check_and_reserve_cps(
            effective_inflight=global_inflight,
            app_inflight=app_inflight,
            app_max_concurrent=app["max_concurrent_calls"],
            app_max_cps=app["rate_limit_cps"],
        )
        if not allowed:
            exc = HeadroomError(f"Rate/concurrency limit reached ({reason})", extra={"retry_after_seconds": retry_s})
            exc.status_code = 429
            exc.code = reason
            raise exc

        default_max_dur = pol.pacing.default_max_call_seconds if pol is not None else self.config.platform.default_max_call_seconds
        max_lease_life = pol.scaling.max_lease_lifetime_seconds if pol is not None else self.config.scaling.max_lease_lifetime_seconds
        prov_ttl = pol.scaling.default_provisional_ttl_seconds if pol is not None else self.config.scaling.default_provisional_ttl_seconds
        retry_after_s = pol.scaling.retry_after_seconds if pol is not None else self.config.scaling.retry_after_seconds
        app_cap = app.get("max_call_seconds")
        requested_max = int(body.get("max_duration_seconds") or default_max_dur)
        if app_cap is not None:
            requested_max = min(requested_max, int(app_cap))
        max_duration = max(30, min(requested_max, max_lease_life))
        active_ttl = min(max_lease_life, max_duration + 180)
        node_order = tuple(n.id for n in self.config.nodes)

        reserved_slots = (
            pol.scaling.reserved_inbound_slots
            if pol is not None
            else self.config.scaling.reserved_inbound_slots
        )
        outcome = await asyncio.to_thread(
            self.store.acquire_lease,
            node_order=node_order,
            direction="outbound",
            workload=app["app_id"],
            external_id=external_call_id,
            active_ttl_seconds=active_ttl,
            provisional=True,
            provisional_ttl_seconds=prov_ttl,
            reserved_inbound_slots=reserved_slots,
            retry_after_seconds=retry_after_s,
            preferred_node_id=None,
            now=now,
        )
        if outcome.needs_urgent_wake:
            self.controller.request_urgent_wake()

        lease = outcome.lease
        node_cfg = self.config.node(lease.node_id)
        if node_cfg is None:
            await asyncio.to_thread(self.store.release_lease, lease.lease_id, utc_now())
            raise HeadroomError(f"Leased node {lease.node_id!r} missing from configuration")

        call = await asyncio.to_thread(
            self.pstore.create_outbound_call,
            app_id=app["app_id"],
            tenant_id=tenant_id,
            external_call_id=external_call_id,
            from_number=from_number,
            to_number=to_number,
            node_id=lease.node_id,
            lease_id=lease.lease_id,
            blueprint=blueprint,
            variables=dict(body.get("variables") or {}),
            caller_history=str(body.get("caller_history") or ""),
            tool_webhooks=raw_tools,
            on_complete_url=on_complete_url,
            metadata=dict(body.get("metadata") or {}),
            max_duration_seconds=max_duration,
            now=now,
        )

        # Dispatch to neutral headroom-node (NO SQLite tx held across network call).
        try:
            dispatch_res = await self.controller.nodes.dispatch_job(
                node_cfg,
                {
                    "call_id": call["call_id"],
                    "attempt_id": call["attempt_id"],
                    "from_number": from_number,
                    "to_number": to_number,
                    "agent_name": "headroom-voice",
                    "max_duration_seconds": max_duration,
                    "metadata": {"call_id": call["call_id"], "direction": "outbound", "app_id": app["app_id"]},
                },
            )
            sip_status = str(dispatch_res.get("status") or "dialing").lower()
            if sip_status in ("no_answer", "busy", "failed"):
                await self.complete_call(
                    call["call_id"],
                    status=sip_status,
                    outcome=sip_status.upper(),
                    failure_reason=str(dispatch_res.get("reason") or f"Pre-answer SIP result: {sip_status}"),
                    duration_seconds=0,
                    language=call["language"],
                    extracted_data={},
                    turns=[],
                    usage={},
                    latency={},
                    recording_ref=None,
                )
                refreshed = await asyncio.to_thread(self.pstore.get_call, call["call_id"])
                return self._call_summary_response(refreshed or call), 202

            await asyncio.to_thread(self.store.activate_lease, lease.lease_id, active_ttl, utc_now())
        except Exception as exc:
            log.warning("Dispatch failed for %s on %s: %s", call["call_id"], lease.node_id, exc)
            await self.complete_call(
                call["call_id"],
                status="failed",
                outcome="FAILED",
                failure_reason=str(exc)[:300],
                duration_seconds=0,
                language=call["language"],
                extracted_data={},
                turns=[],
                usage={},
                latency={},
                recording_ref=None,
            )
            refreshed = await asyncio.to_thread(self.pstore.get_call, call["call_id"])
            return self._call_summary_response(refreshed or call), 202

        return self._call_summary_response(call), 202

    async def handle_inbound_vobiz(self, params: dict[str, Any]) -> str:
        """Handle Vobiz inbound webhook -> context fetch -> atomic slot + lease -> <Dial><User> XML."""
        raw_to = str(params.get("To") or params.get("to") or "").strip()
        raw_from = str(params.get("From") or params.get("from") or "").strip()
        vobiz_uuid = str(params.get("CallUUID") or params.get("call_uuid") or "").strip()

        try:
            to_e164 = normalize_e164(raw_to)
        except ValueError:
            return xml_speak_and_hangup("The number you dialed is not configured.")
        try:
            from_e164 = normalize_e164(raw_from) if raw_from else raw_from
        except ValueError:
            from_e164 = raw_from

        pol = self.policy_manager.current if self.policy_manager is not None else None
        xml_lang = pol.vobiz_xml.language if pol is not None else "en-IN"
        unconf_msg = pol.vobiz_xml.unconfigured_message if pol is not None else "This number is currently not accepting incoming calls."
        full_msg = pol.vobiz_xml.full_capacity_message if pol is not None else "All our lines are currently busy. We will call you back shortly."
        maint_msg = (
            (pol.kill_switches.maintenance_message or pol.vobiz_xml.maintenance_message)
            if pol is not None
            else "Our voice service is undergoing brief maintenance. Please call back shortly."
        )

        if pol is not None and pol.kill_switches.pause_inbound:
            return xml_speak_and_hangup(maint_msg, language=xml_lang)

        num = await asyncio.to_thread(self.pstore.get_number, to_e164)
        if num is None or not num["active"] or num["direction"] not in ("inbound", "both"):
            return xml_speak_and_hangup(unconf_msg, language=xml_lang)

        app = await asyncio.to_thread(self.pstore.get_app, str(num["app_id"]))
        if app is None or not app["active"] or not num.get("context_webhook_url"):
            return xml_speak_and_hangup(maint_msg, language=xml_lang)
        app_dirs = str(app.get("allowed_directions") or "both").lower()
        if app_dirs not in ("both", "inbound"):
            return xml_speak_and_hangup(unconf_msg, language=xml_lang)

        external_hint = f"in_{vobiz_uuid}" if vobiz_uuid else f"in_{ist_date_str()}_{to_e164}_{from_e164}"
        try:
            ctx_resp = await self.webhooks.fetch_inbound_context(
                url=str(num["context_webhook_url"]),
                allowed_origins=list(app["allowed_webhook_hosts"]),
                webhook_secret=str(app["webhook_secret"]),
                payload={
                    "app_id": app["app_id"],
                    "from": from_e164,
                    "to": to_e164,
                    "vobiz_call_uuid": vobiz_uuid,
                },
            )
        except Exception as exc:
            log.warning("Inbound context webhook failed for %s (%s): %s", to_e164, app["app_id"], exc)
            await self._enqueue_missed_event(app, to_e164, from_e164, vobiz_uuid, reason="context_webhook_error")
            return xml_speak_and_hangup("We are unable to connect your call right now. Please call back shortly.")

        if not ctx_resp.get("accept", False):
            reject_msg = str(ctx_resp.get("reject_message") or "Sorry, we cannot take your call right now.")
            await self._enqueue_missed_event(app, to_e164, from_e164, vobiz_uuid, reason="rejected_by_app")
            return xml_speak_and_hangup(reject_msg)

        # Global concurrency check (Guard 1: no double-counting).
        now = utc_now()
        max_conc_global = pol.pacing.vobiz_max_concurrent_calls if pol is not None else self.config.telephony.vobiz_max_concurrent_calls
        global_inflight, app_inflight = await asyncio.to_thread(self.pstore.inflight_counts, app_id=app["app_id"], now=now)
        if global_inflight >= max_conc_global or app_inflight >= app["max_concurrent_calls"]:
            await self._enqueue_missed_event(app, to_e164, from_e164, vobiz_uuid, reason="concurrency_limit")
            return xml_speak_and_hangup(full_msg, language=xml_lang)

        raw_tools = list(ctx_resp.get("tool_webhooks") or [])
        on_complete_url = str(ctx_resp.get("on_complete_url") or app.get("default_complete_url") or "").strip()
        try:
            self._validate_app_urls(app, on_complete_url, raw_tools)
        except HeadroomError as exc:
            log.warning("Inbound URL validation failed for %s: %s", app["app_id"], exc)
            await self._enqueue_missed_event(app, to_e164, from_e164, vobiz_uuid, reason="invalid_webhook_url")
            return xml_speak_and_hangup("We are unable to connect your call right now.")

        blueprint = normalize_blueprint(
            ctx_resp.get("blueprint"),
            direction="inbound",
            tool_webhooks=raw_tools,
            caller_history_prompt=ctx_resp.get("caller_history"),
        )
        default_max_dur = pol.pacing.default_max_call_seconds if pol is not None else self.config.platform.default_max_call_seconds
        max_lease_life = pol.scaling.max_lease_lifetime_seconds if pol is not None else self.config.scaling.max_lease_lifetime_seconds
        prov_ttl = pol.scaling.default_provisional_ttl_seconds if pol is not None else self.config.scaling.default_provisional_ttl_seconds
        reserved_in = pol.scaling.reserved_inbound_slots if pol is not None else self.config.scaling.reserved_inbound_slots
        retry_after_s = pol.scaling.retry_after_seconds if pol is not None else self.config.scaling.retry_after_seconds
        max_duration = int(ctx_resp.get("max_duration_seconds") or default_max_dur)
        if app.get("max_call_seconds") is not None:
            max_duration = min(max_duration, int(app["max_call_seconds"]))
        active_ttl = min(max_lease_life, max_duration + 180)
        external_call_id = str(ctx_resp.get("external_call_id") or external_hint).strip()

        try:
            call, lease, slot_number, needs_urgent_wake = await asyncio.to_thread(
                self.pstore.reserve_inbound_call_and_slot,
                node_order=tuple(n.id for n in self.config.nodes),
                app_id=app["app_id"],
                tenant_id=str(ctx_resp.get("tenant_id") or "default"),
                external_call_id=external_call_id,
                from_number=from_e164,
                to_number=to_e164,
                blueprint=blueprint,
                variables=dict(ctx_resp.get("variables") or {}),
                caller_history=str(ctx_resp.get("caller_history") or ""),
                tool_webhooks=raw_tools,
                on_complete_url=on_complete_url,
                metadata=dict(ctx_resp.get("metadata") or {}),
                max_duration_seconds=max_duration,
                reserved_inbound_slots=reserved_in,
                retry_after_seconds=retry_after_s,
                provisional_ttl_seconds=prov_ttl,
                routing_slot_ttl_seconds=self.config.platform.routing_slot_ttl_seconds,
                active_ttl_seconds=active_ttl,
                now=now,
            )
        except NoCapacityError:
            self.controller.request_urgent_wake()
            await self._enqueue_missed_event(app, to_e164, from_e164, vobiz_uuid, reason="no_capacity")
            return xml_speak_and_hangup(full_msg, language=xml_lang)

        if needs_urgent_wake:
            self.controller.request_urgent_wake()

        node_cfg = self.config.node(lease.node_id)
        sip_ip = await self._resolve_sip_public_ip(node_cfg)
        if not sip_ip:
            await self.complete_call(
                call["call_id"],
                status="failed",
                outcome="FAILED",
                failure_reason="Missing sip_public_ip for leased voice node",
                duration_seconds=0,
                language=call["language"],
                extracted_data={},
                turns=[],
                usage={},
                latency={},
                recording_ref=None,
            )
            return xml_speak_and_hangup("We are unable to connect your call right now.")

        log.info("Inbound %s -> slot=%s node=%s (%s:%s)", call["call_id"], slot_number, lease.node_id, sip_ip, self.config.telephony.vobiz_default_sip_port)
        return xml_dial_routing_slot(
            caller_id=to_e164,
            routing_slot=slot_number,
            sip_host=sip_ip,
            sip_port=self.config.telephony.vobiz_default_sip_port,
        )

    async def _resolve_sip_public_ip(self, node_cfg: NodeConfig | None) -> str:
        if node_cfg is None:
            return ""
        override = await asyncio.to_thread(self.pstore.get_node_override, node_cfg.id)
        if override and override.get("sip_public_ip"):
            return str(override["sip_public_ip"])
        if node_cfg.sip_public_ip:
            return node_cfg.sip_public_ip
        try:
            raw = await self.controller.nodes.ready_raw(node_cfg, unified=True)
            ip = str(raw.get("sip_public_ip") or "").strip()
            if ip:
                return ip
        except Exception:
            log.warning("Could not query sip_public_ip from headroom-node %s", node_cfg.id)
        return ""

    async def _enqueue_missed_event(
        self,
        app: dict[str, Any],
        to_number: str,
        from_number: str,
        vobiz_uuid: str,
        *,
        reason: str,
    ) -> None:
        target = str(app.get("default_complete_url") or "").strip()
        if not target:
            return
        try:
            validate_outbound_url(target, allowed_origins=list(app["allowed_webhook_hosts"]))
        except ValueError:
            return
        await asyncio.to_thread(
            self.pstore.enqueue_outbox,
            app_id=app["app_id"],
            call_id=f"missed_{vobiz_uuid or from_number}",
            event_type="call.missed",
            target_url=target,
            payload={
                "event": "call.missed",
                "app_id": app["app_id"],
                "from_number": from_number,
                "to_number": to_number,
                "vobiz_call_uuid": vobiz_uuid,
                "ist_date": ist_date_str(),
                "reason": reason,
            },
            now=utc_now(),
        )

    async def claim_worker_call(
        self,
        *,
        call_id: str | None = None,
        routing_slot: str | None = None,
        room_name: str = "",
    ) -> dict[str, Any] | None:
        """Claim call context for headroom-voice worker; strips all product URLs/secrets."""
        call = await asyncio.to_thread(
            self.pstore.claim_call_for_worker,
            call_id=call_id,
            routing_slot=routing_slot,
            room_name=room_name,
            now=utc_now(),
        )
        if call is None:
            return None

        bp = call["blueprint"]
        try:
            system_prompt = compile_system_prompt(bp, call["variables"], call["caller_history"])
            end_call_schema = compile_end_call_schema(bp)
            # Strip webhook URLs before returning bundle to Voice VM (zero product URLs on Voice VMs).
            safe_tools = [
                {
                    "name": str(t.get("name")),
                    "description": str(t.get("description") or ""),
                    "parameters": dict(t.get("parameters") or {"type": "object", "properties": {}}),
                    "requires_claim_guard": normalize_claim_guards(t.get("requires_claim_guard")),
                }
                for t in (bp.get("tools") or {}).get("webhook_tools") or []
                if t.get("name")
            ]
            safe_bp = dict(bp)
            safe_bp["tools"] = {
                **dict(bp.get("tools") or {}),
                "webhook_tools": safe_tools,
            }
        except Exception as exc:
            log.exception("Failed compiling runtime bundle for call %s; rolling back call and lease", call["call_id"])
            await self.complete_call(
                call["call_id"],
                status="failed",
                outcome="FAILED",
                failure_reason=f"claim_compile_error: {str(exc)[:240]}",
                duration_seconds=0,
                language=call["language"],
                extracted_data={},
                turns=[],
                usage={},
                latency={},
                recording_ref=None,
            )
            raise

        if call.get("lease_id"):
            try:
                active_ttl = min(self.config.scaling.max_lease_lifetime_seconds, int(call["max_duration_seconds"]) + 180)
                await asyncio.to_thread(self.store.activate_lease, str(call["lease_id"]), active_ttl, utc_now())
            except Exception:
                log.warning("Could not activate lease %s for call %s", call.get("lease_id"), call["call_id"])

        return {
            "call_id": call["call_id"],
            "app_id": call["app_id"],
            "tenant_id": call["tenant_id"],
            "direction": call["direction"],
            "from_number": call["from_number"],
            "to_number": call["to_number"],
            "max_duration_seconds": call["max_duration_seconds"],
            "blueprint": safe_bp,
            "variables": call["variables"],
            "caller_history": call["caller_history"],
            "system_prompt": system_prompt,
            "end_call_schema": end_call_schema,
        }

    async def complete_call(
        self,
        call_id: str,
        *,
        status: str,
        outcome: str,
        failure_reason: str,
        duration_seconds: int,
        language: str,
        extracted_data: dict[str, Any],
        turns: list[dict[str, Any]],
        usage: dict[str, Any],
        latency: dict[str, Any],
        recording_ref: str | None,
    ) -> tuple[dict[str, Any] | None, bool]:
        call = await asyncio.to_thread(self.pstore.get_call, call_id)
        if call is None:
            return None, False
        if call["status"] in TERMINAL_CALL_STATUSES:
            return call, True

        app = await asyncio.to_thread(self.pstore.get_app, call["app_id"])
        model_name = str(usage.get("model") or (call["blueprint"].get("voice_and_model") or {}).get("llm_model") or "")
        stt_sec = float(usage.get("stt_audio_seconds") or 0.0)
        in_tok = int(usage.get("llm_input_tokens") or 0)
        cached_tok = int(usage.get("llm_cached_tokens") or 0)
        out_tok = int(usage.get("llm_output_tokens") or 0)
        reasoning_tok = int(usage.get("llm_reasoning_tokens") or 0)
        tts_chars = int(usage.get("tts_characters") or 0)

        sip_mins, cost_inr = estimate_call_cost_inr(
            self.config.pricing,
            duration_seconds=duration_seconds if status in ("completed", "transferred") else 0,
            stt_audio_seconds=stt_sec,
            llm_input_tokens=in_tok,
            llm_cached_tokens=cached_tok,
            llm_output_tokens=out_tok,
            tts_characters=tts_chars,
        )
        usage_summary = {
            "model": model_name,
            "stt_audio_seconds": round(stt_sec, 2),
            "llm_input_tokens": in_tok,
            "llm_cached_tokens": cached_tok,
            "llm_output_tokens": out_tok,
            "llm_reasoning_tokens": reasoning_tok,
            "tts_characters": tts_chars,
            "sip_minutes_billed": sip_mins,
            "estimated_cost_inr": cost_inr,
        }
        eou_vals = [float(x) for x in (latency.get("eou_samples_ms") or [])]
        latency_summary = {
            "avg_turn_ms": latency.get("avg_turn_ms"),
            "eou_p50_ms": latency.get("eou_p50_ms") if latency.get("eou_p50_ms") is not None else percentile(eou_vals, 50),
            "eou_p95_ms": latency.get("eou_p95_ms") if latency.get("eou_p95_ms") is not None else percentile(eou_vals, 95),
            "interrupted_turns": int(latency.get("interrupted_turns") or 0),
            "false_interrupts": int(latency.get("false_interrupts") or 0),
        }

        final_rec = recording_ref or call.get("recording_ref")
        rec_url = self.recordings.signed_url(app["webhook_secret"], call_id, final_rec) if app else ""
        target_url = str(call.get("on_complete_url") or (app.get("default_complete_url") if app else "") or "").strip()

        final_lang = language or str(call.get("language") or "English")
        merged_ext = {**dict(call.get("extracted_data") or {}), **dict(extracted_data or {})}
        webhook_payload = {
            "event": "call.completed",
            "call_id": call_id,
            "external_call_id": call["external_call_id"],
            "app_id": call["app_id"],
            "tenant_id": call["tenant_id"],
            "direction": call["direction"],
            "status": status,
            "from_number": call["from_number"],
            "to_number": call["to_number"],
            "ist_date": call["ist_date"],
            "duration_seconds": max(0, int(duration_seconds)),
            "language": final_lang,
            "outcome": outcome,
            "failure_reason": failure_reason,
            "extracted_data": merged_ext,
            "turns": turns or [],
            "recording_url": rec_url,
            "latency": latency_summary,
            "usage": usage_summary,
            "metadata": call["metadata"],
        }

        updated, already_done = await asyncio.to_thread(
            self.pstore.finalize_call_record,
            call_id=call_id,
            status=status,
            duration_seconds=duration_seconds,
            language=final_lang,
            outcome=outcome,
            failure_reason=failure_reason,
            extracted_data=extracted_data,
            turns=turns,
            avg_latency_ms=latency_summary["avg_turn_ms"],
            interrupted_turns=latency_summary["interrupted_turns"],
            false_interrupts=latency_summary["false_interrupts"],
            recording_ref=final_rec,
            usage_row={
                "app_id": call["app_id"],
                "tenant_id": call["tenant_id"],
                "call_id": call_id,
                "kind": "voice_call",
                "ist_date": call["ist_date"],
                "duration_seconds": max(0, int(duration_seconds)),
                **usage_summary,
                "metrics": latency_summary,
            },
            outbox_entry=(
                {
                    "app_id": call["app_id"],
                    "call_id": call_id,
                    "event_type": "call.completed",
                    "target_url": target_url,
                    "payload": webhook_payload,
                }
                if target_url
                else None
            ),
            now=utc_now(),
        )
        if not already_done and call.get("lease_id"):
            try:
                await asyncio.to_thread(self.store.release_lease, str(call["lease_id"]), utc_now())
            except Exception:
                log.warning("Lease release failed on completion of %s", call_id)
        return updated, already_done

    async def handle_vobiz_status(self, params: dict[str, Any]) -> None:
        """Best-effort hangup/status reconciliation from Vobiz."""
        call_status = str(params.get("CallStatus") or params.get("status") or "").lower()
        to_raw = str(params.get("To") or params.get("to") or "").strip().lstrip("+")
        if call_status in ("completed", "busy", "failed", "no-answer", "cancel", "canceled") and to_raw.isdigit():
            slot = to_raw
            call = await asyncio.to_thread(self.pstore.claim_call_for_worker, routing_slot=slot, now=utc_now())
            if call and call["status"] not in TERMINAL_CALL_STATUSES and not call.get("answered_at"):
                mapped = "busy" if call_status == "busy" else ("no_answer" if "no-answer" in call_status or "cancel" in call_status else "failed")
                await self.complete_call(
                    call["call_id"],
                    status=mapped,
                    outcome=mapped.upper(),
                    failure_reason=f"Vobiz pre-answer status: {call_status}",
                    duration_seconds=0,
                    language=call["language"],
                    extracted_data={},
                    turns=[],
                    usage={},
                    latency={},
                    recording_ref=None,
                )

    async def reconcile_background(self) -> None:
        """Reclaim expired routing slots, heartbeat active unified calls, and flush webhook outbox."""
        now = utc_now()
        await asyncio.to_thread(self.pstore.expire_stale_routing_slots, now)
        await self.webhooks.flush_outbox_once(batch_size=self.config.platform.outbox_batch_size)

    def _call_summary_response(self, call: dict[str, Any]) -> dict[str, Any]:
        return {
            "call_id": call["call_id"],
            "external_call_id": call["external_call_id"],
            "status": call["status"],
            "direction": call["direction"],
            "from_number": call["from_number"],
            "to_number": call["to_number"],
            "ist_date": call["ist_date"],
            "outcome": call["outcome"],
            "failure_reason": call["failure_reason"],
            "duration_seconds": call["duration_seconds"],
        }
