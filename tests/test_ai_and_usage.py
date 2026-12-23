"""Tests for async AI service (studio-copilot & analyze-call) and IST usage summary rollups."""

import json
from pathlib import Path

import httpx
import pytest

from headroom.ai import AiService
from headroom.config import AiConfig, PricingConfig
from headroom.platform_store import PlatformStore
from headroom.security import generate_app_credentials
from headroom.store import _SQLiteDriver, StateStore
from headroom.usage import summarize_usage_rows


@pytest.mark.asyncio
async def test_studio_copilot_and_analyze_call_log_usage(tmp_path: Path) -> None:
    store = StateStore(_SQLiteDriver(str(tmp_path / "ai.db")))
    store.ensure_schema()
    pstore = PlatformStore(store)
    _, pfx, hsh, sec = generate_app_credentials("marketing")
    pstore.upsert_app(
        app_id="marketing", name="Marketing", api_key_prefix=pfx, api_key_hash=hsh,
        webhook_secret=sec, allowed_webhook_hosts=[],
    )

    step = {"n": 0}
    seen_analyzer_prompts: list[str] = []
    seen_analyzer_system: list[str] = []

    def _mock_openai(req: httpx.Request) -> httpx.Response:
        step["n"] += 1
        if step["n"] >= 3:
            body_json = json.loads(req.content.decode("utf-8"))
            seen_analyzer_system.append(body_json["messages"][0]["content"])
            seen_analyzer_prompts.append(body_json["messages"][-1]["content"])
        if step["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "update_agent_identity",
                                            "arguments": json.dumps({"agent_name": "Mia", "spoken_company_name": "TestCo"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "prompt_tokens_details": {"cached_tokens": 200}, "completion_tokens": 40},
                },
            )
        if step["n"] == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "Updated agent identity to Mia."}}],
                    "usage": {"prompt_tokens": 600, "prompt_tokens_details": {"cached_tokens": 300}, "completion_tokens": 30},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"outcome": "QUALIFIED", "intent": "buy", "summary": "Wants 10 units", "extracted_data": {"qty": 10}}),
                        }
                    }
                ],
                "usage": {"prompt_tokens": 300, "prompt_tokens_details": {"cached_tokens": 0}, "completion_tokens": 50},
            },
        )

    ai = AiService(AiConfig(), PricingConfig(), pstore, client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_openai)))
    cop = await ai.studio_copilot(app_id="marketing", tenant_id="t1", body={"blueprint": {}, "messages": [{"role": "user", "content": "Name agent Mia"}]})
    assert cop["blueprint"]["identity"]["agent_name"] == "Mia"
    assert cop["usage"]["input_tokens"] == 1100
    assert cop["validation_errors"] == []

    ana = await ai.analyze_call(app_id="marketing", tenant_id="t1", body={"call_id": "mkt_retry_1", "transcript": [{"speaker": "caller", "text": "Send 10 units"}], "output_schema": {"qty": "int"}})
    assert ana["extracted_data"] == {"qty": 10}
    assert ana["outcome"] == "QUALIFIED"

    # Guard #4 regression: retrying analyze_call with the same call_id must accumulate usage cleanly (zero IntegrityError/502).
    ana_retry = await ai.analyze_call(
        app_id="marketing",
        tenant_id="t1",
        body={
            "call_id": "mkt_retry_1",
            "reference_date": "2026-12-22T12:16:00Z",
            "transcript": [{"speaker": "caller", "text": "Send 10 units next week"}],
            "output_schema": {"qty": "int"},
        },
    )
    assert ana_retry["outcome"] == "QUALIFIED"
    assert any("Tue 2026-12-29 (+1 week)" in p for p in seen_analyzer_prompts)
    assert any("promised_date to null" in s and "PROMISE-TO-PAY" in s for s in seen_analyzer_system)
    assert any("NEVER classify bare acknowledgments" in s for s in seen_analyzer_system)

    summary = summarize_usage_rows(pstore.usage_summary(app_id="marketing", tenant_id="t1"))
    assert summary["totals"]["llm_input_tokens"] == 1700
    assert summary["totals"]["llm_cached_tokens"] == 500
    assert summary["totals"]["llm_output_tokens"] == 170
    assert summary["totals"]["estimated_cost_inr"] > 0

    # Zero-caller-turn guard: never call OpenAI or hallucinate outcomes on agent-only hangups.
    calls_before = step["n"]
    empty_caller = await ai.analyze_call(
        app_id="marketing",
        tenant_id="t1",
        body={
            "call_id": "hrc_hangup_1",
            "transcript": [{"speaker": "agent", "label": "Assistant", "text": "Hello, am I speaking with"}],
        },
    )
    assert step["n"] == calls_before
    assert empty_caller["outcome"] == "NO-RESPONSE"
    assert empty_caller["summary"] == "Caller disconnected before responding."
    assert empty_caller["extracted_data"] == {}
    store.close()
