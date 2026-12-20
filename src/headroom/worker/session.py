"""Generic Blueprint v2 LiveKit Voice Session (zero product coupling, full usage metering)."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import re
import time
from typing import Any, AsyncIterable

from headroom.blueprint import (
    code_to_lang,
    compile_system_prompt,
    lang_to_code,
    resolve_opening_text,
)
from headroom.worker.control_client import WorkerControlClient
from headroom.worker.evidence import (
    FINAL_GOODBYE_DIRECTIVE,
    clean_stt_text,
    is_off_language_english,
    is_passive_invitation,
    speakable,
)
from headroom.worker.language import build_stt_keywords, build_stt_languages
from headroom.worker.metrics import UsageCollector
from headroom.worker.recording import read_recording_bytes, timed, transcribe_backup_wav, wav_bytes
from headroom.worker.tools import CallRuntimeState, build_call_tools

log = logging.getLogger("headroom.worker.session")

_SHORT_YES_WORDS: frozenset[str] = frozenset(
    {
        "yes", "yeah", "yep", "speaking", "ok", "okay", "sure", "haan", "han", "ji",
        "హా", "ఆఁ", "అవును", "అవునండి", "అవునండీ", "జీ", "సరే", "ఓకే", "నేనే",
        "हाँ", "हां", "हा", "हाँजी",
        "ಹೌದು", "ಸರಿ", "ಆಗಲಿ", "ನಾನೇ", "ಹೌದ್ರಿ", "ಹೌದುರೀ", "ಹಾ",
        "ஆம்", "ஆமா", "சரி",
        "അതെ", "ശരി",
    }
)
_AFFIRMATIVE_TURN_RE = re.compile(
    r"(?:అవును|అవునండి|అవునండీ|నేనే|మాట్లాడుతున్నా|చెప్పండి|"
    r"हाँ|हां|जी|मैं\s+बोल|"
    r"ಹೌದು|ನಾನೇ|ಹೇಳಿ|"
    r"ஆம்|ஆமா|சொல்லுங்க|"
    r"അതെ|പറയൂ|"
    r"\byes\b|\bspeaking\b|\bthis\s+is\b)",
    re.I,
)
_NEGATIVE_ID_RE = re.compile(
    r"(?:కాదు|రాంగ్|తప్పు|wrong|not\s+me|नहीं|गलत|ಬಿజీ|బిజీ|busy|"
    r"ತಪ್ಪು|ಅಲ್ಲ|தவறு|இல்லை|അല്ല|തെറ്റ്)",
    re.I,
)
_REFUSAL_RE = re.compile(
    r"కుదర|లేదు|లేదండ|కాదు|అవ్వదు|చేయలే[నున]|కట్టలే[నున]|కట్ట[నున]|చెల్లించ[నున]|ఇవ్వ[నున]|ఇయ్య[నున]|చేయన"
    r"|नहीं|नही|मुश्किल|नहीं दूँ|नहीं दूंग|नहीं भरूँ|नहीं भरूंग|नहीं देंगे"
    r"|ಆಗಲ್ಲ|ಆಗೋದಿಲ್ಲ|ಮಾಡಲ್ಲ|ಕೊಡಲ್ಲ|ಕಟ್ಟಲ್ಲ|ಕಟ್ಲಾರೆ|ಇಲ್ಲ|ಸಾಧ್ಯವಿಲ್ಲ|ಮಾಡೋಕಾಗಲ್ಲ|ಕೊಡೋಕಾಗಲ್ಲ"
    r"|முடியாது|வேண்டாம்|பண்ண\s*மாட்டேன்|இல்லை"
    r"|കഴിയില്ല|വേണ്ട|അല്ല"
    r"|can'?t|cannot|not possible|won'?t pay|will not pay|\bno\b",
    re.I,
)


def maybe_auto_verify_short_yes(state: CallRuntimeState, text: str) -> bool:
    """Auto-verify caller on short affirmative replies when skip_on_short_yes is enabled."""
    if state.verified or not state.verification_enabled or not state.verification_skip_on_short_yes:
        return False
    clean = str(text or "").strip()
    if not clean:
        return False
    if _REFUSAL_RE.search(clean) or _NEGATIVE_ID_RE.search(clean):
        return False
    matched = False
    if is_passive_invitation(clean):
        matched = True
    else:
        words = [w.strip(".,!?।—") for w in clean.lower().split() if w.strip(".,!?।—")]
        if words and set(words) <= _SHORT_YES_WORDS:
            matched = True
        elif len(words) <= 8 and bool(_AFFIRMATIVE_TURN_RE.search(clean)):
            matched = True
    if matched:
        state.verified = True
        if not state.verification_note:
            state.verification_note = "short_yes_auto"
            state.extracted_data.setdefault("verification_note", "short_yes_auto")
        state.succeeded_tools.add("verify_caller")
        log.info("Auto-verified caller via short_yes_auto on %s", state.call_id)
    return matched


def normalize_routing_slot(raw: str | None) -> str:
    """Normalize SIP toUser / sip.trunkPhoneNumber whether carrier sends '770001' or '+770001'."""
    text = str(raw or "").strip()
    if text.startswith("sip:"):
        text = text[4:]
    text = text.split("@", 1)[0].split(";", 1)[0]
    return text.lstrip("+").strip()


def extract_claim_hints(job_metadata: str, room_participants: list[Any]) -> tuple[str | None, str | None]:
    """Return (call_id, routing_slot) from job metadata (outbound) or SIP attributes (inbound)."""
    call_id: str | None = None
    routing_slot: str | None = None
    if job_metadata:
        try:
            meta = json.loads(job_metadata)
            if isinstance(meta, dict):
                call_id = str(meta.get("call_id") or "").strip() or None
                if meta.get("routing_slot"):
                    routing_slot = normalize_routing_slot(str(meta["routing_slot"]))
        except json.JSONDecodeError:
            pass

    for part in room_participants:
        attrs = dict(getattr(part, "attributes", None) or {})
        if not routing_slot:
            for attr_key in ("sip.trunkPhoneNumber", "sip.phoneNumberTo", "headroom.routing_slot"):
                raw_val = attrs.get(attr_key)
                if raw_val:
                    norm = normalize_routing_slot(raw_val)
                    if norm.isdigit():
                        routing_slot = norm
                        break
        if not call_id and attrs.get("headroom.call_id"):
            call_id = str(attrs["headroom.call_id"]).strip()
    return call_id, routing_slot


MIN_RECORDING_BYTES = 101


async def finalize_and_upload_recording(
    session: Any,
    *,
    call_id: str,
    control: WorkerControlClient,
) -> str | None:
    """Flush RecorderIO, verify .ogg exists and is >100 bytes, upload, and unlink temp file."""
    rec_io = getattr(session, "_recorder_io", None)
    rec_path_raw = getattr(rec_io, "output_path", None) if rec_io is not None else None
    if rec_io is not None and hasattr(rec_io, "aclose"):
        try:
            await rec_io.aclose()
        except Exception:
            log.debug("RecorderIO close skipped for %s", call_id)
    if not rec_path_raw:
        return None
    from pathlib import Path

    rec_path = Path(rec_path_raw)
    try:
        if not rec_path.is_file() or rec_path.stat().st_size < MIN_RECORDING_BYTES:
            log.info("Skipping empty/tiny recording for %s (%s)", call_id, rec_path)
            rec_path.unlink(missing_ok=True)
            return None
        ogg_bytes = read_recording_bytes(rec_path)
        if not ogg_bytes or len(ogg_bytes) < MIN_RECORDING_BYTES:
            return None
        ref = await control.upload_recording(call_id, ogg_bytes)
        rec_path.unlink(missing_ok=True)
        return ref
    except Exception:
        log.warning("Recording upload failed for %s", call_id)
        return None


def _build_llm(vm: dict[str, Any]) -> Any:
    from livekit.plugins import openai

    model = str(vm.get("llm_model") or "gpt-6-luna").strip()
    kwargs: dict[str, Any] = {
        "model": model,
        "max_completion_tokens": int(vm.get("max_completion_tokens") or 220),
        "parallel_tool_calls": bool(vm.get("parallel_tool_calls", True)),
    }
    tier = str(vm.get("service_tier") or "priority").strip()
    if tier:
        kwargs["service_tier"] = tier
    if model.startswith(("gpt-5", "gpt-6")):
        kwargs["reasoning_effort"] = "none"
    else:
        kwargs["temperature"] = float(vm.get("temperature") or 0.3)
    return openai.LLM(**kwargs)


def _build_stt(vm: dict[str, Any], *, company_name: str, agent_name: str) -> Any:
    from livekit.plugins import openai

    default_lang = str(vm.get("default_language") or "English")
    supported = list(vm.get("supported_languages") or [default_lang])
    stt_langs = build_stt_languages(default_lang, supported)
    keywords = build_stt_keywords(
        company_name=company_name,
        agent_name=agent_name,
        configured_keywords=list(vm.get("stt_keywords") or []),
    )
    stt_model = str(vm.get("stt_model") or "gpt-transcribe").strip()
    return openai.STT(
        model=stt_model,
        language=stt_langs if len(stt_langs) > 1 else stt_langs[0],
        keywords=keywords or None,
        use_realtime=True,
    )


def _build_tts(vm: dict[str, Any]) -> Any:
    from livekit.plugins import smallestai

    model = str(vm.get("tts_model") or "lightning_v3.1_pro").strip()
    env_voice = os.getenv("SMALLEST_TTS_VOICE_ID", "").strip()
    voice_id = str(vm.get("tts_voice") or "").strip() or env_voice
    # SmallestAI lightning_v3* rejects legacy slug names like 'rohan' with "Invalid input data";
    # fall back cleanly to env SMALLEST_TTS_VOICE_ID (voice_* format) when needed.
    if model.startswith("lightning_v3") and voice_id and not voice_id.startswith("voice_") and env_voice:
        log.warning("tts_voice %r is incompatible with %s; falling back to SMALLEST_TTS_VOICE_ID", voice_id, model)
        voice_id = env_voice
    return smallestai.TTS(
        model=model,
        voice_id=voice_id or None,
        speed=float(vm.get("tts_speed") or 1.0),
        language="auto",
        number_pronunciation_language=os.getenv("SMALLEST_NUMBER_LANGUAGE", "en"),
        max_buffer_flush_ms=int(vm.get("tts_max_buffer_ms") or 100),
    )


async def wait_and_close_session(
    sess: Any,
    *,
    sip_drain_seconds: float = 1.8,
    max_wait_seconds: float = 12.0,
    initial_grace_seconds: float = 0.6,
    sleep: Any = asyncio.sleep,
) -> None:
    """Wait for active goodbye TTS playout to finish plus SIP buffer drain before closing room."""
    if sess is None:
        return
    deadline = time.monotonic() + max(0.5, max_wait_seconds)
    # Give LLM/TTS a brief moment to kick off the goodbye speech after end_call returns.
    if initial_grace_seconds > 0:
        await sleep(initial_grace_seconds)

    while time.monotonic() < deadline:
        speech = getattr(sess, "current_speech", None)
        is_done = bool(speech.done()) if (speech is not None and callable(getattr(speech, "done", None))) else True
        if speech is not None and not is_done and callable(getattr(speech, "wait_for_playout", None)):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                await asyncio.wait_for(speech.wait_for_playout(), timeout=remaining)
            except Exception:
                break
            continue
        agent_state = str(getattr(sess, "agent_state", "") or "").lower()
        if agent_state in ("thinking", "speaking"):
            await sleep(0.15)
            continue
        break

    if sip_drain_seconds > 0:
        await sleep(sip_drain_seconds)
    await sess.aclose()


def _build_vad(vm: dict[str, Any]) -> Any:
    from livekit.plugins import silero

    # livekit-agents TurnDetector enforces min_silence_duration >= 0.25s.
    min_silence = max(0.25, float(vm.get("vad_min_silence") or 0.30))
    return silero.VAD.load(
        min_speech_duration=float(vm.get("vad_min_speech") or 0.25),
        min_silence_duration=min_silence,
        activation_threshold=float(vm.get("vad_threshold") or 0.80),
        force_cpu=True,
    )


def is_sip_participant(part: Any) -> bool:
    """Return True when a LiveKit RemoteParticipant represents a SIP telephony leg."""
    identity = str(getattr(part, "identity", "") or "").lower()
    if identity.startswith(("sip-", "sip_")):
        return True
    attrs = getattr(part, "attributes", None) or {}
    if isinstance(attrs, dict) and any(str(k).startswith("sip.") for k in attrs):
        return True
    kind = getattr(part, "kind", None)
    if kind == 3 or str(kind or "").upper().endswith("SIP"):
        return True
    return False


async def wait_for_sip_participant(
    room: Any,
    *,
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.2,
    sleep: Any = asyncio.sleep,
) -> Any | None:
    """Wait briefly for a SIP remote participant to appear before starting an outbound voice session."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        parts = getattr(room, "remote_participants", None) or {}
        values = parts.values() if isinstance(parts, dict) else parts
        for part in values:
            if is_sip_participant(part):
                return part
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await sleep(min(poll_interval, remaining))


