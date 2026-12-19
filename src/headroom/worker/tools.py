"""Unified Blueprint v2 tool registry: built-ins, proxied webhooks, and hardened python_sandbox."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from typing import Any, Awaitable, Callable

from headroom.blueprint import claim_guards_by_outcome, code_to_lang, lang_to_code
from headroom.sandbox import ToolContext, execute_python_tool
from headroom.worker.control_client import WorkerControlClient
from headroom.worker.evidence import is_passive_invitation, looks_like_question, missing_claimed_tool
from headroom.worker.language import can_switch_language


@dataclass
class CallRuntimeState:
    """Mutable per-call state shared across tools, guards, and session teardown."""

    call_id: str
    direction: str
    language_code: str
    language_name: str
    supported_languages: list[str] = field(default_factory=list)
    allow_language_switch: bool = True
    anti_premature_hangup: bool = True
    min_pitch_turns: int = 1
    verification_enabled: bool = False
    verified: bool = False
    finished: bool = False
    closing: bool = False
    status: str = "completed"
    outcome: str = ""
    failure_reason: str = ""
    extracted_data: dict[str, Any] = field(default_factory=dict)
    succeeded_tools: set[str] = field(default_factory=set)
    claim_guard_rejections: set[str] = field(default_factory=set)
    caller_turns: list[str] = field(default_factory=list)
    agent_turns: list[str] = field(default_factory=list)
    interrupted_turns: int = 0
    false_interrupts: int = 0


def evaluate_end_call_guard(
    state: CallRuntimeState,
    *,
    outcome: str,
    claim_guards: dict[str, set[str]],
) -> tuple[bool, str]:
    """Enforce anti-premature-hangup, question-wait, and succeeded_tools anti-hallucination gates."""
    if not state.caller_turns:
        return False, "Wait for the caller to speak at least once before ending the call."

    last_agent = state.agent_turns[-1] if state.agent_turns else ""
    if state.anti_premature_hangup:
        if state.verification_enabled and not state.verified and len(state.agent_turns) == 0:
            return False, "Complete caller verification and deliver the call purpose first."
        if len(state.agent_turns) < state.min_pitch_turns and (not last_agent or is_passive_invitation(last_agent)):
            return False, "Deliver the call purpose clearly before ending the call."
        if last_agent and looks_like_question(last_agent) and len(state.caller_turns) < len(state.agent_turns):
            return False, "Wait for the caller to answer your last question before ending the call."

    missing = missing_claimed_tool(
        outcome=outcome,
        succeeded_tools=state.succeeded_tools,
        claim_guards=claim_guards,
    )
    if missing:
        norm_out = str(outcome or "").strip().upper()
        if norm_out not in state.claim_guard_rejections:
            state.claim_guard_rejections.add(norm_out)
            names = ", ".join(sorted(missing))
            return False, f"Cannot finish with outcome {norm_out} until one of these tools succeeds first: {names}."

    return True, ""


def build_call_tools(
    *,
    blueprint: dict[str, Any],
    end_call_schema: dict[str, Any],
    state: CallRuntimeState,
    variables: dict[str, Any],
    control: WorkerControlClient | None,
    on_switch_language: Callable[[str, str], Awaitable[None]],
    on_mark_finished: Callable[[], Awaitable[None]],
    resolve_dns_for_sandbox: bool = True,
) -> list[Any]:
    """Build LiveKit FunctionTool/RawFunctionTool instances from Blueprint v2."""
    from livekit.agents import llm

    tools_cfg = blueprint.get("tools") or {}
    preset = set(tools_cfg.get("preset_tools") or ["switch_language", "end_call"])
    claim_guards = claim_guards_by_outcome(blueprint)
    built: list[Any] = []

    if "switch_language" in preset:
        async def _switch_language(raw_arguments: dict[str, Any]) -> str:
            target_raw = str(raw_arguments.get("language") or "")
            tgt_code = lang_to_code(target_raw, default="")
            last_caller = state.caller_turns[-1] if state.caller_turns else ""
            if not can_switch_language(
                current_code=state.language_code,
                target_code=tgt_code,
                caller_text=last_caller,
                supported_languages=state.supported_languages,
                allow_switch=state.allow_language_switch,
                turn_index=len(state.caller_turns),
            ):
                return json.dumps({"ok": False, "reason": "language_switch_not_permitted", "active_language": state.language_name})
            tgt_name = code_to_lang(tgt_code)
            state.language_code = tgt_code
            state.language_name = tgt_name
            state.succeeded_tools.add("switch_language")
            await on_switch_language(tgt_code, tgt_name)
            return json.dumps({"ok": True, "active_language": tgt_name, "language_code": tgt_code})

        built.append(
            llm.function_tool(
                _switch_language,
                raw_schema={
                    "name": "switch_language",
                    "description": "Switch call language when explicitly requested by the caller.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "language": {"type": "string", "description": "Target language name or code (e.g. Telugu, English, Hindi)."}
                        },
                        "required": ["language"],
                    },
                },
            )
        )

    if "verify_caller" in preset and state.verification_enabled:
        async def _verify_caller(raw_arguments: dict[str, Any]) -> str:
            confirmed = bool(raw_arguments.get("confirmed", False))
            if confirmed:
                state.verified = True
                state.succeeded_tools.add("verify_caller")
            return json.dumps({"ok": confirmed, "verified": state.verified})

        built.append(
            llm.function_tool(
                _verify_caller,
                raw_schema={
                    "name": "verify_caller",
                    "description": "Mark caller identity verification confirmed or declined.",
                    "parameters": {
                        "type": "object",
                        "properties": {"confirmed": {"type": "boolean"}},
                        "required": ["confirmed"],
                    },
                },
            )
        )

    if "capture_field" in preset and tools_cfg.get("enable_capture_field", True):
        async def _capture_field(raw_arguments: dict[str, Any]) -> str:
            key = str(raw_arguments.get("key") or "").strip()
            val = raw_arguments.get("value")
            if not key:
                return json.dumps({"ok": False, "error": "key is required"})
            state.extracted_data[key] = val
            state.succeeded_tools.add("capture_field")
            return json.dumps({"ok": True, "captured": {key: val}})

        built.append(
            llm.function_tool(
                _capture_field,
                raw_schema={
                    "name": "capture_field",
                    "description": "Capture a structured fact confirmed by the caller.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                        },
                        "required": ["key", "value"],
                    },
                },
            )
        )

    if "transfer_call" in preset and control is not None:
        async def _transfer_call(raw_arguments: dict[str, Any]) -> str:
            dest = str(raw_arguments.get("destination") or tools_cfg.get("transfer_number") or "").strip()
            res = await control.request_transfer(state.call_id, destination=dest)
            if res.get("ok"):
                state.succeeded_tools.add("transfer_call")
                state.status = "transferred"
                state.outcome = state.outcome or "TRANSFERRED"
                state.finished = True
                await on_mark_finished()
            return json.dumps(res)

        built.append(
            llm.function_tool(
                _transfer_call,
                raw_schema={
                    "name": "transfer_call",
                    "description": "Transfer the caller to a human agent when requested or escalation is required.",
                    "parameters": {
                        "type": "object",
                        "properties": {"destination": {"type": "string"}},
                    },
                },
            )
        )

    # Dynamic webhook tools proxied strictly via Primary /internal/v1/worker/calls/{id}/tool-proxy
    if control is not None:
        for wt in tools_cfg.get("webhook_tools") or []:
            t_name = str(wt.get("name") or "").strip()
            if not t_name:
                continue
            params_schema = dict(wt.get("parameters") or {"type": "object", "properties": {}})
            t_desc = str(wt.get("description") or f"Execute {t_name}")

            def _make_proxy(name_bound: str):
                async def _proxy(raw_arguments: dict[str, Any]) -> str:
                    res = await control.tool_proxy(
                        state.call_id,
                        tool_name=name_bound,
                        args=dict(raw_arguments or {}),
                        state={
                            "language": state.language_name,
                            "verified": state.verified,
                            "extracted_data": state.extracted_data,
                        },
                    )
                    if res.get("ok", True) and not res.get("error"):
                        state.succeeded_tools.add(name_bound)
                    if isinstance(res.get("extracted_fields"), dict):
                        state.extracted_data.update(res["extracted_fields"])
                    if res.get("end_call"):
                        state.finished = True
                        await on_mark_finished()
                    return json.dumps(res)

                return _proxy

            built.append(
                llm.function_tool(
                    _make_proxy(t_name),
                    raw_schema={"name": t_name, "description": t_desc, "parameters": params_schema},
                )
            )

    # Collection-compat sandboxed custom Python tools (honors ctx.set_outcome!).
    for pt in tools_cfg.get("custom_python_tools") or []:
        t_name = str(pt.get("name") or "").strip()
        if not t_name:
            continue
        params_schema = dict(pt.get("parameters_schema") or pt.get("parameters") or {"type": "object", "properties": {}})
        t_desc = str(pt.get("description") or f"Execute custom tool {t_name}")

        def _make_py(defn: dict[str, Any], name_bound: str):
            async def _exec(raw_arguments: dict[str, Any]) -> str:
                ctx = ToolContext(
                    row=variables,
                    state={"language": state.language_name, "verified": state.verified, "extracted_data": state.extracted_data},
                    resolve_dns=resolve_dns_for_sandbox,
                )
                try:
                    out = await asyncio.to_thread(execute_python_tool, defn, dict(raw_arguments or {}), ctx)
                    state.succeeded_tools.add(name_bound)
                    if out.get("extracted_fields"):
                        state.extracted_data.update(out["extracted_fields"])
                    if out.get("pending_outcome"):
                        state.outcome = str(out["pending_outcome"].get("code") or state.outcome)
                    return json.dumps({"ok": True, **out})
                except Exception as exc:
                    return json.dumps({"ok": False, "error": str(exc)})

            return _exec

        built.append(
            llm.function_tool(
                _make_py(dict(pt), t_name),
                raw_schema={"name": t_name, "description": t_desc, "parameters": params_schema},
            )
        )

    # Always provide end_call when enabled (or legacy finish_call alias requested).
    if "end_call" in preset or "finish_call" in preset:
        async def _end_call(raw_arguments: dict[str, Any]) -> str:
            outcome = str(raw_arguments.get("outcome") or "").strip()
            ok, reason = evaluate_end_call_guard(state, outcome=outcome, claim_guards=claim_guards)
            if not ok:
                return json.dumps({"ok": False, "rejected": True, "reason": reason})
            state.outcome = outcome or state.outcome or "COMPLETED"
            for key, val in (raw_arguments or {}).items():
                if key != "outcome" and val not in (None, ""):
                    state.extracted_data[key] = val
            state.finished = True
            state.succeeded_tools.add("end_call")
            await on_mark_finished()
            return json.dumps({"ok": True, "closing": True, "outcome": state.outcome})

        built.append(
            llm.function_tool(
                _end_call,
                raw_schema={
                    "name": "end_call",
                    "description": "End the call cleanly after completing the goal or hearing a decline/goodbye.",
                    "parameters": end_call_schema,
                },
            )
        )

    return built
