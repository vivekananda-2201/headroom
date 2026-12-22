"""Unified Blueprint v2 tool registry: built-ins, proxied webhooks, and hardened python_sandbox."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any, Awaitable, Callable

log = logging.getLogger("headroom.worker.tools")

from headroom.blueprint import claim_guards_by_outcome, code_to_lang, lang_to_code
from headroom.sandbox import ToolContext, execute_python_tool
from headroom.worker.control_client import WorkerControlClient
from headroom.worker.evidence import has_closing_thanks, is_passive_invitation, looks_like_question, missing_claimed_tool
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
    auto_detect_language_switch: bool = False
    entity_words: set[str] = field(default_factory=set)
    anti_premature_hangup: bool = True
    min_pitch_turns: int = 1
    has_opening: bool = False
    verification_enabled: bool = False
    verification_skip_on_short_yes: bool = False
    verification_note: str = ""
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
    last_turn_spoke: bool = False


_STATE_ONLY_TOOLS = frozenset({"verify_caller", "capture_field", "switch_language", "end_call", "finish_call"})


def _parse_tool_output(fnc_out: Any) -> dict[str, Any]:
    raw = getattr(fnc_out, "output", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def should_cancel_tool_reply(
    function_calls: Any,
    function_call_outputs: Any,
    *,
    spoke_text: bool,
    single_turn_enabled: bool = True,
    last_agent_text: str = "",
) -> bool:
    """Suppress redundant Round-2 LLM call ONLY when Round 1 already emitted spoken text.

    Never cancels Round 2 when `switch_language` succeeded, when a non-state webhook tool ran,
    or when `end_call` fired without an actual closing thank-you/goodbye in `last_agent_text`.
    """
    calls = list(function_calls or ())
    if not calls or not spoke_text:
        return False
    if not single_turn_enabled:
        return any(
            str(getattr(fc, "name", "") or "") in ("end_call", "finish_call")
            and (not last_agent_text or has_closing_thanks(last_agent_text))
            for fc in calls
        )
    outputs = list(function_call_outputs or ())
    for idx, fc in enumerate(calls):
        name = str(getattr(fc, "name", "") or "")
        if name not in _STATE_ONLY_TOOLS:
            return False
        if name in ("end_call", "finish_call") and last_agent_text and not has_closing_thanks(last_agent_text):
            return False
        parsed = _parse_tool_output(outputs[idx]) if idx < len(outputs) else {}
        if name == "switch_language" and (parsed.get("ok") is True or parsed.get("switched") is True):
            return False
        if name == "verify_caller" and parsed.get("verified") is False:
            if not any(str(getattr(other, "name", "") or "") in ("end_call", "finish_call") for other in calls):
                return False
    return True


_SOFT_COMPLETION_OUTCOMES = frozenset(
    {"COMPLETED", "INFORMATION_PROVIDED", "GENERAL_INQUIRY", "INTERESTED", "SUMMARY_ONLY"}
)
_EXPLICIT_CLOSING_RE = re.compile(
    r"(?:\b(?:bye|goodbye|good\s+bye|bye\s+bye|nothing\s+else|that'?s\s+all|that\s+is\s+all|"
    r"i'?m\s+done|we'?re\s+done|all\s+good\s+bye|no\s+more\s+questions?|hang\s+up|disconnect|"
    r"end\s+the\s+call|talk\s+later|have\s+a\s+(?:good|nice)\s+day)\b|"
    r"ఉంటాను|ఉంటానండి|ఉంటానండీ|ఇంకేం\s*లేదు|ఇంకేమీ\s*లేదు|ఏమీ\s*వద్దు|ఇంక\s*చాలు|చాలండీ|బై|"
    r"बस\s*इतना|कुछ\s*और\s*नहीं|और\s*कुछ\s*नहीं|रखता\s*हूँ|रखती\s*हूँ|बाय|"
    r"ಇನ್ನೇನಿಲ್ಲ|ಸಾಕು|ಇಡ್ತೀನಿ|ಬಾಯ್|"
    r"வேற\s*ஒண்ணுமில்லை|போதும்|வைக்கிறேன்|"
    r"വേറെ\s*ഒന്നുമില്ല|മതി|വെക്കുന്നു)",
    re.IGNORECASE,
)
_CALLER_QUESTION_RE = re.compile(
    r"(\?|\b(?:tell\s+me|what|which|how|when|where|why|can\s+you|could\s+you|do\s+you|want\s+to\s+buy|need)\b|"
    r"చెప్పు|చెప్పండి|చెప్తారా|మాట్లాడుతారా|మాట్లాడగలరా|అవైలబుల్|ఉన్నాయా|కావాలి|కొందాం|ఏ\s+పార్ట్స్|"
    r"बताइए|बताओ|बोलेंगे|बोल\s*सकते|चाहिए|क्या|कौन)",
    re.IGNORECASE,
)


def caller_explicitly_closing(recent_turns: list[str]) -> bool:
    """Return True only on clear caller closing/goodbye intent — never on bare 'Thank you.' or 'OK.'."""
    for raw in recent_turns[-2:]:
        text = str(raw or "").strip()
        if text and _EXPLICIT_CLOSING_RE.search(text):
            return True
    return False


def evaluate_end_call_guard(
    state: CallRuntimeState,
    *,
    outcome: str,
    claim_guards: dict[str, set[str]],
) -> tuple[bool, str]:
    """Enforce anti-premature-hangup, caller-closing intent, question-wait, and claim-guard gates."""
    if not state.caller_turns:
        return False, "Wait for the caller to speak at least once before ending the call."

    norm_out = str(outcome or "").strip().upper()
    last_agent = state.agent_turns[-1] if state.agent_turns else ""
    last_caller = state.caller_turns[-1] if state.caller_turns else ""
    substantive_agent_turns = max(0, len(state.agent_turns) - (1 if state.has_opening else 0))

    if state.anti_premature_hangup:
        if state.verification_enabled and not state.verified and substantive_agent_turns == 0:
            return False, "Complete caller verification and deliver the call purpose first."
        if substantive_agent_turns < state.min_pitch_turns and (not last_agent or is_passive_invitation(last_agent)):
            return False, "Do NOT hang up yet — deliver a substantive answer and ask one brief follow-up question."
        if (
            last_agent
            and looks_like_question(last_agent)
            and len(state.caller_turns) < substantive_agent_turns
            and not _EXPLICIT_CLOSING_RE.search(last_caller)
        ):
            return False, "Wait for the caller to answer your last question before ending the call."

        # Neutral/soft outcomes must NEVER disconnect mid-conversation (e.g. after 1 answer or bare "Thank you.").
        if norm_out in _SOFT_COMPLETION_OUTCOMES:
            if _CALLER_QUESTION_RE.search(last_caller) and not _EXPLICIT_CLOSING_RE.search(last_caller):
                return (
                    False,
                    "Do NOT hang up — the caller just asked a question or stated a need. Answer helpfully and continue.",
                )
            if not caller_explicitly_closing(state.caller_turns):
                return (
                    False,
                    "Do NOT hang up yet — the caller has not said goodbye or finished. Keep helping naturally and ask one brief follow-up question.",
                )

    missing = missing_claimed_tool(
        outcome=outcome,
        succeeded_tools=state.succeeded_tools,
        claim_guards=claim_guards,
    )
    if missing:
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
                auto_detect=state.auto_detect_language_switch,
                entity_words=state.entity_words,
                recent_caller_turns=state.caller_turns,
            ):
                return json.dumps({"ok": False, "switched": False, "reason": "language_switch_not_permitted", "active_language": state.language_name})
            tgt_name = code_to_lang(tgt_code)
            state.language_code = tgt_code
            state.language_name = tgt_name
            state.succeeded_tools.add("switch_language")
            await on_switch_language(tgt_code, tgt_name)
            return json.dumps({"ok": True, "switched": True, "active_language": tgt_name, "language_code": tgt_code})

        switch_desc = (
            "Switch call language smoothly to match the caller's spoken language (no need to ask first)."
            if state.auto_detect_language_switch
            else "Switch call language when explicitly requested by the caller."
        )
        built.append(
            llm.function_tool(
                _switch_language,
                raw_schema={
                    "name": "switch_language",
                    "description": switch_desc,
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
            note = str(raw_arguments.get("note") or "").strip()
            if note and not state.verification_note:
                state.verification_note = note
                state.extracted_data.setdefault("verification_note", note)
            if confirmed:
                state.verified = True
                state.succeeded_tools.add("verify_caller")
            return json.dumps({"ok": confirmed, "verified": state.verified, "note": state.verification_note})

        built.append(
            llm.function_tool(
                _verify_caller,
                raw_schema={
                    "name": "verify_caller",
                    "description": "Mark caller identity verification confirmed or declined.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "confirmed": {"type": "boolean"},
                            "note": {"type": "string", "description": "Optional brief verification note."},
                        },
                        "required": ["confirmed"],
                    },
                },
            )
        )

    if "capture_field" in preset and tools_cfg.get("enable_capture_field", True):
        async def _capture_field(raw_arguments: dict[str, Any]) -> str:
            captured: dict[str, Any] = {}
            updates = raw_arguments.get("updates")
            if isinstance(updates, list):
                for entry in updates:
                    if not isinstance(entry, dict):
                        continue
                    k = str(entry.get("field_key") or entry.get("key") or "").strip()
                    v = entry.get("field_value") if "field_value" in entry else entry.get("value")
                    if k:
                        state.extracted_data[k] = v
                        captured[k] = v
            key = str(raw_arguments.get("key") or raw_arguments.get("field_key") or "").strip()
            if key:
                val = raw_arguments.get("value") if "value" in raw_arguments else raw_arguments.get("field_value")
                state.extracted_data[key] = val
                captured[key] = val
            if not captured:
                return json.dumps({"ok": False, "error": "Provide key/value or updates[] with field_key/field_value"})
            state.succeeded_tools.add("capture_field")
            return json.dumps({"ok": True, "captured": captured})

        built.append(
            llm.function_tool(
                _capture_field,
                raw_schema={
                    "name": "capture_field",
                    "description": "Capture one or more structured facts confirmed by the caller.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {"type": "string"},
                            "value": {"type": "string"},
                            "updates": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "field_key": {"type": "string"},
                                        "field_value": {"type": "string"},
                                    },
                                    "required": ["field_key", "field_value"],
                                },
                            },
                        },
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
                log.info("end_call REJECTED on %s outcome=%s reason=%s", state.call_id, outcome, reason)
                return json.dumps({"ok": False, "rejected": True, "reason": reason})
            state.outcome = outcome or state.outcome or "COMPLETED"
            for key, val in (raw_arguments or {}).items():
                if key != "outcome" and val not in (None, ""):
                    state.extracted_data[key] = val
            state.finished = True
            state.succeeded_tools.add("end_call")
            log.info("end_call ACCEPTED on %s outcome=%s", state.call_id, state.outcome)
            await on_mark_finished()
            return json.dumps({"ok": True, "closing": True, "outcome": state.outcome})

        built.append(
            llm.function_tool(
                _end_call,
                raw_schema={
                    "name": "end_call",
                    "description": (
                        "End the call ONLY after delivering a brief confirmation and warm thank-you/goodbye sentence "
                        "in the active language, when the caller explicitly says goodbye / nothing else needed, "
                        "opts out (DNC), declines clearly, or completes a confirmed closing. "
                        "NEVER call after a single greeting, company overview, or bare 'Thank you'/'Okay'."
                    ),
                    "parameters": end_call_schema,
                },
            )
        )

    return built