async def handle_job(ctx: Any) -> None:
    """LiveKit worker entrypoint for all unified Blueprint v2 calls."""
    from livekit.agents import Agent, AgentSession
    from livekit.agents.voice import room_io

    await ctx.connect()
    control = WorkerControlClient.from_env()

    try:
        call_id_hint, slot_hint = extract_claim_hints(
            str(getattr(ctx.job, "metadata", "") or ""),
            list(ctx.room.remote_participants.values()),
        )
        if not call_id_hint and not slot_hint:
            await asyncio.sleep(0.35)
            call_id_hint, slot_hint = extract_claim_hints(
                str(getattr(ctx.job, "metadata", "") or ""),
                list(ctx.room.remote_participants.values()),
            )
        log.info("Claiming call in room=%s call_id=%s routing_slot=%s", ctx.room.name, call_id_hint, slot_hint)
        bundle = await control.claim_call(call_id=call_id_hint, routing_slot=slot_hint, room_name=ctx.room.name)
    except Exception:
        log.exception("Failed claiming call for room=%s; closing room", ctx.room.name)
        await control.close()
        await ctx.delete_room()
        return

    call_id = str(bundle["call_id"])
    direction = str(bundle.get("direction") or "inbound")
    bp = dict(bundle["blueprint"])
    vm = dict(bp.get("voice_and_model") or {})
    default_lang = str(vm.get("default_language") or "English")

    # Belt-and-suspenders guard: never mark answered, play greeting TTS, or start duration clock
    # on outbound calls unless a SIP participant is actually present in the room.
    if direction == "outbound":
        sip_part = await wait_for_sip_participant(ctx.room, timeout_seconds=5.0)
        if sip_part is None:
            log.warning("Aborting outbound call %s: no SIP participant joined room %s", call_id, ctx.room.name)
            try:
                await control.complete_call(
                    call_id,
                    {
                        "status": "failed",
                        "outcome": "FAILED",
                        "failure_reason": "no_sip_participant_joined",
                        "duration_seconds": 0,
                        "language": default_lang,
                        "extracted_data": {},
                        "turns": [],
                        "usage": {},
                        "latency": {},
                        "recording_ref": None,
                    },
                )
            finally:
                await control.close()
                try:
                    await ctx.delete_room()
                except Exception:
                    pass
            return

    call_start_wall = time.time()
    call_start_mono = time.monotonic()
    ident = dict(bp.get("identity") or {})
    labels = dict(bp.get("labels") or {})
    orch = dict(bp.get("orchestration") or {})
    ver = dict(bp.get("verification") or {})
    variables = dict(bundle.get("variables") or {})
    caller_history = str(bundle.get("caller_history") or "")

    caller_label = str(labels.get("caller_label") or "Customer")
    agent_label = str(labels.get("agent_label") or ident.get("agent_name") or "Assistant")
    default_code = lang_to_code(default_lang, default="en")
    entity_words = {
        *[str(w) for w in (vm.get("stt_keywords") or [])],
        str(ident.get("spoken_company_name") or ""),
        str(ident.get("agent_name") or ""),
    }

    state = CallRuntimeState(
        call_id=call_id,
        direction=direction,
        language_code=default_code,
        language_name=code_to_lang(default_code),
        supported_languages=list(vm.get("supported_languages") or [default_lang]),
        allow_language_switch=bool(vm.get("allow_language_switch", True)),
        anti_premature_hangup=bool(orch.get("anti_premature_hangup", True)),
        min_pitch_turns=int(orch.get("min_pitch_turns", 1) or 0),
        verification_enabled=bool(ver.get("enabled", False)),
        verification_skip_on_short_yes=bool(ver.get("skip_on_short_yes", False)),
    )
    usage = UsageCollector(model=str(vm.get("llm_model") or "gpt-6-luna"))
    turns_log: list[dict[str, Any]] = []
    recent_audio: deque[bytes] = deque(maxlen=400)  # ~20s PCM buffer at 50ms frames for recover()
    session_ref: dict[str, Any] = {}

    async def _close_after_reply(sip_drain_seconds: float = 1.8) -> None:
        if state.closing:
            return
        state.closing = True
        try:
            sess = session_ref.get("session")
            await wait_and_close_session(sess, sip_drain_seconds=sip_drain_seconds)
        except Exception:
            log.warning("Error during close_after_reply for %s", call_id)

    async def _on_switch_language(new_code: str, new_name: str) -> None:
        agent_obj = session_ref.get("agent")
        if agent_obj is not None:
            new_prompt = compile_system_prompt(bp, variables, caller_history, active_language=new_name)
            await agent_obj.update_instructions(new_prompt)
        log.info("Language switched for %s -> %s (%s)", call_id, new_name, new_code)

    async def _on_mark_finished() -> None:
        asyncio.create_task(_close_after_reply(1.8))

    class HeadroomVoiceAgent(Agent):
        def __init__(self, instructions: str, tools: list[Any]) -> None:
            super().__init__(instructions=instructions, tools=tools)

        async def stt_node(self, audio: AsyncIterable[Any], model_settings: Any) -> AsyncIterable[Any]:
            async def _tap() -> AsyncIterable[Any]:
                async for frame in audio:
                    data = getattr(frame, "data", None)
                    if data:
                        recent_audio.append(bytes(data))
                    yield frame

            async for ev in Agent.default.stt_node(self, _tap(), model_settings):
                yield ev

        async def tts_node(self, text: AsyncIterable[str], model_settings: Any) -> AsyncIterable[Any]:
            async def _guarded() -> AsyncIterable[str]:
                async for chunk in text:
                    cleaned = speakable(chunk)
                    if not cleaned:
                        continue
                    if is_off_language_english(
                        cleaned,
                        active_lang_code=state.language_code,
                        entity_words=entity_words,
                        finished=state.finished,
                    ):
                        log.info("Dropped off-language English chunk on %s (active=%s)", call_id, state.language_code)
                        continue
                    yield cleaned

            async for audio_frame in Agent.default.tts_node(self, _guarded(), model_settings):
                yield audio_frame

    tools = build_call_tools(
        blueprint=bp,
        end_call_schema=dict(bundle["end_call_schema"]),
        state=state,
        variables=variables,
        control=control,
        on_switch_language=_on_switch_language,
        on_mark_finished=_on_mark_finished,
    )
    agent = HeadroomVoiceAgent(instructions=str(bundle["system_prompt"]), tools=tools)
    session = AgentSession(
        vad=_build_vad(vm),
        stt=_build_stt(vm, company_name=str(ident.get("spoken_company_name") or ""), agent_name=agent_label),
        llm=_build_llm(vm),
        tts=_build_tts(vm),
        min_endpointing_delay=float(vm.get("endpointing_min_delay") or 0.05),
        max_endpointing_delay=float(vm.get("endpointing_max_delay") or 0.90),
        min_interruption_duration=float(vm.get("interrupt_min_seconds") or 0.70),
        min_interruption_words=int(vm.get("interrupt_min_words") or 2),
        resume_false_interruption=bool(vm.get("resume_false_interruption", False)),
        false_interruption_timeout=float(vm.get("false_interruption_timeout") or 1.50),
        preemptive_generation=bool(vm.get("preemptive_generation", True)),
        user_away_timeout=float(vm.get("user_away_timeout") or 10.0),
    )
    session_ref["agent"] = agent
    session_ref["session"] = session

    @session.on("metrics_collected")
    def _on_metrics(ev: Any) -> None:
        metric = getattr(ev, "metrics", None)
        if metric is None:
            return
        total_ms = usage.observe(metric)
        if total_ms and turns_log and turns_log[-1].get("speaker") == "agent":
            turns_log[-1]["ttft_ms"] = total_ms

    @session.on("conversation_item_added")
    def _on_item(ev: Any) -> None:
        item = getattr(ev, "item", None)
        role = str(getattr(item, "role", "") or "")
        raw_txt = getattr(item, "text_content", "") or ""
        text = clean_stt_text(raw_txt)
        if not text:
            return
        now_w = time.time()
        if role == "user":
            state.caller_turns.append(text)
            maybe_auto_verify_short_yes(state, text)
            turns_log.append(
                {
                    "speaker": "caller",
                    "label": caller_label,
                    "language": state.language_code,
                    "text": text,
                    "at": now_w,
                    "until": now_w,
                }
            )
        elif role == "assistant":
            interrupted = bool(getattr(item, "interrupted", False))
            if interrupted:
                state.interrupted_turns += 1
            state.agent_turns.append(text)
            turns_log.append(
                {
                    "speaker": "agent",
                    "label": agent_label,
                    "language": state.language_code,
                    "text": text,
                    "interrupted": interrupted,
                    "at": now_w,
                    "until": now_w,
                }
            )

    @session.on("user_state_changed")
    def _on_user_state(ev: Any) -> None:
        if getattr(ev, "new_state", "") == "away" and not state.closing:
            async def _check_away() -> None:
                if state.closing:
                    return
                await session.generate_reply(
                    instructions=f"Briefly check if the caller is still on the line in {state.language_name}."
                )
                await asyncio.sleep(float(vm.get("user_away_timeout") or 10.0))
                if not state.closing and not state.finished:
                    state.outcome = state.outcome or "CALLER_AWAY"
                    state.finished = True
                    await session.generate_reply(instructions=FINAL_GOODBYE_DIRECTIVE)
                    await _close_after_reply(1.8)

            asyncio.create_task(_check_away())

    await control.mark_answered(call_id, room_name=ctx.room.name)
    closed_evt = asyncio.Event()

    @session.on("close")
    def _on_close(_ev: Any) -> None:
        closed_evt.set()

    try:
        await session.start(
            agent=agent,
            room=ctx.room,
            record={
                "audio": True,
                "traces": False,
                "logs": False,
                "transcript": False,
                "constant_bit_rate": True,
            },
            room_options=room_io.RoomOptions(
                audio_input=room_io.AudioInputOptions(
                    auto_gain_control=bool(vm.get("auto_gain_control", False)),
                ),
            ),
        )

        opening = resolve_opening_text(bp, state.language_name, variables)
        if opening:
            await session.say(opening, allow_interruptions=True)

        # Wait until session ends or caller hangs up.
        await closed_evt.wait()
    except Exception as exc:
        log.exception("Voice session error on %s", call_id)
        if not state.finished:
            state.status = "failed"
            state.outcome = state.outcome or "FAILED"
            state.failure_reason = str(exc)[:300]
    finally:
        # Best-effort short backup check if caller said nothing on STT despite buffered audio.
        if not state.caller_turns and recent_audio and state.status != "failed":
            try:
                pcm = b"".join(recent_audio)
                if len(pcm) > 16000:
                    recovered = await transcribe_backup_wav(
                        wav_bytes(pcm, sample_rate=16000),
                        language=state.language_code,
                        model=str(vm.get("stt_model") or "gpt-transcribe"),
                    )
                    if recovered:
                        state.caller_turns.append(recovered)
                        turns_log.append(
                            {"speaker": "caller", "label": caller_label, "language": state.language_code, "text": recovered}
                        )
            except Exception:
                log.debug("Backup STT recover skipped for %s", call_id)

        # Flush RecorderIO before deleting room so Opus EOS trailer is written cleanly.
        recording_ref = await finalize_and_upload_recording(session, call_id=call_id, control=control)

        try:
            await ctx.delete_room()
        except Exception:
            pass

        duration_s = int(max(0.0, time.monotonic() - call_start_mono))
        try:
            await control.complete_call(
                call_id,
                {
                    "status": state.status,
                    "outcome": state.outcome or ("COMPLETED" if state.status == "completed" else state.status.upper()),
                    "failure_reason": state.failure_reason,
                    "duration_seconds": duration_s,
                    "language": state.language_name,
                    "extracted_data": state.extracted_data,
                    "turns": timed(turns_log, call_start_wall),
                    "usage": usage.to_usage_dict(),
                    "latency": usage.to_latency_dict(
                        interrupted_turns=state.interrupted_turns,
                        false_interrupts=state.false_interrupts,
                    ),
                    "recording_ref": recording_ref,
                },
            )
        finally:
            await control.close()
