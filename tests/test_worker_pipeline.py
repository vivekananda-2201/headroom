"""Tests for Blueprint v2 worker guards, routing-slot normalization, language locking, and UsageCollector."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from headroom.worker.evidence import is_off_language_english, missing_claimed_tool
from headroom.worker.language import build_stt_languages, can_switch_language
from headroom.worker.metrics import UsageCollector
from headroom.worker.session import (
    extract_claim_hints,
    finalize_and_upload_recording,
    maybe_auto_verify_short_yes,
    normalize_routing_slot,
)
from headroom.worker.tools import CallRuntimeState, build_call_tools, evaluate_end_call_guard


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


def test_skip_on_short_yes_auto_verifies_across_languages_and_rejects_negatives() -> None:
    for positive in ("yes", "Yes speaking", "అవును", "అవునండి చెప్పండి", "हाँ जी", "ಹೌದು", "ஆம்", "അതെ"):
        st = CallRuntimeState(
            call_id="hrc_v", direction="outbound", language_code="te", language_name="Telugu",
            verification_enabled=True, verification_skip_on_short_yes=True,
        )
        assert maybe_auto_verify_short_yes(st, positive) is True, positive
        assert st.verified is True
        assert st.verification_note == "short_yes_auto"
        assert "verify_caller" in st.succeeded_tools

    for negative in ("wrong number", "కాదు", "not me", "no, I am busy", "नहीं गलत नंबर"):
        st = CallRuntimeState(
            call_id="hrc_v", direction="outbound", language_code="te", language_name="Telugu",
            verification_enabled=True, verification_skip_on_short_yes=True,
        )
        assert maybe_auto_verify_short_yes(st, negative) is False, negative
        assert st.verified is False

    # Disabled flag must never auto-verify.
    disabled = CallRuntimeState(
        call_id="hrc_v", direction="outbound", language_code="en", language_name="English",
        verification_enabled=True, verification_skip_on_short_yes=False,
    )
    assert maybe_auto_verify_short_yes(disabled, "yes speaking") is False
    assert disabled.verified is False


@pytest.mark.asyncio
async def test_verify_caller_note_and_capture_field_single_and_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeLLM:
        @staticmethod
        def function_tool(fn, raw_schema):
            return SimpleNamespace(fn=fn, raw_schema=raw_schema)

    fake_agents = SimpleNamespace(llm=_FakeLLM)
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "livekit.agents", fake_agents)

    st = CallRuntimeState(
        call_id="hrc_t", direction="outbound", language_code="te", language_name="Telugu",
        verification_enabled=True,
    )
    tools = build_call_tools(
        blueprint={
            "tools": {
                "preset_tools": ["verify_caller", "capture_field", "end_call"],
                "enable_capture_field": True,
            },
        },
        end_call_schema={"type": "object", "properties": {"outcome": {"type": "string"}}},
        state=st,
        variables={},
        control=None,
        on_switch_language=AsyncMock(),
        on_mark_finished=AsyncMock(),
    )
    by_name = {t.raw_schema["name"]: t for t in tools}

    verify_out = json.loads(await by_name["verify_caller"].fn({"confirmed": True, "note": "confirmed owner"}))
    assert verify_out == {"ok": True, "verified": True, "note": "confirmed owner"}
    assert st.verified is True
    assert st.verification_note == "confirmed owner"
    assert st.extracted_data["verification_note"] == "confirmed owner"

    # Single {key, value} shape
    single_out = json.loads(await by_name["capture_field"].fn({"key": "promised_date", "value": "2026-12-22"}))
    assert single_out == {"ok": True, "captured": {"promised_date": "2026-12-22"}}

    # Batch {updates: [{field_key, field_value}]} Collection shape
    batch_out = json.loads(
        await by_name["capture_field"].fn(
            {
                "updates": [
                    {"field_key": "promised_amount", "field_value": "15000"},
                    {"field_key": "callback_time", "field_value": "4:30 PM"},
                ]
            }
        )
    )
    assert batch_out["ok"] is True
    assert st.extracted_data["promised_amount"] == "15000"
    assert st.extracted_data["callback_time"] == "4:30 PM"

    empty_out = json.loads(await by_name["capture_field"].fn({}))
    assert empty_out["ok"] is False


def test_build_vad_clamps_min_silence_to_turn_detector_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class _FakeVAD:
        @staticmethod
        def load(**kwargs):
            captured.update(kwargs)
            return kwargs

    monkeypatch.setitem(sys.modules, "livekit.plugins", SimpleNamespace(silero=SimpleNamespace(VAD=_FakeVAD)))
    from headroom.worker.session import _build_vad

    _build_vad({"vad_min_silence": 0.22, "vad_min_speech": 0.25, "vad_threshold": 0.80})
    assert captured["min_silence_duration"] == 0.25

    _build_vad({"vad_min_silence": 0.35})
    assert captured["min_silence_duration"] == 0.35


def test_build_tts_falls_back_from_legacy_voice_slug_on_lightning_v3(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[dict] = []

    class _FakeTTS:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setenv("SMALLEST_TTS_VOICE_ID", "voice_fallback123")
    monkeypatch.setitem(sys.modules, "livekit.plugins", SimpleNamespace(smallestai=SimpleNamespace(TTS=_FakeTTS)))
    from headroom.worker.session import _build_tts

    _build_tts({"tts_model": "lightning_v3.1_pro", "tts_voice": "rohan"})
    assert captured[-1]["voice_id"] == "voice_fallback123"

    _build_tts({"tts_model": "lightning_v3.1_pro", "tts_voice": "voice_custom999"})
    assert captured[-1]["voice_id"] == "voice_custom999"


@pytest.mark.asyncio
async def test_wait_and_close_session_waits_for_playout_and_sip_drain() -> None:
    from headroom.worker.session import wait_and_close_session

    events: list[str] = []

    class _FakeSpeech:
        def __init__(self) -> None:
            self._done = False

        def done(self) -> bool:
            return self._done

        async def wait_for_playout(self) -> None:
            events.append("wait_playout")
            self._done = True

    class _FakeSession:
        def __init__(self) -> None:
            self.current_speech = _FakeSpeech()
            self.agent_state = "speaking"

        async def aclose(self) -> None:
            events.append("aclose")

    sess = _FakeSession()

    async def _fake_sleep(sec: float) -> None:
        events.append(f"sleep:{sec}")
        if sec == 0.15:
            sess.agent_state = "listening"

    await wait_and_close_session(sess, sip_drain_seconds=1.8, initial_grace_seconds=0.6, sleep=_fake_sleep)
    assert events == ["sleep:0.6", "wait_playout", "sleep:0.15", "sleep:1.8", "aclose"]


@pytest.mark.asyncio
async def test_wait_for_sip_participant_and_outbound_missing_sip_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    from headroom.worker import session as worker_session
    from headroom.worker.session import handle_job, is_sip_participant, wait_for_sip_participant

    assert is_sip_participant(SimpleNamespace(identity="sip-hrc_1", attributes={}, kind=0)) is True
    assert is_sip_participant(SimpleNamespace(identity="sip_+918000000001", attributes={}, kind=0)) is True
    assert is_sip_participant(SimpleNamespace(identity="anon", attributes={"sip.trunkPhoneNumber": "770001"}, kind=0)) is True
    assert is_sip_participant(SimpleNamespace(identity="anon", attributes={}, kind=3)) is True
    assert is_sip_participant(SimpleNamespace(identity="observer", attributes={}, kind=0)) is False

    # Appears on second poll.
    room_delayed = SimpleNamespace(remote_participants={})
    polls = {"n": 0}

    async def _poll_sleep(_sec: float) -> None:
        polls["n"] += 1
        room_delayed.remote_participants["sip-hrc_2"] = SimpleNamespace(identity="sip-hrc_2", attributes={}, kind=3)

    found = await wait_for_sip_participant(room_delayed, timeout_seconds=1.0, poll_interval=0.2, sleep=_poll_sleep)
    assert found is not None and found.identity == "sip-hrc_2"
    assert polls["n"] == 1

    # Missing SIP participant must abort outbound handle_job with 0s, zero mark_answered, zero TTS.
    class _BoomSession:
        def __init__(self, **_kw):
            raise AssertionError("AgentSession must not start when no SIP participant joined")

    fake_agents = SimpleNamespace(Agent=object, AgentSession=_BoomSession)
    fake_voice = SimpleNamespace(room_io=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "livekit.agents", fake_agents)
    monkeypatch.setitem(sys.modules, "livekit.agents.voice", fake_voice)

    fake_control = AsyncMock()
    fake_control.claim_call = AsyncMock(
        return_value={
            "call_id": "hrc_nosip",
            "direction": "outbound",
            "blueprint": {"voice_and_model": {"default_language": "Telugu"}},
            "variables": {},
            "caller_history": "",
        }
    )
    fake_control.mark_answered = AsyncMock()
    fake_control.complete_call = AsyncMock()
    fake_control.close = AsyncMock()
    monkeypatch.setattr(worker_session.WorkerControlClient, "from_env", classmethod(lambda cls: fake_control))

    async def _fast_missing(_room, **_kw):
        return None

    monkeypatch.setattr(worker_session, "wait_for_sip_participant", _fast_missing)

    ctx = SimpleNamespace(
        connect=AsyncMock(),
        delete_room=AsyncMock(),
        job=SimpleNamespace(metadata='{"call_id":"hrc_nosip","direction":"outbound"}'),
        room=SimpleNamespace(name="hrc-out-hrc_nosip", remote_participants={}),
    )
    await handle_job(ctx)

    fake_control.mark_answered.assert_not_called()
    fake_control.complete_call.assert_awaited_once()
    call_id_arg, payload_arg = fake_control.complete_call.call_args.args
    assert call_id_arg == "hrc_nosip"
    assert payload_arg["status"] == "failed"
    assert payload_arg["outcome"] == "FAILED"
    assert payload_arg["failure_reason"] == "no_sip_participant_joined"
    assert payload_arg["duration_seconds"] == 0
    assert payload_arg["turns"] == []
    assert payload_arg["usage"] == {}
    fake_control.close.assert_awaited_once()
    ctx.delete_room.assert_awaited_once()


@pytest.mark.asyncio
async def test_indic_switch_regex_auto_detect_and_guard_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from headroom.worker.evidence import iter_tts_clauses
    from headroom.worker.language import detect_spoken_language, requested_language
    from headroom.worker.session import (
        _build_stt,
        _build_tts,
        build_turn_handling,
        extract_turn_latency_ms,
        replace_system_prompt,
    )
    from headroom.worker.tools import should_cancel_tool_reply

    # Indic combining-mark standalone mentions must all match (and negations must be ignored).
    assert requested_language("తెలుగు.") == "te"
    assert requested_language("తెలుగు") == "te"
    assert requested_language("తెలుగులో మాట్లాడండి") == "te"
    assert requested_language("हिंदी.") == "hi"
    assert requested_language("हिंदी में बोलो") == "hi"
    assert requested_language("हिन्दी.") == "hi"
    assert requested_language("ఇంగ్లీష్.") == "en"
    assert requested_language("தமிழ்.") == "ta"
    assert requested_language("മലയാളം.") == "ml"
    assert requested_language("ಕನ್ನಡ.") == "kn"
    assert requested_language("తెలుగు వద్దు") is None
    assert requested_language("not Telugu please") is None

    # Exact Call #1 sequence: Turn 1 "Okay." then Turn 2 Telugu must auto-switch immediately when auto_detect=True.
    assert detect_spoken_language(
        "ఇంకా మాట్లాడతారా అండీ.",
        current_code="en",
        supported_languages=["English", "Telugu", "Hindi"],
        recent_caller_turns=["Okay.", "ఇంకా మాట్లాడతారా అండీ."],
        allow_auto=True,
    ) == "te"
    # Unsupported script (Malayalam not in narrowed ["English","Telugu","Hindi"]) must NOT flip.
    assert detect_spoken_language(
        "എവി എല്ലാം ഉള്ള സാഹചര്യം.",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        allow_auto=True,
    ) is None
    # Loanword immunity: "Automobile parts." / "OK Honda order" stay in Telugu.
    assert detect_spoken_language(
        "Automobile parts.",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        entity_words={"Honda Activa"},
        allow_auto=True,
    ) is None
    # Sustained English (4+ substantive words) switches smoothly to English.
    assert detect_spoken_language(
        "Can you explain your wholesale shipping policy clearly?",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        allow_auto=True,
    ) == "en"

    # Guard #2: 28-char opening clause starting with English brand/product loanwords must NOT be stripped.
    assert is_off_language_english(
        "Honda Activa OEM parts",
        active_lang_code="te",
        entity_words={"Honda Activa"},
        finished=False,
    ) is False
    assert is_off_language_english(
        "OK అండీ, తప్పకుండా చెప్తాను",
        active_lang_code="te",
        entity_words=set(),
        finished=False,
    ) is False

    # Clause chunker: fast opening flush (~28 chars), leaked code cutoff, fallback on full English drift.
    async def _gen(items: list[str]):
        for x in items:
            yield x

    out = [
        c
        async for c in iter_tts_clauses(
            _gen(["అలాగే అండీ, ", "మా దగ్గర అన్ని బ్రాండ్ల ", "స్పేర్ పార్ట్స్ ఉన్నాయి. functions.end_call()"]),
            active_lang_code_fn=lambda: "te",
            first_clause_chars=28,
        )
    ]
    assert out[0].startswith("అలాగే అండీ,")
    assert all("functions.end_call" not in c for c in out)

    # Guard #3: never cancel Round 2 if agent produced no spoken text OR switch_language succeeded.
    sw_call = [SimpleNamespace(name="switch_language")]
    assert should_cancel_tool_reply(sw_call, [SimpleNamespace(output='{"ok": true, "switched": true}')], spoke_text=True) is False
    cap_call = [SimpleNamespace(name="capture_field")]
    assert should_cancel_tool_reply(cap_call, [SimpleNamespace(output='{"ok": true}')], spoke_text=False) is False
    assert should_cancel_tool_reply(cap_call, [SimpleNamespace(output='{"ok": true}')], spoke_text=True) is True
    wh_call = [SimpleNamespace(name="register_enquiry")]
    assert should_cancel_tool_reply(wh_call, [SimpleNamespace(output='{"ok": true}')], spoke_text=True) is False

    # SmallestAI TTS max_buffer_delay_ms + 16kHz & OpenAI STT server_vad wiring.
    tts_kwargs: dict = {}
    stt_kwargs: dict = {}

    class _CapTTS:
        def __init__(self, **kw):
            tts_kwargs.update(kw)

    class _CapSTT:
        def __init__(self, **kw):
            stt_kwargs.update(kw)

    monkeypatch.setenv("SMALLEST_TTS_VOICE_ID", "voice_abc123")
    monkeypatch.setitem(
        sys.modules,
        "livekit.plugins",
        SimpleNamespace(smallestai=SimpleNamespace(TTS=_CapTTS), openai=SimpleNamespace(STT=_CapSTT)),
    )
    _build_tts({"tts_model": "lightning_v3.1_pro", "tts_max_buffer_ms": 100, "tts_sample_rate": 16000})
    assert tts_kwargs["max_buffer_delay_ms"] == 100
    assert "max_buffer_flush_ms" not in tts_kwargs
    assert tts_kwargs["sample_rate"] == 16000

    _build_stt(
        {"default_language": "English", "supported_languages": ["English", "Telugu", "Hindi"], "openai_stt_prefix_ms": 250, "openai_stt_silence_ms": 280},
        company_name="Acme",
        agent_name="Ria",
    )
    assert stt_kwargs["turn_detection"] == {
        "type": "server_vad",
        "threshold": 0.5,
        "prefix_padding_ms": 250,
        "silence_duration_ms": 280,
    }
    assert stt_kwargs["language"] == ["en", "te", "hi"]
    # Guard against ultra-short 90ms silence fragmenting speech into hallucinated "Thank you." / "Bye.".
    _build_stt(
        {"default_language": "English", "supported_languages": ["English", "Telugu"], "openai_stt_silence_ms": 90},
        company_name="Acme",
        agent_name="Ria",
    )
    assert stt_kwargs["turn_detection"]["silence_duration_ms"] == 180

    th = build_turn_handling({})
    assert th["endpointing"]["min_delay"] == 0.05
    assert th["interruption"]["min_words"] == 2
    assert th["interruption"]["min_duration"] == 0.50
    assert th["interruption"]["resume_false_interruption"] is True
    assert th["interruption"]["false_interruption_timeout"] == 1.0
    assert extract_turn_latency_ms({"e2e_latency": 0.642}) == 642.0
    assert extract_turn_latency_ms({"llm_node_ttft": 0.31, "tts_node_ttfb": 0.19}) == 500.0

    sys_item = SimpleNamespace(role="system", content=["Old English prompt"])
    turn_ctx = SimpleNamespace(items=[sys_item])
    assert replace_system_prompt(turn_ctx, "New Telugu prompt") is True
    assert sys_item.content == ["New Telugu prompt"]


def test_end_call_blocks_premature_first_exchange_and_bare_thanks() -> None:
    # Exact replay 1: hrc_d55b17b0d98d — "Thank you." noise + Telugu question must NEVER hang up.
    st1 = CallRuntimeState(
        call_id="hrc_d55", direction="inbound", language_code="te", language_name="Telugu",
        has_opening=True, min_pitch_turns=2,
        caller_turns=["Thank you.", "తెలుగులో మాట్లాడుతారా?"],
        agent_turns=["Hello! How may I assist you today?"],
    )
    ok, reason = evaluate_end_call_guard(st1, outcome="COMPLETED", claim_guards={})
    assert ok is False and "Do NOT hang up" in reason

    # Exact replay 2: hrc_ac91d8431fd7 — first overview answer must NEVER hang up on INFORMATION_PROVIDED.
    st2 = CallRuntimeState(
        call_id="hrc_ac9", direction="inbound", language_code="te", language_name="Telugu",
        has_opening=True, min_pitch_turns=2,
        caller_turns=["రియా, నాకు మీ కంపెనీ గురించి చెప్పండి."],
        agent_turns=["Hello!", "మా కంపెనీ 1980 నుంచి పనిచేస్తోంది."],
    )
    ok2, _ = evaluate_end_call_guard(st2, outcome="INFORMATION_PROVIDED", claim_guards={})
    assert ok2 is False

    # Exact replay 3: hrc_f2b2b60ad869 — caller asking to buy spare parts must NEVER hang up.
    st3 = CallRuntimeState(
        call_id="hrc_f2b", direction="inbound", language_code="te", language_name="Telugu",
        has_opening=True, min_pitch_turns=2,
        caller_turns=["Hi Ria, మీ కంపెనీ గురించి చెప్పు.", "నేను TVS స్పేర్ పార్ట్స్ కొందాం అనుకుంటున్నా."],
        agent_turns=["Hello!", "మేము TVS స్పేర్ పార్ట్స్ సరఫరా చేస్తాం."],
    )
    ok3, _ = evaluate_end_call_guard(st3, outcome="COMPLETED", claim_guards={})
    assert ok3 is False

    # Bare mid-call "Thank you." without explicit closing intent must NOT disconnect.
    st_thanks = CallRuntimeState(
        call_id="hrc_thx", direction="inbound", language_code="en", language_name="English",
        has_opening=True, min_pitch_turns=1,
        caller_turns=["Tell me about parts", "Thank you."],
        agent_turns=["Hello!", "We supply two-wheeler parts.", "Which brand do you need?"],
    )
    ok_thx, _ = evaluate_end_call_guard(st_thanks, outcome="INFORMATION_PROVIDED", claim_guards={})
    assert ok_thx is False

    # Explicit English / Telugu goodbyes ARE accepted.
    st_bye = CallRuntimeState(
        call_id="hrc_bye", direction="inbound", language_code="en", language_name="English",
        has_opening=True, min_pitch_turns=1,
        caller_turns=["Tell me about parts", "Thanks, that's all, bye!"],
        agent_turns=["Hello!", "We supply two-wheeler parts.", "Anything else?"],
    )
    assert evaluate_end_call_guard(st_bye, outcome="INFORMATION_PROVIDED", claim_guards={})[0] is True

    st_te_bye = CallRuntimeState(
        call_id="hrc_tebye", direction="inbound", language_code="te", language_name="Telugu",
        has_opening=True, min_pitch_turns=1,
        caller_turns=["సరే అండీ, ఇంకేం లేదు, ఉంటాను"],
        agent_turns=["Hello!", "సరే అండీ, మీ వివరాలు ఇచ్చాను."],
    )
    assert evaluate_end_call_guard(st_te_bye, outcome="COMPLETED", claim_guards={})[0] is True

    # Non-soft outcomes (DNC, Collection PROMISE-TO-PAY) stay unaffected.
    st_col = CallRuntimeState(
        call_id="hrc_col", direction="outbound", language_code="te", language_name="Telugu",
        has_opening=True, min_pitch_turns=1,
        caller_turns=["రేపు కడతాను"],
        agent_turns=["Hello!", "ఎప్పుడు కడతారు అండీ?"],
    )
    assert evaluate_end_call_guard(st_col, outcome="PROMISE-TO-PAY", claim_guards={})[0] is True


def test_stt_active_scoping_regional_switch_guard_and_barge_in_presets() -> None:
    from headroom.blueprint import normalize_blueprint, validate_blueprint
    from headroom.worker.language import (
        detect_spoken_language,
        requested_language,
        stt_languages_for_active,
    )
    from headroom.worker.session import build_turn_handling, resolve_vad_timings

    # Active STT scoping locks regional calls to [lang, "en"], preventing Telugu->Hindi drift.
    assert stt_languages_for_active(
        "te", default_language="English", supported_languages=["English", "Telugu", "Hindi"], auto_detect=True
    ) == ["te", "en"]
    assert stt_languages_for_active(
        "hi", default_language="English", supported_languages=["English", "Telugu", "Hindi"], auto_detect=True
    ) == ["hi", "en"]
    assert stt_languages_for_active(
        "en", default_language="English", supported_languages=["English", "Telugu", "Hindi"], auto_detect=True
    ) == ["en", "te", "hi"]
    assert stt_languages_for_active(
        "en", default_language="English", supported_languages=["English", "Telugu", "Hindi"], auto_detect=False, allow_switch=False
    ) == ["en"]

    # Local per-clause negation & complaint/meta-question guards.
    assert requested_language("తెలుగు మాట్లాడండి ప్లీజ్, నాకు ఇంగ్లీష్ రాదు.") == "te"
    assert requested_language("నాకు హిందీ రాదు, తెలుగులో మాట్లాడండి") == "te"
    assert requested_language("హిందీ వద్దు తెలుగులో చెప్పండి") == "te"
    assert requested_language("తెలుగు మాట్లాడండి, హిందీ వద్దు") == "te"
    assert requested_language("హిందీలో ఎందుకు మాట్లాడుతున్నారు?") is None
    assert requested_language("హిందీలో మాట్లాడనా…") is None
    assert requested_language("Why are you speaking Hindi?") is None
    assert requested_language("Stop speaking Hindi") is None
    assert requested_language("हिंदी क्यों बोल रहे हो?") is None
    assert requested_language("क्या आप तेलुगु में बात कर सकते हैं?") == "te"
    assert requested_language("हिंदी में बोलिए") == "hi"

    # Single Devanagari mis-transcription during an active Telugu call must NOT flip language.
    assert detect_spoken_language(
        "मेरा दोनों प्रोडक्ट डिटेल्स भेजा।",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        recent_caller_turns=["తెలుగు మాట్లాడండి ప్లీజ్", "मेरा दोनों प्रोडक्ट डिटेल्स भेजा।"],
        allow_auto=True,
    ) is None
    # Two consecutive Hindi turns DO switch smoothly.
    assert detect_spoken_language(
        "मुझे बाइक के पार्ट्स चाहिए।",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        recent_caller_turns=["आपसे कुछ पूछना है।", "मुझे बाइक के पार्ट्स चाहिए।"],
        allow_auto=True,
    ) == "hi"
    # Explicit request switches in 1 turn even between regional languages.
    assert detect_spoken_language(
        "हिंदी में बोलिए",
        current_code="te",
        supported_languages=["English", "Telugu", "Hindi"],
        recent_caller_turns=["తెలుగులో చెప్పండి", "हिंदी में बोलिए"],
        allow_auto=True,
    ) == "hi"

    # vad_preset & barge-in turn_handling honoring explicit 0 and custom bounds.
    assert resolve_vad_timings({"vad_preset": "fast"}) == (0.25, 0.70)
    assert resolve_vad_timings({"vad_preset": "balanced"}) == (0.30, 0.75)
    assert resolve_vad_timings({"vad_preset": "patient"}) == (0.50, 1.80)
    assert resolve_vad_timings({"vad_preset": "custom", "vad_min_silence": 0.42, "endpointing_max_delay": 1.2}) == (0.42, 1.2)
    th = build_turn_handling({
        "vad_preset": "balanced",
        "interrupt_min_words": 0,
        "interrupt_min_seconds": 0.45,
        "resume_false_interruption": True,
        "false_interruption_timeout": 1.20,
    })
    assert th["interruption"] == {
        "mode": "vad",
        "min_duration": 0.45,
        "min_words": 0,
        "resume_false_interruption": True,
        "false_interruption_timeout": 1.20,
    }
    assert th["endpointing"]["max_delay"] == 0.75

    # Noisy-India defaults when fields are omitted.
    th_def = build_turn_handling({})
    assert th_def["interruption"]["min_words"] == 2
    assert th_def["interruption"]["min_duration"] == 0.50
    assert th_def["interruption"]["resume_false_interruption"] is True
    assert th_def["interruption"]["false_interruption_timeout"] == 1.0
    assert th_def["endpointing"] == {"min_delay": 0.05, "max_delay": 0.70}

    from headroom.worker.session import resolve_vad_options

    vad_opts = resolve_vad_options({"vad_preset": "noisy_india"})
    assert vad_opts == {
        "min_silence_duration": 0.30,
        "min_speech_duration": 0.15,
        "activation_threshold": 0.60,
        "deactivation_threshold": 0.42,
        "prefix_padding_duration": 0.30,
    }

    # Schema bounds catch invalid barge-in overrides cleanly.
    bad_bp = normalize_blueprint({"voice_and_model": {"vad_threshold": 1.5, "interrupt_min_seconds": 0.05}})
    errs = validate_blueprint(bad_bp)
    assert any("vad_threshold" in e for e in errs)
    assert any("interrupt_min_seconds" in e for e in errs)
    good_bp = normalize_blueprint({
        "voice_and_model": {
            "vad_preset": "balanced",
            "vad_threshold": 0.75,
            "vad_min_speech": 0.25,
            "vad_min_silence": 0.30,
            "interrupt_min_seconds": 0.45,
            "interrupt_min_words": 0,
            "resume_false_interruption": True,
            "false_interruption_timeout": 1.20,
        }
    })
    assert validate_blueprint(good_bp) == []


def test_short_yes_cues_hello_exclusion_and_single_turn_verify_prompt() -> None:
    from headroom.blueprint import compile_system_prompt, normalize_blueprint

    def _fresh_state() -> CallRuntimeState:
        return CallRuntimeState(
            call_id="hrc_ver", direction="outbound", language_code="te", language_name="Telugu",
            verification_enabled=True, verification_skip_on_short_yes=True,
        )

    for cue in ("అవును", "చెప్పండి", "ఆ బోలియే.", "హా", "yes", "go ahead", "boliye"):
        st = _fresh_state()
        assert maybe_auto_verify_short_yes(st, cue) is True, f"expected verify for {cue!r}"
        assert st.verified is True and "verify_caller" in st.succeeded_tools

    for blocked in ("హలో.", "Hello", "హాయ్", "కాదు", "రాంగ్ నంబర్", "బిజీ", "no", "wrong number"):
        st = _fresh_state()
        assert maybe_auto_verify_short_yes(st, blocked) is False, f"expected block for {blocked!r}"
        assert st.verified is False

    # Verification prompt emits same-turn verify_caller rule only when verification.enabled=True,
    # and Call Data instructs the model to use ONLY provided fields without mentioning missing ones.
    bp_on = normalize_blueprint({"verification": {"enabled": True, "rule": "Confirm contact."}})
    p_on = compile_system_prompt(bp_on, {"customer_name": "Test Shop", "amount": 5000, "_internal_flag": True})
    assert "SAME turn" in p_on and "never emit a silent tool-only turn" in p_on
    assert "never mention or apologize for missing fields" in p_on.lower()
    assert "only the facts listed below" in p_on.lower()
    assert "_internal_flag" not in p_on
    assert "invoice_number" not in p_on and "due_date" not in p_on

    bp_off = normalize_blueprint({"verification": {"enabled": False}})
    p_off = compile_system_prompt(bp_off, {"customer_name": "Test Caller"})
    assert "verify_caller(confirmed=true)" not in p_off


def test_strip_foreign_indic_words_removes_malayalam_leak_in_telugu() -> None:
    from headroom.worker.evidence import fallback_goodbye_for_language, has_closing_thanks, strip_foreign_indic_words
    from headroom.worker.tools import should_cancel_tool_reply

    mixed = "సరే అండి. മുഴువൻ మొత్తం ₹1,50,260 చెల్లించండి — Acme Automotive"
    cleaned = strip_foreign_indic_words(mixed, "te")
    assert "മുഴ" not in cleaned
    assert "సరే అండి." in cleaned and "మొత్తం ₹1,50,260 చెల్లించండి" in cleaned and "Acme Automotive" in cleaned
    # Kannada digits inside Telugu date normalize cleanly to ASCII instead of disappearing.
    assert strip_foreign_indic_words("ఒక వారం అంటే ೨೦೨೬-೧೨-೨೯న", "te") == "ఒక వారం అంటే 2026-12-29న"
    # English mode preserves text untouched.
    assert strip_foreign_indic_words("Hello నమస్కారం world", "en") == "Hello నమస్కారం world"

    # end_call must NOT cancel Round 2 if Round 1 only said "సరే అండి," without thanks/goodbye.
    ec = [SimpleNamespace(name="end_call")]
    assert should_cancel_tool_reply(ec, [SimpleNamespace(output='{"ok": true}')], spoke_text=True, last_agent_text="సరే అండి,") is False
    assert should_cancel_tool_reply(
        ec, [SimpleNamespace(output='{"ok": true}')], spoke_text=True,
        last_agent_text="ధన్యవాదాలు అండి, డిసెంబర్ 29న చెల్లిస్తారని నమోదు చేశాను. మంచి రోజు అండి.",
    ) is True
    assert has_closing_thanks(fallback_goodbye_for_language("te")) is True
    assert has_closing_thanks(fallback_goodbye_for_language("en")) is True


@pytest.mark.asyncio
async def test_wait_and_close_session_speaks_fallback_goodbye_when_missing() -> None:
    from headroom.worker.session import wait_and_close_session

    events: list[str] = []

    class _FakeHandle:
        async def wait_for_playout(self) -> None:
            events.append("goodbye_playout")

    class _FakeSession:
        current_speech = None
        agent_state = "listening"

        async def say(self, text: str, allow_interruptions: bool = False):
            events.append(f"say:{text}:{allow_interruptions}")
            return _FakeHandle()

        async def aclose(self) -> None:
            events.append("aclose")

    async def _noop_sleep(_sec: float) -> None:
        pass

    await wait_and_close_session(
        _FakeSession(),
        sip_drain_seconds=1.2,
        initial_grace_seconds=0.0,
        sleep=_noop_sleep,
        goodbye_check=lambda: False,
        fallback_goodbye="Thank you!",
    )
    assert events == ["say:Thank you!:False", "goodbye_playout", "aclose"]


def test_build_llm_stt_tts_golden_config_and_openai_fallback(monkeypatch) -> None:
    import sys
    from types import SimpleNamespace
    from headroom.worker.session import _build_llm, _build_stt, _build_tts

    captured: dict[str, dict] = {}

    class _CapLLM:
        def __init__(self, **kw):
            captured["llm"] = kw

    class _CapSmallestSTT:
        def __init__(self, **kw):
            captured["smallest_stt"] = kw

    class _CapOpenAISTT:
        def __init__(self, **kw):
            captured["openai_stt"] = kw

    class _CapTTS:
        def __init__(self, **kw):
            captured["tts"] = kw

    monkeypatch.setenv("SMALLEST_TTS_VOICE_ID", "voice_golden123")
    monkeypatch.setitem(
        sys.modules,
        "livekit.plugins",
        SimpleNamespace(
            openai=SimpleNamespace(LLM=_CapLLM, STT=_CapOpenAISTT),
            smallestai=SimpleNamespace(STT=_CapSmallestSTT, TTS=_CapTTS),
        ),
    )

    _build_llm({})
    assert captured["llm"]["model"] == "gpt-5.4-mini"
    assert captured["llm"]["service_tier"] == "priority"
    assert captured["llm"]["reasoning_effort"] == "none"

    _build_stt(
        {"stt_provider": "smallest", "stt_model": "pulse", "supported_languages": ["Telugu", "Hindi", "English"]},
        company_name="Acme",
        agent_name="Priya",
    )
    assert captured["smallest_stt"]["model"] == "pulse"
    assert captured["smallest_stt"]["language"] == "indic"
    assert captured["smallest_stt"]["endpointing_timeout_ms"] == 300
    assert captured["smallest_stt"]["sample_rate"] == 16000

    # gpt-4o-transcribe rejects language lists; verify safe auto-detect fallback.
    _build_stt(
        {"stt_provider": "openai", "stt_model": "gpt-4o-transcribe", "default_language": "Telugu", "supported_languages": ["Telugu", "Hindi", "English"]},
        company_name="Acme",
        agent_name="Priya",
    )
    assert captured["openai_stt"]["detect_language"] is True
    assert captured["openai_stt"]["language"] == ""
    assert captured["openai_stt"]["turn_detection"]["silence_duration_ms"] == 280

    _build_tts({})
    assert captured["tts"]["sample_rate"] == 24000
    assert captured["tts"]["max_buffer_delay_ms"] == 3000
    assert captured["tts"]["use_continuations"] is True

    # Explicit 0 buffer must be honored, never coerced back to 3000.
    _build_tts({"tts_max_buffer_ms": 0, "tts_use_continuations": False})
    assert captured["tts"]["max_buffer_delay_ms"] == 0
    assert captured["tts"]["use_continuations"] is False

    # Alias stt_provider='pulse' routes to SmallestAI Pulse, and mismatched pairs never crash upstream.
    captured.clear()
    _build_stt({"stt_provider": "pulse"}, company_name="Acme", agent_name="Priya")
    assert captured["smallest_stt"]["model"] == "pulse"
    assert captured["smallest_stt"]["language"] == "indic"

    captured.clear()
    _build_stt({"stt_provider": "openai", "stt_model": "pulse"}, company_name="Acme", agent_name="Priya")
    assert captured["openai_stt"]["model"] == "gpt-transcribe"

    captured.clear()
    _build_stt({"stt_provider": "smallest", "stt_model": "gpt-transcribe"}, company_name="Acme", agent_name="Priya")
    assert captured["smallest_stt"]["model"] == "pulse"


def test_noise_filter_neural_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from headroom.worker.session import _make_noise_filter

    assert _make_noise_filter({"noise_cancellation": "off"}) is None

    # Mock hush available: returns hush.noise_suppression(strength=0.65, atten_lim_db=100.0).
    hush_calls: list[dict] = []

    def _fake_ns(*, strength: float, atten_lim_db: float):
        hush_calls.append({"strength": strength, "atten_lim_db": atten_lim_db})
        return {"plugin": "hush", "strength": strength}

    monkeypatch.setitem(
        sys.modules,
        "livekit.plugins",
        SimpleNamespace(hush=SimpleNamespace(noise_suppression=_fake_ns)),
    )
    out = _make_noise_filter({"noise_cancellation": "neural", "neural_noise_strength": 0.65})
    assert out == {"plugin": "hush", "strength": 0.65}
    assert hush_calls == [{"strength": 0.65, "atten_lim_db": 100.0}]

    # Fallback when hush raises / is unavailable and livekit.rtc is absent -> returns None cleanly.
    def _boom_ns(**_kw):
        raise ImportError("hush missing")

    monkeypatch.setitem(
        sys.modules,
        "livekit.plugins",
        SimpleNamespace(hush=SimpleNamespace(noise_suppression=_boom_ns)),
    )
    monkeypatch.setitem(sys.modules, "livekit", SimpleNamespace())
    assert _make_noise_filter({"noise_cancellation": "neural"}) is None


def test_has_explicit_farewell_matches_only_true_closings() -> None:
    from headroom.worker.evidence import has_explicit_farewell

    # True end-of-call farewells
    assert has_explicit_farewell("ధన్యవాదాలు అండి, నమస్కారం.") is True
    assert has_explicit_farewell("మీరే చెప్పినట్టు నోట్ చేస్తాను. ధన్యవాదాలు, నమస్కారం.") is True
    assert has_explicit_farewell("Thank you for your time, have a great day!") is True
    assert has_explicit_farewell("Thank you, goodbye.") is True
    assert has_explicit_farewell("धन्यवाद जी, नमस्कार।") is True

    # Must NOT match openings, questions, or mid-call thanks
    assert has_explicit_farewell("నమస్కారం అండి, నేను Ria మాట్లాడుతున్నాను. Vicky గారితో మాట్లాడుతున్నానా అండి?") is False
    assert has_explicit_farewell("ధన్యవాదాలు అండి, మీ మీద పది వేల రూపాయల పెండింగ్ ఉంది. అది ఎప్పుడు చెల్లించగలరు?") is False
    assert has_explicit_farewell("Thank you, I will check that for you.") is False
    assert has_explicit_farewell("Thank you! How else can I help you?") is False


def test_should_suppress_pickup_hello_guards() -> None:
    from headroom.worker.session import should_suppress_pickup_hello

    # Overlapping bare pickup greetings before/right after opening finishes are suppressed once.
    assert should_suppress_pickup_hello(
        "Hello?", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=0, opening_finished_ts=0.0, now_ts=1.4,
    ) is True
    assert should_suppress_pickup_hello(
        "హలో అండి", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=10.5,
    ) is True
    assert should_suppress_pickup_hello(
        "हेलो जी", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=11.0,
    ) is True

    # Real confirmations, second 'Hello?', late 'Hello?', or already-verified turns are NEVER suppressed.
    assert should_suppress_pickup_hello(
        "Hello, yes speaking", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=10.5,
    ) is False
    assert should_suppress_pickup_hello(
        "Hello? చెప్పండి", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=10.5,
    ) is False
    assert should_suppress_pickup_hello(
        "చెప్పండి", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=10.5,
    ) is False
    assert should_suppress_pickup_hello(
        "Hello?", has_opening=True, verified=False, already_suppressed=True,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=10.5,
    ) is False
    assert should_suppress_pickup_hello(
        "Hello?", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=1, opening_finished_ts=10.0, now_ts=14.0,
    ) is False
    assert should_suppress_pickup_hello(
        "Hello?", has_opening=True, verified=False, already_suppressed=False,
        agent_turns_count=2, opening_finished_ts=10.0, now_ts=10.5,
    ) is False


@pytest.mark.asyncio
async def test_tts_clauses_normalize_indic_digits_and_kannada_hindi_trigger() -> None:
    from headroom.worker.evidence import iter_tts_clauses
    from headroom.worker.language import requested_language

    async def _gen(items: list[str]):
        for x in items:
            yield x

    out = [
        c
        async for c in iter_tts_clauses(
            _gen(["మీ ౧౪,౨౭౦ రూపాయల పెండింగ్ ఉంది."]),
            active_lang_code_fn=lambda: "te",
            first_clause_chars=60,
        )
    ]
    joined = " ".join(out)
    assert "14,270" in joined
    assert "౧" not in joined
    assert requested_language("ಹಿಂದಿ ಹಿಂದಿ ಮೇ ಬಾತ್ ಕರೋನ") == "hi"


@pytest.mark.asyncio
async def test_away_timer_cancels_when_caller_returns_and_skips_terminal() -> None:
    import asyncio
    from headroom.worker.session import AwayTimerController

    events: list[str] = []
    terminal = [False]

    async def _prompt() -> None:
        events.append("prompt")

    async def _close() -> None:
        events.append("close")

    ctrl = AwayTimerController(
        timeout_seconds=3.0,
        is_terminal=lambda: terminal[0],
        prompt_away=_prompt,
        close_away=_close,
        sleep=lambda _s: asyncio.sleep(0.05),
    )
    ctrl.schedule()
    await asyncio.sleep(0.01)
    ctrl.cancel()
    await asyncio.sleep(0.08)
    assert events == ["prompt"]

    # If uncancelled and non-terminal, it completes and calls close once.
    ctrl.schedule()
    await asyncio.sleep(0.09)
    assert events == ["prompt", "prompt", "close"]

    # Terminal calls never schedule away prompts.
    terminal[0] = True
    assert ctrl.schedule() is None


def test_no_telugu_and_fast_devanagari_switch_to_hindi() -> None:
    from headroom.worker.language import detect_spoken_language

    # Explicit "no Telugu" phrases switch immediately when Hindi is supported.
    for phrase in (
        "Madam, Telugu nahi aati madam.",
        "తెలుగు నియాతి మేడం",
        "తెలుగు రాదు",
        "madam तेल को नहीं आती madam.",
        "तेलुगु नहीं आती",
    ):
        assert detect_spoken_language(
            phrase, current_code="te", supported_languages=["Telugu", "Hindi", "English"], allow_auto=True
        ) == "hi", phrase

    # Does NOT switch if Hindi is not supported.
    assert detect_spoken_language(
        "Madam, Telugu nahi aati madam.", current_code="te", supported_languages=["Telugu", "English"], allow_auto=True
    ) is None

    # Full Hindi sentence (>= 6 Devanagari chars) switches on Turn 1 (no prior Telugu speech).
    assert detect_spoken_language(
        "मैं कल पेमेंट करता हूँ", current_code="te", supported_languages=["Telugu", "Hindi", "English"], allow_auto=True
    ) == "hi"
    # Mid-call after prior Telugu speech, a single Devanagari turn stays guarded (needs 2 consecutive turns).
    assert detect_spoken_language(
        "मैं कल पेमेंट करता हूँ",
        current_code="te",
        supported_languages=["Telugu", "Hindi", "English"],
        recent_caller_turns=["అవును చెప్పండి", "मैं कल पेमेंट करता हूँ"],
        allow_auto=True,
    ) is None

    # Short stray Pulse noise ('हाँ।', 'हम्म', 'आज') must NOT flip Telugu -> Hindi.
    for noise in ("हाँ।", "हम्म", "आज", "जी"):
        assert detect_spoken_language(
            noise, current_code="te", supported_languages=["Telugu", "Hindi", "English"], allow_auto=True
        ) is None, noise


def test_normalize_dotted_initials_for_tts() -> None:
    from headroom.worker.evidence import normalize_dotted_initials, speakable

    assert normalize_dotted_initials("B.A.Automobiles Proddatur") == "B A Automobiles Proddatur"
    assert normalize_dotted_initials("A.R. Bike Spares") == "A R Bike Spares"
    assert normalize_dotted_initials("a.k.automobiles") == "a k automobiles"
    assert normalize_dotted_initials("Pending ₹12.50 today.") == "Pending ₹12.50 today."
    assert normalize_dotted_initials("Grade A.") == "Grade A."
    assert speakable("**B.A.Automobiles** Proddatur") == "B A Automobiles Proddatur"
