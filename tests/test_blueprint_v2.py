"""Tests for Blueprint v2 normalization, legacy 015_agent_studio upgrade, and prompt compilation."""

from headroom.blueprint import (
    claim_guards_by_outcome,
    compile_end_call_schema,
    compile_system_prompt,
    has_custom_greeting,
    normalize_blueprint,
    resolve_opening_text,
    validate_blueprint,
)


def test_legacy_015_snapshot_normalizes_losslessly() -> None:
    legacy = {
        "identity": {
            "spoken_company_name": "Acme Corp",
            "agent_name": "Priya",
            "persona": "Polite representative",
            "purpose_summary": "Order confirmation",
            "domain_type": "ordering",
        },
        "voice_and_model": {
            "default_language": "Telugu",
            "supported_languages": ["Telugu", "English"],
            "tts_voice": "meher",
            "llm_model": "gpt-6-luna",
        },
        "greeting": {
            "template": "",
            "by_language": {"te": "నమస్కారం {customer_name}, నేను {agent_name}!"},
        },
        "orchestration": {
            "global_system_prompt": "Confirm order for {company_name}.",
            "stages": [
                {"id": "s1", "name": "Confirm", "goal": "Confirm qty", "allowed_outcomes": ["ORDER_CONFIRMED"]}
            ],
        },
        "tools": {"preset_tools": ["finish_call", "switch_language"]},
        "output_schema": {
            "outcomes": [{"code": "ORDER_CONFIRMED", "label": "Confirmed"}],
            "extraction_fields": [{"key": "quantity", "type": "integer", "description": "Units"}],
        },
    }
    bp = normalize_blueprint(
        legacy,
        direction="outbound",
        tool_webhooks=[
            {
                "name": "place_order",
                "description": "Save order",
                "parameters": {"type": "object", "properties": {}},
                "url": "http://127.0.0.1:5095/tool",
                "requires_claim_guard": ["ORDER_CONFIRMED"],
            }
        ],
        caller_history_prompt="Prior order #42 delivered.",
    )
    assert bp["schema_version"] == 2
    assert validate_blueprint(bp) == []
    assert bp["voice_and_model"]["tts_voice"] == "meher"
    assert bp["voice_and_model"]["auto_gain_control"] is False
    assert "end_call" in bp["tools"]["preset_tools"]
    assert has_custom_greeting(bp, "Telugu") is True
    assert "నమస్కారం Ramesh" in resolve_opening_text(bp, "Telugu", {"customer_name": "Ramesh"})

    prompt = compile_system_prompt(bp, {"customer_name": "Ramesh", "company_name": "Acme Corp"})
    assert "Prior order #42 delivered." in prompt
    assert "ORDER_CONFIRMED" in prompt
    assert "place_order" in prompt
    assert "Allowed outcomes here: ORDER_CONFIRMED" in prompt

    end_schema = compile_end_call_schema(bp)
    assert end_schema["properties"]["outcome"]["enum"] == ["ORDER_CONFIRMED"]
    assert end_schema["properties"]["quantity"]["type"] == "integer"


def test_blueprint_validation_rejects_invalid_direction() -> None:
    bp = normalize_blueprint({})
    bp["direction"] = "sideways"
    errors = validate_blueprint(bp)
    assert any("direction" in e for e in errors)


def test_claim_guards_handle_bool_str_list_and_outcomes_requires_tool() -> None:
    raw = {
        "tools": {
            "webhook_tools": [
                {"name": "legacy_bool_true", "requires_claim_guard": True},
                {"name": "legacy_bool_false", "requires_claim_guard": False},
                {"name": "single_str", "requires_claim_guard": "complaint_logged"},
                {"name": "multi_list", "requires_claim_guard": ["order_placed", "CALLBACK_REQUESTED"]},
            ]
        },
        "output_schema": {
            "outcomes": [
                {"code": "QUALIFIED_ENQUIRY", "label": "Enquiry", "requires_tool": ["register_enquiry"]},
                {"code": "DNC", "label": "DNC", "requires_tool": "mark_do_not_call"},
            ]
        },
    }
    # Must NOT raise TypeError even before normalize_blueprint().
    direct = claim_guards_by_outcome(raw)
    assert direct["COMPLAINT_LOGGED"] == {"single_str"}
    assert direct["ORDER_PLACED"] == {"multi_list"}
    assert direct["CALLBACK_REQUESTED"] == {"multi_list"}
    assert direct["QUALIFIED_ENQUIRY"] == {"register_enquiry"}
    assert direct["DNC"] == {"mark_do_not_call"}

    bp = normalize_blueprint(raw)
    by_name = {t["name"]: t["requires_claim_guard"] for t in bp["tools"]["webhook_tools"]}
    assert by_name["legacy_bool_true"] == []
    assert by_name["legacy_bool_false"] == []
    assert by_name["single_str"] == ["COMPLAINT_LOGGED"]
    assert by_name["multi_list"] == ["ORDER_PLACED", "CALLBACK_REQUESTED"]

    prompt = compile_system_prompt(bp, {"company_name": "Acme"})
    assert "Outcome QUALIFIED_ENQUIRY requires one of these tools to succeed first: register_enquiry" in prompt
    assert "Outcome COMPLAINT_LOGGED requires one of these tools to succeed first: single_str" in prompt


def test_normalize_blueprint_handles_legacy_list_prompt_variables() -> None:
    raw = {
        "schema_version": 2,
        "direction": "outbound",
        "identity": {"agent_name": "Ria", "spoken_company_name": "Acme"},
        "orchestration": {
            "global_system_prompt": "Hi {customer_name}",
            "prompt_variables": ["company", "agent_name", "customer_name", "phone"],
            "stages": [],
        },
        "metadata": {"has_csv_schema": True},
    }
    bp = normalize_blueprint(raw)
    assert bp["orchestration"]["prompt_variables"] == {}
    assert validate_blueprint(bp) == []
    prompt = compile_system_prompt(bp, {"customer_name": "Ravi"})
    assert "Hi Ravi" in prompt
    assert "Acme" in prompt


