"""Tests for Blueprint v2 normalization, legacy 015_agent_studio upgrade, and prompt compilation."""

from headroom.blueprint import (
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
