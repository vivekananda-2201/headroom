"""Blueprint v2 normalizer, validator, prompt compiler, and end_call schema builder.

Accepts both legacy Collection 015_agent_studio.sql snapshots (auto-upgraded cleanly
in memory to schema_version=2) and native Blueprint v2 definitions.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import re
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

_VAR_TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}|\{\s*([a-zA-Z0-9_.-]+)\s*\}")

DEFAULT_PRESET_TOOLS = ["switch_language", "end_call"]

DEFAULT_VOICE_AND_MODEL: dict[str, Any] = {
    "default_language": "Telugu",
    "supported_languages": ["Telugu", "English", "Hindi"],
    "allow_language_switch": True,
    "auto_detect_language_switch": False,
    "allow_interrupt_opening": True,
    "noise_cancellation": "neural",
    "neural_noise_strength": 0.25,
    "llm_model": "gpt-5.4-mini",
    "service_tier": "priority",
    "reasoning_effort": "none",
    "temperature": 0.3,
    "max_completion_tokens": 220,
    "tts_provider": "smallest",
    "tts_voice": "",
    "tts_model": "lightning_v3.1_pro",
    "tts_sample_rate": 24000,
    "tts_speed": 1.0,
    "tts_max_buffer_ms": 3000,
    "tts_use_continuations": True,
    "tts_first_clause_chars": 60,
    "stt_provider": "smallest",
    "stt_model": "pulse",
    "pulse_language": "indic",
    "stt_keywords": [],
    "openai_stt_prefix_ms": 250,
    "openai_stt_silence_ms": 280,
    "pulse_endpointing_ms": 300,
    "auto_gain_control": False,
    "vad_preset": "noisy_india",
    "vad_min_silence": 0.30,
    "vad_min_speech": 0.15,
    "vad_threshold": 0.60,
    "vad_deactivation_threshold": 0.42,
    "vad_prefix_padding_s": 0.30,
    "endpointing_min_delay": 0.05,
    "endpointing_max_delay": 0.70,
    "interrupt_min_seconds": 0.50,
    "interrupt_min_words": 2,
    "resume_false_interruption": True,
    "false_interruption_timeout": 1.0,
    "user_away_timeout": 14.0,
    "preemptive_generation": True,
    "preemptive_tts": True,
    "parallel_tool_calls": True,
}

DEFAULT_BY_LANGUAGE_GREETINGS: dict[str, str] = {
    "te": "నమస్కారం! నేను {agent_name}, {company_name} నుండి మాట్లాడుతున్నాను.",
    "en": "Hello! This is {agent_name} speaking from {company_name}.",
    "hi": "नमस्ते! मैं {agent_name}, {company_name} से बोल रही हूँ।",
    "kn": "ನಮಸ್ಕಾರ! ನಾನು {agent_name}, {company_name} ಇಂದ ಮಾತನಾಡುತ್ತಿದ್ದೇನೆ.",
    "ta": "வணக்கம்! நான் {agent_name}, {company_name} இல் இருந்து பேசுகிறேன்.",
    "ml": "നമസ്കാരം! ഞാൻ {agent_name}, {company_name} ൽ നിന്നാണ് സംസാരിക്കുന്നത്.",
}

LANG_NAME_TO_CODE: dict[str, str] = {
    "telugu": "te",
    "te": "te",
    "english": "en",
    "en": "en",
    "hindi": "hi",
    "hi": "hi",
    "kannada": "kn",
    "kn": "kn",
    "tamil": "ta",
    "ta": "ta",
    "malayalam": "ml",
    "ml": "ml",
}

CODE_TO_LANG_NAME: dict[str, str] = {
    "te": "Telugu",
    "en": "English",
    "hi": "Hindi",
    "kn": "Kannada",
    "ta": "Tamil",
    "ml": "Malayalam",
}

_BLUEPRINT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "schema_version": {"type": "integer", "enum": [2]},
        "direction": {"type": "string", "enum": ["inbound", "outbound"]},
        "description": {"type": "string"},
        "caller_history_prompt": {"type": "string"},
        "labels": {
            "type": "object",
            "properties": {
                "caller_label": {"type": "string", "minLength": 1},
                "agent_label": {"type": "string", "minLength": 1},
            },
        },
        "identity": {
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
        "voice_and_model": {
            "type": "object",
            "properties": {
                "default_language": {"type": "string"},
                "supported_languages": {"type": "array", "items": {"type": "string"}},
                "allow_language_switch": {"type": "boolean"},
                "auto_detect_language_switch": {"type": "boolean"},
                "allow_interrupt_opening": {"type": "boolean"},
                "noise_cancellation": {"type": "string", "enum": ["off", "webrtc", "neural"]},
                "neural_noise_strength": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "llm_model": {"type": "string", "minLength": 1},
                "service_tier": {"type": "string"},
                "reasoning_effort": {"type": "string", "enum": ["none", "minimal", "low", "medium", "high"]},
                "temperature": {"type": "number", "minimum": 0.0, "maximum": 2.0},
                "max_completion_tokens": {"type": "integer", "minimum": 16, "maximum": 4096},
                "tts_provider": {"type": "string"},
                "tts_voice": {"type": "string"},
                "tts_model": {"type": "string"},
                "tts_sample_rate": {"type": "integer", "enum": [8000, 16000, 24000]},
                "tts_speed": {"type": "number", "minimum": 0.5, "maximum": 2.0},
                "tts_max_buffer_ms": {"type": "integer", "minimum": 0, "maximum": 5000},
                "tts_use_continuations": {"type": "boolean"},
                "tts_first_clause_chars": {"type": "integer", "minimum": 15, "maximum": 120},
                "stt_provider": {"type": "string", "enum": ["openai", "smallest", "smallestai", "pulse"]},
                "stt_model": {"type": "string"},
                "pulse_language": {"type": "string", "minLength": 1},
                "pulse_endpointing_ms": {"type": "integer", "minimum": 100, "maximum": 1000},
                "openai_stt_prefix_ms": {"type": "integer", "minimum": 100, "maximum": 800},
                "openai_stt_silence_ms": {"type": "integer", "minimum": 40, "maximum": 600},
                "preemptive_generation": {"type": "boolean"},
                "preemptive_tts": {"type": "boolean"},
                "parallel_tool_calls": {"type": "boolean"},
                "auto_gain_control": {"type": "boolean"},
                "vad_preset": {"type": "string", "enum": ["fast", "balanced", "patient", "noisy_india", "custom"]},
                "vad_min_silence": {"type": "number", "minimum": 0.25, "maximum": 1.5},
                "vad_min_speech": {"type": "number", "minimum": 0.12, "maximum": 0.8},
                "vad_threshold": {"type": "number", "minimum": 0.3, "maximum": 0.95},
                "vad_deactivation_threshold": {"type": "number", "minimum": 0.2, "maximum": 0.85},
                "vad_prefix_padding_s": {"type": "number", "minimum": 0.1, "maximum": 0.8},
                "endpointing_min_delay": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "endpointing_max_delay": {"type": "number", "minimum": 0.3, "maximum": 3.5},
                "interrupt_min_seconds": {"type": "number", "minimum": 0.2, "maximum": 2.0},
                "resume_false_interruption": {"type": "boolean"},
                "false_interruption_timeout": {"type": "number", "minimum": 0.4, "maximum": 3.0},
                "user_away_timeout": {"type": "number", "minimum": 3.0, "maximum": 60.0},
                "interrupt_min_words": {"type": "integer", "minimum": 0, "maximum": 10},
            },
        },
        "verification": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean"},
                "rule": {"type": "string"},
                "skip_on_short_yes": {"type": "boolean"},
            },
        },
        "greeting": {
            "type": "object",
            "properties": {
                "template": {"type": "string"},
                "by_language": {"type": "object"},
            },
        },
        "orchestration": {
            "type": "object",
            "properties": {
                "global_system_prompt": {"type": "string"},
                "prompt_variables": {"type": "object"},
                "anti_premature_hangup": {"type": "boolean"},
                "min_pitch_turns": {"type": "integer", "minimum": 0, "maximum": 10},
                "single_turn_state_tools": {"type": "boolean"},
                "stages": {"type": "array"},
            },
        },
        "tools": {
            "type": "object",
            "properties": {
                "preset_tools": {"type": "array", "items": {"type": "string"}},
                "webhook_tools": {"type": "array"},
                "custom_python_tools": {"type": "array"},
                "custom_tool_ids": {"type": "array", "items": {"type": "string"}},
                "enable_capture_field": {"type": "boolean"},
                "transfer_number": {"type": "string"},
            },
        },
        "csv_schema": {"type": "object"},
        "output_schema": {
            "type": "object",
            "properties": {
                "outcomes": {"type": "array"},
                "extraction_fields": {"type": "array"},
                "kpi_cards": {"type": "array"},
                "report_columns": {"type": "array"},
            },
        },
    },
}

_VALIDATOR = Draft202012Validator(_BLUEPRINT_SCHEMA)


def lang_to_code(raw: str | None, default: str = "te") -> str:
    if not raw:
        return default
    return LANG_NAME_TO_CODE.get(str(raw).strip().lower(), default)


def code_to_lang(raw: str | None, default: str = "Telugu") -> str:
    if not raw:
        return default
    code = lang_to_code(raw, default="")
    return CODE_TO_LANG_NAME.get(code, str(raw).strip() or default)


def normalize_claim_guards(raw: Any) -> list[str]:
    """Normalize requires_claim_guard (list/tuple/set, str, bool, or None) to outcome code list."""
    if raw is None or isinstance(raw, bool):
        return []
    if isinstance(raw, str):
        code = raw.strip().upper()
        return [code] if code else []
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        for item in raw:
            code = str(item).strip().upper()
            if code and code not in out:
                out.append(code)
        return out
    return []


def _normalize_tool_entry(entry: dict[str, Any]) -> dict[str, Any]:
    out = dict(entry)
    out["requires_claim_guard"] = normalize_claim_guards(out.get("requires_claim_guard"))
    return out


def normalize_blueprint(
    raw: dict[str, Any] | None,
    *,
    direction: str | None = None,
    tool_webhooks: list[dict[str, Any]] | None = None,
    caller_history_prompt: str | None = None,
) -> dict[str, Any]:
    """Upgrade a legacy 015_agent_studio.sql snapshot or partial v2 blueprint into canonical Blueprint v2."""
    src = deepcopy(raw) if isinstance(raw, dict) else {}

    identity_src = dict(src.get("identity") or {})
    description = str(src.get("description") or identity_src.get("description") or "").strip()
    identity = {
        "spoken_company_name": str(identity_src.get("spoken_company_name") or "").strip(),
        "agent_name": str(identity_src.get("agent_name") or "Assistant").strip() or "Assistant",
        "persona": str(identity_src.get("persona") or "Warm, respectful, concise voice assistant").strip(),
        "purpose_summary": str(identity_src.get("purpose_summary") or "").strip(),
        "domain_type": str(identity_src.get("domain_type") or "general").strip().lower() or "general",
        "description": description,
    }

    labels_src = dict(src.get("labels") or {})
    labels = {
        "caller_label": str(labels_src.get("caller_label") or "Customer").strip() or "Customer",
        "agent_label": str(labels_src.get("agent_label") or identity["agent_name"]).strip() or "Assistant",
    }

    vm = deepcopy(DEFAULT_VOICE_AND_MODEL)
    vm_src = dict(src.get("voice_and_model") or {})
    for key, val in vm_src.items():
        if val is not None:
            vm[key] = val
    # Reconcile (stt_provider, stt_model) so partial/legacy snapshots never mix e.g. openai + pulse.
    has_prov = vm_src.get("stt_provider") not in (None, "")
    has_model = vm_src.get("stt_model") not in (None, "")
    prov = str(vm.get("stt_provider") or "").strip().lower()
    model = str(vm.get("stt_model") or "").strip()
    if prov == "pulse":
        prov = "smallest"
        vm["stt_provider"] = "smallest"
    if has_prov and not has_model:
        vm["stt_model"] = "gpt-transcribe" if prov == "openai" else "pulse"
    elif has_model and not has_prov:
        if model.lower() == "pulse":
            vm["stt_provider"] = "smallest"
        elif model.lower().startswith("gpt-"):
            vm["stt_provider"] = "openai"
    if not isinstance(vm.get("supported_languages"), list) or not vm["supported_languages"]:
        vm["supported_languages"] = [str(vm.get("default_language") or "English"), "English"]
    if not isinstance(vm.get("stt_keywords"), list):
        vm["stt_keywords"] = []
    # livekit-agents TurnDetector requires min_silence_duration >= 0.25s.
    try:
        vm["vad_min_silence"] = max(0.25, float(vm.get("vad_min_silence") or 0.30))
    except (TypeError, ValueError):
        vm["vad_min_silence"] = 0.30

    ver_src = dict(src.get("verification") or {})
    verification = {
        "enabled": bool(ver_src.get("enabled", False)),
        "rule": str(ver_src.get("rule") or "").strip(),
        "skip_on_short_yes": bool(ver_src.get("skip_on_short_yes", True)),
    }

    greet_src = dict(src.get("greeting") or {})
    by_lang = {
        lang_to_code(str(k), default=str(k).strip().lower()): str(v)
        for k, v in (greet_src.get("by_language") or {}).items()
        if str(v or "").strip()
    }
    greeting = {
        "template": str(greet_src.get("template") or "").strip(),
        "by_language": by_lang,
    }

    orch_src = dict(src.get("orchestration") or {})
    stages = [dict(s) for s in (orch_src.get("stages") or []) if isinstance(s, dict)]
    raw_pv = orch_src.get("prompt_variables")
    # Legacy Collection snapshots declare prompt_variables as a list of token names; runtime values arrive in `variables`.
    prompt_variables = dict(raw_pv) if isinstance(raw_pv, dict) else {}
    orchestration = {
        "global_system_prompt": str(orch_src.get("global_system_prompt") or "").strip(),
        "prompt_variables": prompt_variables,
        "anti_premature_hangup": bool(orch_src.get("anti_premature_hangup", True)),
        "min_pitch_turns": int(orch_src.get("min_pitch_turns", 1) or 0),
        "single_turn_state_tools": bool(orch_src.get("single_turn_state_tools", True)),
        "stages": stages,
    }

    tools_src = dict(src.get("tools") or {})
    preset_raw = tools_src.get("preset_tools")
    preset_tools = [str(t).strip() for t in (preset_raw if isinstance(preset_raw, list) else DEFAULT_PRESET_TOOLS) if str(t).strip()]
    # Normalize Collection's legacy preset name finish_call -> end_call cleanly without dropping it.
    if "finish_call" in preset_tools and "end_call" not in preset_tools:
        preset_tools.append("end_call")

    webhook_tools: list[dict[str, Any]] = [
        _normalize_tool_entry(t) for t in (tools_src.get("webhook_tools") or []) if isinstance(t, dict) and t.get("name")
    ]
    if tool_webhooks:
        by_name = {str(t["name"]): t for t in webhook_tools}
        for tw in tool_webhooks:
            if isinstance(tw, dict) and tw.get("name"):
                name = str(tw["name"])
                merged = dict(by_name.get(name, {}))
                merged.update(tw)
                by_name[name] = _normalize_tool_entry(merged)
        webhook_tools = list(by_name.values())

    tools = {
        "preset_tools": preset_tools,
        "webhook_tools": webhook_tools,
        "custom_python_tools": [
            dict(t) for t in (tools_src.get("custom_python_tools") or []) if isinstance(t, dict) and t.get("name")
        ],
        "custom_tool_ids": [str(x) for x in (tools_src.get("custom_tool_ids") or []) if str(x).strip()],
        "enable_capture_field": bool(tools_src.get("enable_capture_field", True)),
        "transfer_number": str(tools_src.get("transfer_number") or "").strip(),
    }

    out_src = dict(src.get("output_schema") or {})
    output_schema = {
        "outcomes": [dict(o) for o in (out_src.get("outcomes") or []) if isinstance(o, dict) and o.get("code")],
        "extraction_fields": [dict(f) for f in (out_src.get("extraction_fields") or []) if isinstance(f, dict) and f.get("key")],
        "kpi_cards": [dict(k) for k in (out_src.get("kpi_cards") or []) if isinstance(k, dict)],
        "report_columns": [dict(c) for c in (out_src.get("report_columns") or []) if isinstance(c, dict)],
    }

    csv_src = dict(src.get("csv_schema") or {})
    csv_schema = {
        "allow_extra_columns": bool(csv_src.get("allow_extra_columns", True)),
        "missing_value_policy": str(csv_src.get("missing_value_policy") or "omit"),
        "columns": [dict(c) for c in (csv_src.get("columns") or []) if isinstance(c, dict)],
    }

    resolved_direction = str(direction or src.get("direction") or "outbound").strip().lower()
    if resolved_direction not in ("inbound", "outbound"):
        resolved_direction = "outbound"

    resolved_history = str(
        caller_history_prompt if caller_history_prompt is not None else (src.get("caller_history_prompt") or "")
    ).strip()

    return {
        "schema_version": 2,
        "direction": resolved_direction,
        "description": description,
        "caller_history_prompt": resolved_history,
        "labels": labels,
        "identity": identity,
        "voice_and_model": vm,
        "verification": verification,
        "greeting": greeting,
        "orchestration": orchestration,
        "tools": tools,
        "csv_schema": csv_schema,
        "output_schema": output_schema,
    }


def validate_blueprint(blueprint: dict[str, Any]) -> list[str]:
    """Validate a Blueprint v2 dictionary; return list of human-readable errors."""
    errors: list[str] = []
    try:
        for err in sorted(_VALIDATOR.iter_errors(blueprint), key=lambda e: list(e.path)):
            path = ".".join(str(p) for p in err.path) or "$"
            errors.append(f"{path}: {err.message}")
    except ValidationError as exc:
        errors.append(str(exc))
    vm = blueprint.get("voice_and_model") if isinstance(blueprint, dict) else None
    if isinstance(vm, dict):
        prov = str(vm.get("stt_provider") or "").strip().lower()
        model = str(vm.get("stt_model") or "").strip().lower()
        if prov == "openai" and model == "pulse":
            errors.append("voice_and_model.stt_model: 'pulse' is incompatible with stt_provider='openai'")
        if prov in ("smallest", "smallestai", "pulse") and model.startswith("gpt-"):
            errors.append(f"voice_and_model.stt_model: {model!r} is incompatible with stt_provider={prov!r}")
    return errors


def interpolate_template(template: str, variables: dict[str, Any]) -> str:
    """Replace {var} and {{var}} tokens safely without failing on missing keys."""
    if not template:
        return ""
    lookup = {str(k): "" if v is None else str(v) for k, v in (variables or {}).items()}

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1) or match.group(2) or ""
        return lookup.get(key, match.group(0))

    return _VAR_TOKEN_RE.sub(_sub, template)


def has_custom_greeting(blueprint: dict[str, Any], language: str | None = None) -> bool:
    """True if blueprint defines either greeting.template or greeting.by_language for active language."""
    greet = blueprint.get("greeting") or {}
    if str(greet.get("template") or "").strip():
        return True
    by_lang = greet.get("by_language") or {}
    code = lang_to_code(language or (blueprint.get("voice_and_model") or {}).get("default_language"), default="en")
    if str(by_lang.get(code) or "").strip():
        return True
    return any(str(v or "").strip() for v in by_lang.values())


def resolve_opening_text(
    blueprint: dict[str, Any],
    language: str | None = None,
    variables: dict[str, Any] | None = None,
) -> str:
    """Render the opening greeting honoring greeting.by_language even when greeting.template is empty."""
    vm = blueprint.get("voice_and_model") or {}
    ident = blueprint.get("identity") or {}
    greet = blueprint.get("greeting") or {}
    merged_vars: dict[str, Any] = {
        **(blueprint.get("orchestration") or {}).get("prompt_variables", {}),
        **(variables or {}),
    }
    merged_vars.setdefault("agent_name", ident.get("agent_name") or "Assistant")
    merged_vars.setdefault("company_name", ident.get("spoken_company_name") or merged_vars.get("company_name") or "our team")
    merged_vars.setdefault("company", merged_vars.get("company_name") or "our team")

    code = lang_to_code(language or vm.get("default_language"), default="en")
    by_lang = greet.get("by_language") or {}
    template = (
        str(by_lang.get(code) or "").strip()
        or str(greet.get("template") or "").strip()
        or DEFAULT_BY_LANGUAGE_GREETINGS.get(code, DEFAULT_BY_LANGUAGE_GREETINGS["en"])
    )
    return interpolate_template(template, merged_vars).strip()


_IST = timezone(timedelta(hours=5, minutes=30))


def format_calendar_anchor(now_utc: datetime | None = None, tz_name: str = "Asia/Kolkata") -> str:
    """Return a concise IST date + 14-day lookup table so LLMs resolve relative dates cleanly."""
    if now_utc is None:
        ref = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        ref = now_utc.replace(tzinfo=timezone.utc)
    else:
        ref = now_utc
    now_local = ref.astimezone(_IST)
    today = now_local.date()
    end_of_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    upcoming: list[str] = []
    for offset in range(1, 15):
        d = today + timedelta(days=offset)
        tag = (
            "tomorrow"
            if offset == 1
            else ("day after tomorrow" if offset == 2 else ("+1 week" if offset == 7 else f"+{offset}d"))
        )
        upcoming.append(f"{d.strftime('%a')} {d.isoformat()} ({tag})")
    return (
        f"Current Date & Time ({tz_name}): {today.strftime('%A')}, {today.isoformat()}, {now_local.strftime('%I:%M %p')}.\n"
        f"Calendar Reference: today={today.isoformat()}, month_end={end_of_month.isoformat()}, "
        + ", ".join(upcoming)
        + ".\n"
        "Relative Date Rule: Whenever the caller gives a relative date or timeframe "
        "(e.g., today, tomorrow, day after tomorrow, in N days, one week, next week, next Monday, end of month), "
        "immediately resolve it to the matching YYYY-MM-DD from the Calendar Reference above — "
        "do NOT repeatedly ask for an exact calendar date. For 'one week' / 'next week' without a named weekday, "
        "use the +1 week date; confirm that resolved date once cleanly and proceed. "
        "Always speak dates naturally in words with standard ASCII digits only (e.g., 'December 29' or 'డిసెంబర్ 29'), "
        "never raw ISO YYYY-MM-DD strings or foreign-script digits."
    )


def compile_system_prompt(
    blueprint: dict[str, Any],
    variables: dict[str, Any] | None = None,
    caller_history: str = "",
    *,
    active_language: str | None = None,
    now: datetime | None = None,
) -> str:
    """Compile Blueprint v2 into a deterministic, language-locked system prompt."""
    ident = blueprint.get("identity") or {}
    vm = blueprint.get("voice_and_model") or {}
    ver = blueprint.get("verification") or {}
    orch = blueprint.get("orchestration") or {}
    out = blueprint.get("output_schema") or {}
    tools_cfg = blueprint.get("tools") or {}

    merged_vars: dict[str, Any] = {
        **(orch.get("prompt_variables") or {}),
        **(variables or {}),
    }
    merged_vars.setdefault("agent_name", ident.get("agent_name") or "Assistant")
    merged_vars.setdefault("company_name", ident.get("spoken_company_name") or merged_vars.get("company_name") or "our company")
    merged_vars.setdefault("company", merged_vars.get("company_name") or "our company")

    lang_name = code_to_lang(active_language or vm.get("default_language"), default="English")
    supported = ", ".join(str(x) for x in (vm.get("supported_languages") or [lang_name]))
    direction = str(blueprint.get("direction") or "outbound")

    parts: list[str] = [
        f"You are {ident.get('agent_name') or 'Assistant'}, speaking on behalf of {merged_vars['company_name']}.",
        f"Call direction: {direction}. Persona: {ident.get('persona') or 'Warm, respectful, concise'}.",
    ]
    if ident.get("purpose_summary"):
        parts.append(f"Purpose: {interpolate_template(str(ident['purpose_summary']), merged_vars)}")
    if blueprint.get("description"):
        parts.append(f"Business Context:\n{interpolate_template(str(blueprint['description']), merged_vars)}")

    global_prompt = interpolate_template(str(orch.get("global_system_prompt") or ""), merged_vars).strip()
    if global_prompt:
        parts.append(f"Core Instructions:\n{global_prompt}")

    # Language lock / smooth auto-switch rules.
    if vm.get("allow_language_switch", True) and vm.get("auto_detect_language_switch", False):
        parts.append(
            f"Language Rules: Respond in {lang_name} for this turn using strictly {lang_name} script "
            "(never mix in another Indic script like Kannada/Tamil/Malayalam). Smoothly match whichever supported language "
            f"({supported}) the caller speaks right away — do NOT ask permission to switch languages. "
            "Never switch back to English because of isolated loanwords, brand names, numbers, or short words like OK/Yes/order. "
            "If a short caller phrase arrives in an unsupported Indic script due to ASR noise (e.g., Gujarati/Marathi/Kannada), "
            f"interpret it phonetically in {lang_name} and reply strictly in a supported language ({supported})."
        )
    elif vm.get("allow_language_switch", True):
        parts.append(
            f"Language Rules: Respond ONLY in {lang_name} unless the caller explicitly requests another supported "
            f"language ({supported}) and you invoke `switch_language`. Never switch languages because of isolated "
            "English loanwords, numbers, product names, or brands."
        )
    else:
        parts.append(f"Language Rules: Respond strictly in {lang_name} for the entire call.")

    parts.append(
        "Voice Style: Output ONLY the exact words to speak aloud — never include notes, analysis, rule checks, "
        "or English self-talk. Speak naturally in 1 to 3 short sentences. Ask strictly one question at a time. "
        "Never fabricate details, figures, dates, or registrations not present in your instructions, tools, or Call Data, "
        "and never mention or apologize for missing fields. Never claim an enquiry, order, "
        "complaint, callback, or payment promise has been recorded until its corresponding tool confirms success. "
        "Once the opening greeting has been delivered, NEVER repeat the opening greeting or re-introduce yourself from scratch "
        "— even if interrupted or asked to repeat; continue directly with one short question."
    )
    parts.append(format_calendar_anchor(now_utc=now))

    history = (caller_history or blueprint.get("caller_history_prompt") or "").strip()
    if history:
        parts.append(f"Prior Caller Context:\n{interpolate_template(history, merged_vars)}")

    if ver.get("enabled"):
        rule = interpolate_template(str(ver.get("rule") or "Confirm caller identity before sharing account details."), merged_vars)
        parts.append(
            f"Caller Verification (required before disclosing sensitive details): {rule} "
            "When the caller confirms identity (or says yes / go ahead), invoke `verify_caller(confirmed=true)` "
            "AND speak the brief acknowledgement + next question in the SAME turn — never emit a silent tool-only turn. "
            "Never restart the opening greeting after the caller already answered; if they only say 'hello', ask briefly once to confirm identity."
        )

    enabled_stages = [s for s in (orch.get("stages") or []) if s.get("enabled", True)]
    if enabled_stages:
        stage_lines = ["Conversation Stages:"]
        for idx, stage in enumerate(enabled_stages, 1):
            s_name = stage.get("name") or stage.get("id") or f"Stage {idx}"
            s_goal = interpolate_template(str(stage.get("goal") or ""), merged_vars)
            s_inst = interpolate_template(str(stage.get("instructions") or ""), merged_vars)
            s_out = stage.get("allowed_outcomes") or []
            line = f"{idx}. {s_name}"
            if s_goal:
                line += f" — Goal: {s_goal}"
            if s_inst:
                line += f"\n   Instructions: {s_inst}"
            if s_out:
                line += f"\n   Allowed outcomes here: {', '.join(str(x) for x in s_out)}"
            stage_lines.append(line)
        parts.append("\n".join(stage_lines))

    # Row/context variables injected cleanly.
    visible_vars = {
        k: v
        for k, v in (variables or {}).items()
        if v not in (None, "") and not str(k).startswith("_")
    }
    if visible_vars:
        var_lines = [f"- {k}: {v}" for k, v in visible_vars.items()]
        parts.append(
            "Call Data (speak naturally using ONLY the facts listed below; "
            "never mention, ask about, or say you lack details for any field not listed here):\n"
            + "\n".join(var_lines)
        )

    outcomes = out.get("outcomes") or []
    if outcomes:
        out_lines = [
            f"- {o['code']}: {o.get('description') or o.get('label') or o['code']}"
            + (f" (requires: {', '.join(o['requires_fields'])})" if o.get("requires_fields") else "")
            for o in outcomes
        ]
        parts.append("Valid Call Outcomes for `end_call`:\n" + "\n".join(out_lines))

    ext_fields = out.get("extraction_fields") or []
    if ext_fields:
        ext_lines = [
            f"- {f['key']} ({f.get('type', 'string')}): {f.get('description') or f.get('label') or f['key']}"
            for f in ext_fields
        ]
        parts.append("Structured Fields to Capture:\n" + "\n".join(ext_lines))

    claim_map = claim_guards_by_outcome(blueprint)
    if claim_map:
        guard_lines = [
            f"- Outcome {oc} requires one of these tools to succeed first: {', '.join(sorted(req))}"
            for oc, req in sorted(claim_map.items())
        ]
        parts.append("Tool Confirmation Rules:\n" + "\n".join(guard_lines))

    if tools_cfg.get("transfer_number"):
        parts.append("Use `transfer_call` only when the caller asks for a human or escalation requires transfer.")

    parts.append(
        "Closing Rule: Call `end_call` in the same turn (or immediately after) delivering your closing thank-you and goodbye "
        "once the caller explicitly says goodbye / nothing else needed, opts out (DNC), declines clearly, or completes a "
        "confirmed closing (including a noted commitment or scheduled callback). NEVER call `end_call` after a single greeting, "
        "company overview, or question, and NEVER treat a brief mid-call 'Thank you' or 'Okay' as permission to hang up. "
        "Deliver a concise polite goodbye with zero questions."
    )
    return "\n\n".join(parts)


def claim_guards_by_outcome(blueprint: dict[str, Any]) -> dict[str, set[str]]:
    """Map outcome code -> set of webhook/tool names that must succeed before end_call accepts it."""
    mapping: dict[str, set[str]] = {}
    for wt in (blueprint.get("tools") or {}).get("webhook_tools") or []:
        t_name = str(wt.get("name") or "").strip()
        if not t_name:
            continue
        for outcome_code in normalize_claim_guards(wt.get("requires_claim_guard")):
            mapping.setdefault(outcome_code, set()).add(t_name)
    for outcome in (blueprint.get("output_schema") or {}).get("outcomes") or []:
        if not isinstance(outcome, dict):
            continue
        code = str(outcome.get("code") or "").strip().upper()
        if not code:
            continue
        req_tools = outcome.get("requires_tool")
        if isinstance(req_tools, str):
            tool_names = [req_tools]
        elif isinstance(req_tools, (list, tuple, set)):
            tool_names = list(req_tools)
        else:
            tool_names = []
        for tn in tool_names:
            clean = str(tn).strip()
            if clean:
                mapping.setdefault(code, set()).add(clean)
    return mapping


def compile_end_call_schema(blueprint: dict[str, Any]) -> dict[str, Any]:
    """Build strict JSON schema for end_call derived directly from output_schema."""
    out = blueprint.get("output_schema") or {}
    outcomes = [str(o["code"]).strip() for o in (out.get("outcomes") or []) if str(o.get("code") or "").strip()]
    if not outcomes:
        outcomes = ["COMPLETED", "FOLLOW_UP", "NOT_INTERESTED", "DO_NOT_CALL", "WRONG_NUMBER"]

    properties: dict[str, Any] = {
        "outcome": {"type": "string", "enum": outcomes, "description": "Final call outcome code."},
        "notes": {"type": "string", "description": "Brief factual summary of what the caller confirmed."},
        "callback_time": {"type": "string", "description": "Requested callback time if scheduling a callback."},
    }
    for field in out.get("extraction_fields") or []:
        key = str(field.get("key") or "").strip()
        if not key or key in properties:
            continue
        f_type = str(field.get("type") or "string").lower()
        json_type = (
            "number"
            if f_type in ("number", "float", "currency", "amount")
            else ("integer" if f_type in ("int", "integer") else ("boolean" if f_type in ("bool", "boolean") else "string"))
        )
        prop: dict[str, Any] = {
            "type": json_type,
            "description": str(field.get("description") or field.get("label") or key),
        }
        if isinstance(field.get("options"), list) and field["options"]:
            prop["enum"] = list(field["options"])
        properties[key] = prop

    return {
        "type": "object",
        "properties": properties,
        "required": ["outcome"],
        "additionalProperties": False,
    }