def test_compile_system_prompt_injects_ist_calendar_anchor_for_relative_dates() -> None:
    from datetime import datetime, timezone
    from headroom.blueprint import format_calendar_anchor

    fixed_utc = datetime(2026, 12, 22, 12, 16, tzinfo=timezone.utc)  # Tue 17:46 IST
    anchor = format_calendar_anchor(now_utc=fixed_utc)
    assert "Tuesday, 2026-12-22" in anchor
    assert "05:46 PM" in anchor
    assert "today=2026-12-22" in anchor
    assert "month_end=2026-12-31" in anchor
    assert "Wed 2026-12-23 (tomorrow)" in anchor
    assert "Tue 2026-12-29 (+1 week)" in anchor

    bp = normalize_blueprint({"identity": {"agent_name": "Ria", "spoken_company_name": "Acme"}})
    prompt = compile_system_prompt(bp, {"customer_name": "Ravi"}, active_language="Telugu", now=fixed_utc)
    assert "Tue 2026-12-29 (+1 week)" in prompt
    assert "Relative Date Rule:" in prompt


def test_golden_voice_defaults_schema_and_anti_monologue_prompt() -> None:
    bp = normalize_blueprint(
        {
            "identity": {"agent_name": "Priya", "spoken_company_name": "Demo Co"},
            "voice_and_model": {
                "auto_detect_language_switch": True,
                "supported_languages": ["Telugu", "Hindi", "English"],
            },
        }
    )
    assert validate_blueprint(bp) == []
    vm = bp["voice_and_model"]
    assert vm["llm_model"] == "gpt-5.4-mini"
    assert vm["service_tier"] == "priority"
    assert vm["reasoning_effort"] == "none"
    assert vm["stt_provider"] == "smallest"
    assert vm["stt_model"] == "pulse"
    assert vm["pulse_language"] == "indic"
    assert vm["pulse_endpointing_ms"] == 300
    assert vm["tts_sample_rate"] == 24000
    assert vm["tts_max_buffer_ms"] == 3000
    assert vm["tts_use_continuations"] is True
    assert vm["vad_preset"] == "noisy_india"
    assert vm["noise_cancellation"] == "neural"
    assert vm["neural_noise_strength"] == 0.25
    assert vm["vad_threshold"] == 0.60
    assert vm["vad_deactivation_threshold"] == 0.42
    assert vm["vad_prefix_padding_s"] == 0.30
    assert vm["vad_min_speech"] == 0.15
    assert vm["vad_min_silence"] == 0.30
    assert vm["endpointing_min_delay"] == 0.05
    assert vm["endpointing_max_delay"] == 0.70
    assert vm["interrupt_min_seconds"] == 0.50
    assert vm["interrupt_min_words"] == 2
    assert vm["resume_false_interruption"] is True
    assert vm["false_interruption_timeout"] == 1.0
    assert vm["user_away_timeout"] == 14.0
    assert vm["allow_interrupt_opening"] is True

    prompt = compile_system_prompt(bp, {"customer_name": "Ravi"}, active_language="Telugu")
    assert "Output ONLY the exact words to speak aloud" in prompt
    assert "Gujarati/Marathi/Kannada" in prompt
    assert "NEVER repeat the opening greeting" in prompt


def test_normalize_and_validate_stt_provider_model_pairing() -> None:
    # Legacy snapshot shape: stt_provider="openai" with stt_model omitted.
    bp_legacy_oa = normalize_blueprint({"voice_and_model": {"stt_provider": "openai"}})
    assert bp_legacy_oa["voice_and_model"]["stt_provider"] == "openai"
    assert bp_legacy_oa["voice_and_model"]["stt_model"] == "gpt-transcribe"
    assert validate_blueprint(bp_legacy_oa) == []

    # Legacy alias stt_provider="pulse" normalizes cleanly to "smallest" + "pulse".
    bp_alias = normalize_blueprint({"voice_and_model": {"stt_provider": "pulse"}})
    assert bp_alias["voice_and_model"]["stt_provider"] == "smallest"
    assert bp_alias["voice_and_model"]["stt_model"] == "pulse"
    assert validate_blueprint(bp_alias) == []

    # Model-only inputs infer the matching provider.
    bp_m_oa = normalize_blueprint({"voice_and_model": {"stt_model": "gpt-4o-transcribe"}})
    assert bp_m_oa["voice_and_model"]["stt_provider"] == "openai"
    assert bp_m_oa["voice_and_model"]["stt_model"] == "gpt-4o-transcribe"
    assert validate_blueprint(bp_m_oa) == []

    bp_m_pulse = normalize_blueprint({"voice_and_model": {"stt_model": "pulse"}})
    assert bp_m_pulse["voice_and_model"]["stt_provider"] == "smallest"
    assert bp_m_pulse["voice_and_model"]["stt_model"] == "pulse"
    assert validate_blueprint(bp_m_pulse) == []

    # Explicit mismatched pairs are rejected by validate_blueprint().
    bad_oa = normalize_blueprint({"voice_and_model": {"stt_provider": "openai", "stt_model": "pulse"}})
    assert any("incompatible" in e for e in validate_blueprint(bad_oa))
    bad_sm = normalize_blueprint({"voice_and_model": {"stt_provider": "smallest", "stt_model": "gpt-transcribe"}})
    assert any("incompatible" in e for e in validate_blueprint(bad_sm))
