"""Tests for Blueprint v2 worker guards, routing-slot normalization, language locking, and UsageCollector."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from headroom.worker.evidence import is_off_language_english, missing_claimed_tool
from headroom.worker.language import build_stt_languages, can_switch_language
from headroom.worker.metrics import UsageCollector
from headroom.worker.session import extract_claim_hints, finalize_and_upload_recording, normalize_routing_slot
from headroom.worker.tools import CallRuntimeState, evaluate_end_call_guard


def test_routing_slot_normalization() -> None:
    assert normalize_routing_slot("770001") == "770001"
    assert normalize_routing_slot("+770001") == "770001"
    assert normalize_routing_slot("sip:+770004@203.0.113.1:5060") == "770004"

    p = SimpleNamespace(attributes={"sip.trunkPhoneNumber": "+770002"})
    assert extract_claim_hints("", [p]) == (None, "770002")
    assert extract_claim_hints('{"call_id":"hrc_abc"}', []) == ("hrc_abc", None)


def test_language_lock_and_off_language_goodbye_bypass() -> None:
    assert build_stt_languages("Telugu", ["Telugu", "Hindi"]) == ["te", "hi", "en"]
    # Blocks flipping regional -> English without explicit request.
    assert can_switch_language(
        current_code="te", target_code="en", caller_text="send invoice price tomorrow",
        supported_languages=["Telugu", "English"], allow_switch=True, turn_index=2,
    ) is False
    # Allows explicit request.
    assert can_switch_language(
        current_code="te", target_code="en", caller_text="please speak in English",
        supported_languages=["Telugu", "English"], allow_switch=True, turn_index=2,
    ) is True

    english_drift = "Certainly I would be delighted to thoroughly walk through your complete inquiry details right away today."
    assert is_off_language_english(english_drift, active_lang_code="te", finished=False) is True
    assert is_off_language_english(english_drift, active_lang_code="te", finished=True) is False


def test_end_call_claim_guard_rejects_once_then_accepts_after_tool() -> None:
    guards = {"QUALIFIED_ENQUIRY": {"register_enquiry"}}
    state = CallRuntimeState(
        call_id="hrc_1", direction="inbound", language_code="te", language_name="Telugu",
        caller_turns=["Need brake pads"], agent_turns=["Sure, let me note that."],
    )
    ok, reason = evaluate_end_call_guard(state, outcome="QUALIFIED_ENQUIRY", claim_guards=guards)
    assert ok is False and "register_enquiry" in reason
    assert missing_claimed_tool(outcome="QUALIFIED_ENQUIRY", succeeded_tools=set(), claim_guards=guards) == {"register_enquiry"}

    state.succeeded_tools.add("register_enquiry")
    ok2, _ = evaluate_end_call_guard(state, outcome="QUALIFIED_ENQUIRY", claim_guards=guards)
    assert ok2 is True


def test_usage_collector_sums_livekit_metrics() -> None:
    col = UsageCollector(model="gpt-6-luna")
    col.observe(SimpleNamespace(type="llm_metrics", prompt_tokens=400, prompt_cached_tokens=150, completion_tokens=60, reasoning_tokens=0, ttft=0.5))
    col.observe(SimpleNamespace(type="tts_metrics", characters_count=120, ttfb=0.25))
    col.observe(SimpleNamespace(type="stt_metrics", audio_duration=8.4))
    col.observe(SimpleNamespace(type="eou_metrics", end_of_utterance_delay=0.32))
    assert col.to_usage_dict() == {
        "model": "gpt-6-luna",
        "stt_audio_seconds": 8.4,
        "llm_input_tokens": 400,
        "llm_cached_tokens": 150,
        "llm_output_tokens": 60,
        "llm_reasoning_tokens": 0,
        "tts_characters": 120,
    }
    lat = col.to_latency_dict(interrupted_turns=1, false_interrupts=0)
    assert lat["avg_turn_ms"] == 750.0
    assert lat["eou_p50_ms"] == 320.0


@pytest.mark.asyncio
async def test_finalize_recording_flushes_checks_size_and_unlinks(tmp_path: Path) -> None:
    events: list[str] = []
    ogg_file = tmp_path / "audio.ogg"

    class _FakeRecorder:
        def __init__(self, path: Path) -> None:
            self.output_path = path

        async def aclose(self) -> None:
            events.append("aclose")
            self.output_path.write_bytes(b"OggS" + b"\x00" * 200)

    control = AsyncMock()
    control.upload_recording = AsyncMock(side_effect=lambda cid, data: (events.append(f"upload:{len(data)}"), "/var/lib/headroom/recordings/a.ogg")[1])

    sess = SimpleNamespace(_recorder_io=_FakeRecorder(ogg_file))
    ref = await finalize_and_upload_recording(sess, call_id="hrc_rec1", control=control)
    assert ref == "/var/lib/headroom/recordings/a.ogg"
    assert events == ["aclose", "upload:204"]
    assert not ogg_file.exists()

    # Tiny file (<101 bytes) must NOT upload and must be cleaned up.
    tiny = tmp_path / "tiny.ogg"
    tiny.write_bytes(b"OggS")

    class _TinyRecorder:
        output_path = tiny
        async def aclose(self) -> None:
            return None

    control2 = AsyncMock()
    ref2 = await finalize_and_upload_recording(SimpleNamespace(_recorder_io=_TinyRecorder()), call_id="hrc_tiny", control=control2)
    assert ref2 is None
    control2.upload_recording.assert_not_called()
    assert not tiny.exists()
