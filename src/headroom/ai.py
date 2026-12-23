"""Strictly async OpenAI-backed AI endpoints (Mini Codex studio-copilot & post-call analyzer)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from typing import Any

import httpx

from .blueprint import format_calendar_anchor, normalize_blueprint, validate_blueprint
from .config import AiConfig, PricingConfig
from .platform_store import PlatformStore
from .usage import estimate_ai_cost_inr

_COPILOT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "update_agent_identity",
            "description": "Update agent identity, company name, persona, purpose, or business description.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spoken_company_name": {"type": "string"},
                    "agent_name": {"type": "string"},
                    "persona": {"type": "string"},
                    "purpose_summary": {"type": "string"},
                    "domain_type": {"type": "string"},
                    "description": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_greeting_and_verification",
            "description": "Set opening greeting template/translations and caller verification policy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "template": {"type": "string"},
                    "by_language": {"type": "object"},
                    "verification_enabled": {"type": "boolean"},
                    "verification_rule": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_orchestration_stages",
            "description": "Replace conversation orchestration stages.",
            "parameters": {
                "type": "object",
                "properties": {"stages": {"type": "array", "items": {"type": "object"}}},
                "required": ["stages"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_system_prompt",
            "description": "Update global_system_prompt and anti-premature-hangup policy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "global_system_prompt": {"type": "string"},
                    "anti_premature_hangup": {"type": "boolean"},
                    "min_pitch_turns": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_output_and_report_schema",
            "description": "Configure outcomes and structured extraction_fields.",
            "parameters": {
                "type": "object",
                "properties": {
                    "outcomes": {"type": "array", "items": {"type": "object"}},
                    "extraction_fields": {"type": "array", "items": {"type": "object"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "toggle_preset_tool",
            "description": "Enable or disable a built-in preset tool (switch_language, end_call, capture_field, transfer_call, verify_caller).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "enabled": {"type": "boolean"}},
                "required": ["name", "enabled"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_draft",
            "description": "Inspect the current Blueprint v2 draft JSON.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


class AiService:
    """Async httpx client for OpenAI chat completions with automatic usage_ledger recording."""

    def __init__(
        self,
        ai_config: AiConfig,
        pricing: PricingConfig,
        platform_store: PlatformStore,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = ai_config
        self.pricing = pricing
        self.pstore = platform_store
        self._injected_client = client
        self._client: httpx.AsyncClient | None = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.cfg.request_timeout_seconds)
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._injected_client is None:
            await self._client.aclose()
            self._client = None

    async def _chat_completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 2000,
        temperature: float = 0.2,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        api_key = os.getenv(self.cfg.openai_api_key_env, "").strip()
        if not api_key and self._injected_client is None:
            raise RuntimeError(f"Missing OpenAI API key in {self.cfg.openai_api_key_env!r}")
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_completion_tokens": max_tokens,
        }
        if model.startswith(("gpt-5", "gpt-6")):
            payload["reasoning_effort"] = "none"
        else:
            payload["temperature"] = temperature
        if tools:
            payload["tools"] = tools
        if response_format:
            payload["response_format"] = response_format

        headers = {"Authorization": f"Bearer {api_key or 'test-key'}", "Content-Type": "application/json"}
        resp = await self._get_client().post(f"{self.cfg.openai_base_url}/chat/completions", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        comp_details = usage.get("completion_tokens_details") or {}
        norm_usage = {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "cached_tokens": int(prompt_details.get("cached_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
            "reasoning_tokens": int(comp_details.get("reasoning_tokens") or 0),
        }
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        return msg, norm_usage

    def _apply_copilot_tool(self, draft: dict[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "inspect_draft":
            return draft
        if name == "update_agent_identity":
            ident = draft["identity"]
            for k in ("spoken_company_name", "agent_name", "persona", "purpose_summary", "domain_type", "description"):
                if k in args and args[k] is not None:
                    ident[k] = str(args[k])
            if "description" in args and args["description"] is not None:
                draft["description"] = str(args["description"])
            return {"ok": True, "identity": ident}
        if name == "update_greeting_and_verification":
            if "template" in args:
                draft["greeting"]["template"] = str(args["template"] or "")
            if isinstance(args.get("by_language"), dict):
                draft["greeting"]["by_language"].update(args["by_language"])
            if "verification_enabled" in args:
                draft["verification"]["enabled"] = bool(args["verification_enabled"])
            if "verification_rule" in args:
                draft["verification"]["rule"] = str(args["verification_rule"] or "")
            return {"ok": True}
        if name == "set_orchestration_stages":
            draft["orchestration"]["stages"] = list(args.get("stages") or [])
            return {"ok": True, "stage_count": len(draft["orchestration"]["stages"])}
        if name == "set_system_prompt":
            if "global_system_prompt" in args:
                draft["orchestration"]["global_system_prompt"] = str(args["global_system_prompt"] or "")
            if "anti_premature_hangup" in args:
                draft["orchestration"]["anti_premature_hangup"] = bool(args["anti_premature_hangup"])
            if "min_pitch_turns" in args:
                draft["orchestration"]["min_pitch_turns"] = int(args["min_pitch_turns"])
            return {"ok": True}
        if name == "set_output_and_report_schema":
            if isinstance(args.get("outcomes"), list):
                draft["output_schema"]["outcomes"] = args["outcomes"]
            if isinstance(args.get("extraction_fields"), list):
                draft["output_schema"]["extraction_fields"] = args["extraction_fields"]
            return {"ok": True}
        if name == "toggle_preset_tool":
            tname = str(args.get("name") or "").strip()
            enabled = bool(args.get("enabled", True))
            cur = list(draft["tools"].get("preset_tools") or [])
            if enabled and tname and tname not in cur:
                cur.append(tname)
            elif not enabled and tname in cur:
                cur.remove(tname)
            draft["tools"]["preset_tools"] = cur
            return {"ok": True, "preset_tools": cur}
        return {"ok": False, "error": f"Unknown tool {name!r}"}

    async def studio_copilot(self, *, app_id: str, tenant_id: str, body: dict[str, Any]) -> dict[str, Any]:
        model = str(body.get("model") or self.cfg.default_studio_model).strip()
        draft = normalize_blueprint(body.get("blueprint"))
        raw_messages = list(body.get("messages") or [])
        system_msg = {
            "role": "system",
            "content": (
                "You are Mini Codex, a voice agent architect helping admins edit a Blueprint v2 draft using "
                "the supplied tools. Make surgical updates, keep prompts concise and voice-friendly, and "
                "summarize what changed once done."
            ),
        }
        messages: list[dict[str, Any]] = [system_msg, *raw_messages]
        tool_calls_log: list[dict[str, Any]] = []
        totals = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
        reply = ""

        for _ in range(7):
            assistant_msg, usage = await self._chat_completion(
                model=model,
                messages=messages,
                tools=_COPILOT_TOOLS,
                max_tokens=2000,
            )
            for k in totals:
                totals[k] += usage[k]
            messages.append(assistant_msg)
            calls = assistant_msg.get("tool_calls") or []
            if not calls:
                reply = str(assistant_msg.get("content") or "")
                break
            for tc in calls:
                fn = tc.get("function") or {}
                t_name = str(fn.get("name") or "")
                try:
                    t_args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    t_args = {}
                out = self._apply_copilot_tool(draft, t_name, t_args)
                tool_calls_log.append({"name": t_name, "args": t_args, "result_ok": bool(out.get("ok", True))})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": json.dumps(out)})

        validated_draft = normalize_blueprint(deepcopy(draft))
        errors = validate_blueprint(validated_draft)
        cost_inr = estimate_ai_cost_inr(
            self.pricing,
            llm_input_tokens=totals["input_tokens"],
            llm_cached_tokens=totals["cached_tokens"],
            llm_output_tokens=totals["output_tokens"],
        )
        await asyncio.to_thread(
            self.pstore.record_ai_usage,
            app_id=app_id,
            tenant_id=tenant_id,
            call_id=None,
            kind="studio_copilot",
            model=model,
            llm_input_tokens=totals["input_tokens"],
            llm_cached_tokens=totals["cached_tokens"],
            llm_output_tokens=totals["output_tokens"],
            llm_reasoning_tokens=totals["reasoning_tokens"],
            estimated_cost_inr=cost_inr,
        )
        return {
            "reply": reply,
            "blueprint": validated_draft,
            "validation_errors": errors,
            "tool_calls": tool_calls_log,
            "usage": {**totals, "model": model, "estimated_cost_inr": cost_inr},
        }

    async def analyze_call(self, *, app_id: str, tenant_id: str, body: dict[str, Any]) -> dict[str, Any]:
        model = str(body.get("model") or self.cfg.default_analyzer_model).strip()
        transcript = list(body.get("transcript") or [])
        output_schema = dict(body.get("output_schema") or {})
        instructions = str(body.get("instructions") or "").strip()
        call_id = str(body.get("call_id") or "").strip() or None

        lines = []
        has_caller_speech = False
        for turn in transcript:
            speaker = str(turn.get("speaker") or "").strip().lower()
            who = turn.get("label") or turn.get("speaker") or "speaker"
            txt = str(turn.get("text") or "").strip()
            if not txt:
                continue
            if speaker in ("caller", "user", "customer") or (not speaker and str(who).lower() not in ("agent", "assistant", "ria", "bot")):
                has_caller_speech = True
            lines.append(f"{who}: {txt}")

        if not has_caller_speech:
            return {
                "outcome": "NO-RESPONSE",
                "intent": "no_caller_response",
                "summary": "Caller disconnected before responding.",
                "extracted_data": {},
                "usage": {
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "model": "deterministic",
                    "estimated_cost_inr": 0.0,
                },
            }

        raw_ref = str(body.get("reference_date") or "").strip()
        ref_now: datetime | None = None
        if raw_ref:
            try:
                parsed_ref = datetime.fromisoformat(raw_ref.replace("Z", "+00:00"))
                ref_now = parsed_ref if parsed_ref.tzinfo else parsed_ref.replace(tzinfo=timezone.utc)
            except ValueError:
                ref_now = None

        transcript_text = "\n".join(lines) or "(empty transcript)"
        calendar_anchor = format_calendar_anchor(now_utc=ref_now)

        prompt = (
            f"{calendar_anchor}\n\n"
            "Analyze this voice call transcript and return strictly valid JSON matching keys: "
            "outcome (string), intent (string), summary (string), extracted_data (object).\n"
            f"Schema guidance: {json.dumps(output_schema)}\n"
            + (f"Extra instructions: {instructions}\n" if instructions else "")
            + f"\nTranscript:\n{transcript_text}"
        )
        assistant_msg, usage = await self._chat_completion(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Return strictly valid JSON. Report ONLY facts explicitly stated in the caller's turns. "
                        "Never fabricate or infer outcomes such as already-paid, promise-to-pay, or disputes "
                        "unless the caller explicitly said so in the transcript. "
                        "If PROMISE-TO-PAY is in the schema and the caller explicitly stated a commitment to pay or do it "
                        "(e.g., 'I will pay', 'I'll do it', 'sare chestha', 'సరే చేస్తా', 'చేస్తాను', 'కడతాను', 'పంపిస్తాను', "
                        "'పేమెంట్ చేస్తాను', 'कर दूँगा', 'कर दूंगा', 'दे दूँगा', 'भर दूँगा', 'भेज दूँगा') "
                        "even without giving a specific date or before disconnecting, classify outcome as PROMISE-TO-PAY "
                        "and set promised_date to null — never fabricate a date. "
                        "NEVER classify bare acknowledgments or filler sounds WITHOUT a payment/action verb "
                        "(e.g., standalone 'हाँ', 'हम्म', 'hmm', 'అవును', 'సరే', 'ok', 'okay', 'thank you', 'hello') "
                        "or passive agreement with an agent assumption as PROMISE-TO-PAY; "
                        "use COMPLETED or CALL-LATER instead. "
                        "If the caller states they ALREADY paid part or all of the balance (e.g., '1 lakh ఇచ్చాము', "
                        "'paid on 17th', 'already sent', 'मैंने दे दिया'), ALWAYS capture the claimed paid amount, date/method, "
                        "and remaining balance in notes and summary; never treat a past payment report or a question "
                        "(e.g., 'మొత్తం ఇవ్వాలా?', 'do I pay the full amount?') as PROMISE-TO-PAY. "
                        "Use ALREADY-PAID if claiming the full balance was paid; if only part was paid with no clear "
                        "new commitment for the remainder, use CALL-LATER or COMPLETED."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            max_tokens=1200,
            response_format={"type": "json_object"},
        )
        raw_content = str(assistant_msg.get("content") or "{}")
        try:
            loaded = json.loads(raw_content)
            parsed = loaded if isinstance(loaded, dict) else {"outcome": "", "intent": "", "summary": raw_content[:500], "extracted_data": {}}
        except json.JSONDecodeError:
            parsed = {"outcome": "", "intent": "", "summary": raw_content[:500], "extracted_data": {}}

        raw_extra = parsed.get("extracted_data")
        extracted_data = dict(raw_extra) if isinstance(raw_extra, dict) else {}

        cost_inr = estimate_ai_cost_inr(
            self.pricing,
            llm_input_tokens=usage["input_tokens"],
            llm_cached_tokens=usage["cached_tokens"],
            llm_output_tokens=usage["output_tokens"],
        )
        await asyncio.to_thread(
            self.pstore.record_ai_usage,
            app_id=app_id,
            tenant_id=tenant_id,
            call_id=call_id,
            kind="analyze_call",
            model=model,
            llm_input_tokens=usage["input_tokens"],
            llm_cached_tokens=usage["cached_tokens"],
            llm_output_tokens=usage["output_tokens"],
            llm_reasoning_tokens=usage["reasoning_tokens"],
            estimated_cost_inr=cost_inr,
        )
        return {
            "outcome": str(parsed.get("outcome") or ""),
            "intent": str(parsed.get("intent") or ""),
            "summary": str(parsed.get("summary") or ""),
            "extracted_data": extracted_data,
            "usage": {**usage, "model": model, "estimated_cost_inr": cost_inr},
        }
