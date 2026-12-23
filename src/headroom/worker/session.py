"""Generic Blueprint v2 LiveKit Voice Session (zero product coupling, full usage metering)."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import re
import time
import unicodedata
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
    fallback_goodbye_for_language,
    has_closing_thanks,
    has_explicit_farewell,
    is_passive_invitation,
    iter_tts_clauses,
    normalize_dotted_initials,
)
from headroom.worker.language import (
    build_stt_keywords,
    detect_spoken_language,
    stt_languages_for_active,
)
from headroom.worker.metrics import UsageCollector
from headroom.worker.recording import read_recording_bytes, timed, transcribe_backup_wav, wav_bytes
from headroom.worker.tools import CallRuntimeState, build_call_tools, should_cancel_tool_reply

log = logging.getLogger("headroom.worker.session")

_SHORT_YES_WORDS: frozenset[str] = frozenset(
    {
        "yes", "yeah", "yep", "speaking", "ok", "okay", "sure", "haan", "han", "ji",
        "boliye", "cheppandi", "avunu", "bataiye",
        "హా", "ఆఁ", "ఆ", "హాఁ", "హో", "అవును", "అవునండి", "అవునండీ", "అవునుండి", "జీ", "సరే", "ఓకే", "నేనే",
        "చెప్పండి", "బోలియే", "బొలియే",
        "हाँ", "हां", "हा", "हाँजी", "जी", "बोलिए", "बताइए", "बोलो",
        "ಹೌದು", "ಸರಿ", "ಆಗಲಿ", "ನಾನೇ", "ಹೌದ್ರಿ", "ಹೌದುರೀ", "ಹಾ", "ಹೇಳಿ",
        "ஆம்", "ஆமா", "சரி", "சொல்லுங்க",
        "അതെ", "ശരി", "പറയൂ",
    }
)
_AFFIRMATIVE_TURN_RE = re.compile(
    r"(?:అవును|అవునండి|అవునండీ|నేనే|మాట్లాడుతున్నా|చెప్పండి|ఆ\s+బోలియే|బోలియే|బొలియే|"
    r"हाँ|हां|जी|मैं\s+बोल|बोलिए|आ\s+बोलिए|बताइए|"
    r"ಹೌದು|ನಾನೇ|ಹೇಳಿ|"
    r"ஆம்|ஆமா|சொல்லுங்க|"
    r"അതെ|പറയൂ|"
    r"\byes\b|\bspeaking\b|\bthis\s+is\b|\bgo\s+ahead\b|\btell\s+me\b|\bboliye\b|\bcheppandi\b)",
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


_BARE_PICKUP_HELLO_WORDS: frozenset[str] = frozenset(
    {
        "hello", "helo", "hallo", "hullo", "hi", "hii", "hey",
        "హలో", "హాయ్", "అండి", "అండీ", "సర్", "సార్",
        "हेलो", "हैलो", "हलो", "जी", "हाय",
        "ಹಲೋ", "ஹலோ", "ഹലോ",
    }
)
_BARE_PICKUP_HELLO_CORE: frozenset[str] = frozenset(
    {"hello", "helo", "hallo", "hullo", "hi", "hii", "hey", "హలో", "హాయ్", "हेलो", "हैलो", "हलो", "ಹಲೋ", "ஹலோ", "ഹലോ"}
)


def should_suppress_pickup_hello(
    text: str,
    *,
    has_opening: bool,
    verified: bool,
    already_suppressed: bool,
    agent_turns_count: int,
    opening_finished_ts: float,
    now_ts: float,
) -> bool:
    """Suppress ONE bare pickup 'Hello?' that overlaps the opening greeting so the agent never greets twice."""
    if not has_opening or verified or already_suppressed or agent_turns_count > 1:
        return False
    if opening_finished_ts > 0.0 and (now_ts - opening_finished_ts) > 2.5:
        return False
    words = [w.strip(".,!?।—") for w in str(text or "").lower().split() if w.strip(".,!?।—")]
    if not words or len(words) > 2:
        return False
    return bool(set(words) & _BARE_PICKUP_HELLO_CORE) and set(words) <= _BARE_PICKUP_HELLO_WORDS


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


_PULSE_MULTI_MODES: frozenset[str] = frozenset(
    {"indic", "multi", "multi-indic", "multi-south-indic", "north_indic", "multi-eu", "multi-asian"}
)


def _is_smallest_stt(vm: dict[str, Any]) -> bool:
    provider = str(vm.get("stt_provider") or "").strip().lower()
    model = str(vm.get("stt_model") or "").strip().lower()
    if provider in ("smallest", "smallestai", "pulse"):
        return True
    if not provider and model == "pulse":
        return True
    return False


def _resolve_pulse_language(vm: dict[str, Any]) -> str:
    explicit = str(vm.get("pulse_language") or "").strip()
    if explicit:
        return explicit
    default_lang = str(vm.get("default_language") or "English")
    supported = [x for x in (vm.get("supported_languages") or [default_lang]) if str(x or "").strip()]
    if len(supported) > 1 or bool(vm.get("auto_detect_language_switch", False)) or bool(vm.get("allow_language_switch", True)):
        return "indic"
    return lang_to_code(default_lang, default="en")


def _build_llm(vm: dict[str, Any]) -> Any:
    from livekit.plugins import openai

    model = str(vm.get("llm_model") or "gpt-5.4-mini").strip()
    kwargs: dict[str, Any] = {
        "model": model,
        "max_completion_tokens": int(vm.get("max_completion_tokens") or 220),
        "parallel_tool_calls": bool(vm.get("parallel_tool_calls", True)),
    }
    tier = str(vm.get("service_tier") if vm.get("service_tier") is not None else "priority").strip()
    if tier:
        kwargs["service_tier"] = tier
    if model.startswith(("gpt-5", "gpt-6")):
        kwargs["reasoning_effort"] = str(vm.get("reasoning_effort") or "none").strip() or "none"
    else:
        kwargs["temperature"] = float(vm.get("temperature") or 0.3)
    return openai.LLM(**kwargs)


def _build_stt(vm: dict[str, Any], *, company_name: str, agent_name: str) -> Any:
    if _is_smallest_stt(vm):
        from livekit.plugins import smallestai

        pulse_lang = _resolve_pulse_language(vm)
        endpointing_ms = max(100, min(int(vm.get("pulse_endpointing_ms") or 300), 1000))
        pulse_model = str(vm.get("stt_model") or "pulse").strip() or "pulse"
        if pulse_model.lower().startswith("gpt-"):
            log.warning("Incompatible stt_provider='smallest' with stt_model=%r; falling back to 'pulse'", pulse_model)
            pulse_model = "pulse"
        return smallestai.STT(
            model=pulse_model,
            language=pulse_lang,
            sample_rate=16000,
            endpointing=True,
            endpointing_timeout_ms=endpointing_ms,
            vad_events=True,
            finalize_on_flush=True,
            format=True,
        )

    from livekit.plugins import openai

    default_lang = str(vm.get("default_language") or "English")
    supported = list(vm.get("supported_languages") or [default_lang])
    stt_langs = stt_languages_for_active(
        lang_to_code(default_lang, default="en"),
        default_language=default_lang,
        supported_languages=supported,
        auto_detect=bool(vm.get("auto_detect_language_switch", False)),
        allow_switch=bool(vm.get("allow_language_switch", True)),
    )
    keywords = build_stt_keywords(
        company_name=company_name,
        agent_name=agent_name,
        configured_keywords=list(vm.get("stt_keywords") or []),
    )
    stt_model = str(vm.get("stt_model") or "gpt-transcribe").strip()
    if stt_model.lower() == "pulse":
        log.warning("Incompatible stt_provider='openai' with stt_model='pulse'; falling back to 'gpt-transcribe'")
        stt_model = "gpt-transcribe"
    options: dict[str, Any] = {}
    if not stt_model.startswith(("gpt-realtime-whisper", "gpt-live-transcribe")):
        prefix_ms = max(100, min(int(vm.get("openai_stt_prefix_ms") or 250), 800))
        silence_ms = max(180, min(int(vm.get("openai_stt_silence_ms") or 280), 800))
        options["turn_detection"] = {
            "type": "server_vad",
            "threshold": 0.5,
            "prefix_padding_ms": prefix_ms,
            "silence_duration_ms": silence_ms,
        }
    supports_list = stt_model.startswith(("gpt-transcribe", "gpt-live-transcribe"))
    if supports_list:
        options["language"] = stt_langs if len(stt_langs) > 1 else stt_langs[0]
        options["keywords"] = keywords or None
    elif len(stt_langs) > 1:
        options["language"] = ""
        options["detect_language"] = True
    else:
        options["language"] = stt_langs[0]
    return openai.STT(
        model=stt_model,
        use_realtime=True,
        **options,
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
    raw_buf = vm.get("tts_max_buffer_ms")
    max_buffer_delay_ms = max(0, min(int(raw_buf if raw_buf is not None else 3000), 5000))
    sample_rate = int(vm.get("tts_sample_rate") or 24000)
    use_continuations = bool(vm.get("tts_use_continuations", True))
    return smallestai.TTS(
        model=model,
        voice_id=voice_id or None,
        speed=float(vm.get("tts_speed") or 1.0),
        sample_rate=sample_rate,
        language="auto",
        use_continuations=use_continuations,
        number_pronunciation_language=os.getenv("SMALLEST_NUMBER_LANGUAGE", "en"),
        max_buffer_delay_ms=max_buffer_delay_ms,
    )


_VAD_PRESETS: dict[str, tuple[float, float]] = {
    "fast": (0.25, 0.70),
    "balanced": (0.30, 0.75),
    "patient": (0.50, 1.80),
    "noisy_india": (0.30, 0.70),
}


def resolve_vad_timings(vm: dict[str, Any]) -> tuple[float, float]:
    """Resolve (min_silence_duration, endpointing_max_delay) honoring vad_preset."""
    preset = str(vm.get("vad_preset") or "").strip().lower()
    if preset in _VAD_PRESETS:
        return _VAD_PRESETS[preset]
    min_sil = float(vm["vad_min_silence"]) if vm.get("vad_min_silence") is not None else 0.30
    max_delay = float(vm["endpointing_max_delay"]) if vm.get("endpointing_max_delay") is not None else 0.70
    return max(0.25, min_sil), max(0.30, max_delay)


def resolve_vad_options(vm: dict[str, Any]) -> dict[str, float]:
    """Resolve calibrated Silero VAD parameters with hysteresis and prefix padding."""
    preset = str(vm.get("vad_preset") or "").strip().lower()
    min_sil, _ = resolve_vad_timings(vm)
    if preset == "noisy_india":
        min_speech = float(vm["vad_min_speech"]) if vm.get("vad_min_speech") is not None else 0.15
        threshold = float(vm["vad_threshold"]) if vm.get("vad_threshold") is not None else 0.60
        deact = (
            float(vm["vad_deactivation_threshold"])
            if vm.get("vad_deactivation_threshold") is not None
            else max(threshold - 0.18, 0.35)
        )
        prefix = float(vm["vad_prefix_padding_s"]) if vm.get("vad_prefix_padding_s") is not None else 0.30
    else:
        min_speech = float(vm["vad_min_speech"]) if vm.get("vad_min_speech") is not None else 0.15
        threshold = float(vm["vad_threshold"]) if vm.get("vad_threshold") is not None else 0.60
        deact = (
            float(vm["vad_deactivation_threshold"])
            if vm.get("vad_deactivation_threshold") is not None
            else max(threshold - 0.18, 0.35)
        )
        prefix = float(vm["vad_prefix_padding_s"]) if vm.get("vad_prefix_padding_s") is not None else 0.30
    deact = min(deact, max(0.05, threshold - 0.05))
    return {
        "min_silence_duration": round(max(0.25, min_sil), 3),
        "min_speech_duration": round(max(0.12, min_speech), 3),
        "activation_threshold": round(max(0.30, min(0.95, threshold)), 3),
        "deactivation_threshold": round(max(0.20, min(0.85, deact)), 3),
        "prefix_padding_duration": round(max(0.10, min(0.80, prefix)), 3),
    }


def build_turn_handling(vm: dict[str, Any]) -> dict[str, Any]:
    """Build LiveKit Agents v1.9+ turn_handling dict (replacing deprecated flat kwargs)."""
    preemptive_gen = bool(vm.get("preemptive_generation", True))
    _, max_delay = resolve_vad_timings(vm)
    min_dur = float(vm["interrupt_min_seconds"]) if vm.get("interrupt_min_seconds") is not None else 0.50
    false_timeout = float(vm["false_interruption_timeout"]) if vm.get("false_interruption_timeout") is not None else 1.0
    min_ep = float(vm["endpointing_min_delay"]) if vm.get("endpointing_min_delay") is not None else 0.05
    min_words = int(vm["interrupt_min_words"]) if vm.get("interrupt_min_words") is not None else 2
    return {
        "turn_detection": "vad",
        "endpointing": {
            "min_delay": min_ep,
            "max_delay": max_delay,
        },
        "interruption": {
            "mode": "vad",
            "min_duration": min_dur,
            "min_words": min_words,
            "resume_false_interruption": bool(vm.get("resume_false_interruption", True)),
            "false_interruption_timeout": false_timeout,
        },
        "preemptive_generation": {
            "enabled": preemptive_gen,
            "preemptive_tts": bool(preemptive_gen and vm.get("preemptive_tts", True)),
        },
    }


def extract_turn_latency_ms(metrics: Any) -> float | None:
    """Compute agent turn latency (ms) from ChatMessage.metrics if available."""
    if not isinstance(metrics, dict):
        return None
    e2e = metrics.get("e2e_latency")
    if isinstance(e2e, (int, float)) and e2e > 0:
        return round(float(e2e) * 1000.0, 1)
    llm_ttft = metrics.get("llm_node_ttft")
    tts_ttfb = metrics.get("tts_node_ttfb")
    total = 0.0
    if isinstance(llm_ttft, (int, float)) and llm_ttft > 0:
        total += float(llm_ttft)
    if isinstance(tts_ttfb, (int, float)) and tts_ttfb > 0:
        total += float(tts_ttfb)
    return round(total * 1000.0, 1) if total > 0 else None


def replace_system_prompt(turn_ctx: Any, new_prompt: str) -> bool:
    """Replace the system prompt inside a LiveKit turn_ctx copy before the current turn hits the LLM."""
    items = getattr(turn_ctx, "items", None)
    if not isinstance(items, list):
        return False
    for item in items:
        if str(getattr(item, "role", "") or "") == "system":
            if hasattr(item, "content"):
                item.content = [new_prompt] if isinstance(getattr(item, "content"), list) else new_prompt
                return True
    return False


class PlayedTranscriptMatcher:
    """Tracks recently played assistant words to drop echoed STT segments."""

    def __init__(self) -> None:
        self._current = ""
        self._previous = ""
        self._last_played = 0.0
        self._last_segment = 0.0

    def capture(self, text: str) -> None:
        self._current = (self._current + text)[-1000:]
        self._last_played = time.monotonic()

    def flush(self) -> None:
        if self._current:
            self._previous, self._current = self._current, ""
            self._last_segment = time.monotonic()

    @staticmethod
    def _words(text: str) -> list[str]:
        return "".join(
            ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
            for ch in unicodedata.normalize("NFC", str(text or "").casefold())
        ).split()

    def echoes(self, text: str, *, final: bool) -> bool:
        now = time.monotonic()
        if now - self._last_played > 1.5:
            return False
        words = self._words(text)
        # Keep short answers and stop words intact on final transcripts.
        if not words or (final and (len(words) < 3 or len(set(words)) < 2)):
            return False
        reference = self._current
        if now - self._last_segment <= 1.5:
            reference = f"{self._previous} {reference}"
        return f" {' '.join(words)} " in f" {' '.join(self._words(reference))} "


def _make_played_output(matcher: PlayedTranscriptMatcher) -> Any | None:
    try:
        from livekit.agents.voice.io import TextOutput
    except Exception:
        return None

    class _PlayedSink(TextOutput):
        def __init__(self) -> None:
            super().__init__(label="played_transcript", next_in_chain=None)

        async def capture_text(self, text: str) -> None:
            matcher.capture(text)

        def flush(self) -> None:
            matcher.flush()

    return _PlayedSink()


def _make_noise_filter(vm: dict[str, Any]) -> Any | None:
    mode = str(vm.get("noise_cancellation") if vm.get("noise_cancellation") is not None else "neural").strip().lower()
    if mode in ("", "off", "none", "false", "0"):
        return None

    if mode in ("neural", "hush"):
        try:
            from livekit.plugins import hush

            raw_strength = vm.get("neural_noise_strength")
            strength = max(0.0, min(1.0, float(raw_strength if raw_strength is not None else 0.25)))
            return hush.noise_suppression(strength=strength, atten_lim_db=100.0)
        except Exception as exc:
            log.warning("Neural noise suppression (hush) unavailable (%s); falling back to WebRTC DSP", exc)
            mode = "webrtc"

    if mode != "webrtc":
        return None
    try:
        from livekit import rtc
    except Exception:
        return None

    class _WebRTCNoiseSuppression(rtc.FrameProcessor[rtc.AudioFrame]):
        def __init__(self) -> None:
            self._enabled = True
            self._warned_frame = False
            self._processor: Any = rtc.AudioProcessingModule(noise_suppression=True, high_pass_filter=True)

        @property
        def enabled(self) -> bool:
            return self._enabled

        @enabled.setter
        def enabled(self, value: bool) -> None:
            self._enabled = value

        def _process(self, frame: rtc.AudioFrame) -> rtc.AudioFrame:
            if self._processor is not None:
                if frame.samples_per_channel * 100 == frame.sample_rate:
                    try:
                        self._processor.process_stream(frame)
                    except RuntimeError:
                        log.warning("WebRTC noise suppression failed; falling back to unfiltered audio")
                        self._close()
                elif not self._warned_frame:
                    self._warned_frame = True
                    log.warning(
                        "WebRTC noise suppression skipped non-10ms frame (samples=%s, sample_rate=%s)",
                        frame.samples_per_channel,
                        frame.sample_rate,
                    )
            return frame

        def _close(self) -> None:
            self._enabled = False
            self._processor = None

    return _WebRTCNoiseSuppression()


async def _synthesize_opening(tts_engine: Any, text: str) -> list[Any] | None:
    """Pre-synthesize opening greeting during call setup so audio starts immediately."""
    try:
        spoken_text = normalize_dotted_initials(text)
        frames: list[Any] = []
        async with tts_engine.synthesize(spoken_text) as stream:
            async for ev in stream:
                frames.append(ev.frame)
        return frames or None
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("Opening greeting pre-synthesis failed; falling back to live TTS")
        return None


async def _iter_frames(frames: list[Any]) -> AsyncIterable[Any]:
    for frame in frames:
        yield frame


async def wait_and_close_session(
    sess: Any,
    *,
    sip_drain_seconds: float = 1.2,
    max_wait_seconds: float = 12.0,
    initial_grace_seconds: float = 1.6,
    sleep: Any = asyncio.sleep,
    goodbye_check: Any = None,
    fallback_goodbye: str = "",
) -> None:
    """Wait for active goodbye TTS playout to finish (speaking fallback farewell if absent) before closing."""
    if sess is None:
        return
    deadline = time.monotonic() + max(0.5, max_wait_seconds)
    # Give LLM/TTS enough time to kick off the Round-2 goodbye speech after end_call returns.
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

    if goodbye_check is not None and fallback_goodbye and not bool(goodbye_check()):
        say_fn = getattr(sess, "say", None)
        if callable(say_fn):
            try:
                handle = await say_fn(fallback_goodbye, allow_interruptions=False)
                if handle is not None and callable(getattr(handle, "wait_for_playout", None)):
                    await asyncio.wait_for(handle.wait_for_playout(), timeout=6.0)
            except Exception:
                log.warning("Fallback goodbye playout skipped")

    if sip_drain_seconds > 0:
        await sleep(sip_drain_seconds)
    await sess.aclose()


def _build_vad(vm: dict[str, Any]) -> Any:
    from livekit.plugins import silero

    vad_opts = resolve_vad_options(vm)
    return silero.VAD.load(
        **vad_opts,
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


class AwayTimerController:
    """Tracks and cancels the caller-away check task so returning callers are never hung up on."""

    def __init__(
        self,
        *,
        timeout_seconds: float,
        is_terminal: Any,
        prompt_away: Any,
        close_away: Any,
        sleep: Any = asyncio.sleep,
    ) -> None:
        self._timeout = max(3.0, float(timeout_seconds))
        self._is_terminal = is_terminal
        self._prompt_away = prompt_away
        self._close_away = close_away
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._gen = 0

    def cancel(self) -> None:
        self._gen += 1
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()

    def schedule(self) -> asyncio.Task[None] | None:
        if self._is_terminal():
            return None
        self.cancel()
        my_gen = self._gen

        async def _run() -> None:
            try:
                if my_gen != self._gen or self._is_terminal():
                    return
                await self._prompt_away()
                if my_gen != self._gen or self._is_terminal():
                    return
                await self._sleep(self._timeout)
                if my_gen != self._gen or self._is_terminal():
                    return
                await self._close_away()
            except asyncio.CancelledError:
                return
            finally:
                if self._gen == my_gen:
                    self._task = None

        self._task = asyncio.create_task(_run())
        return self._task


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
        auto_detect_language_switch=bool(vm.get("auto_detect_language_switch", False)),
        entity_words=entity_words,
        anti_premature_hangup=bool(orch.get("anti_premature_hangup", True)),
        min_pitch_turns=int(orch.get("min_pitch_turns", 1) or 0),
        verification_enabled=bool(ver.get("enabled", False)),
        verification_skip_on_short_yes=bool(ver.get("skip_on_short_yes", False)),
    )
    usage = UsageCollector(model=str(vm.get("llm_model") or "gpt-5.4-mini"))
    turns_log: list[dict[str, Any]] = []
    recent_audio: deque[bytes] = deque(maxlen=400)  # ~20s PCM buffer at 50ms frames for recover()
    session_ref: dict[str, Any] = {}
    played_matcher = PlayedTranscriptMatcher()
    played_output = _make_played_output(played_matcher)
    audio_filter = _make_noise_filter(vm)
    use_continuations = bool(vm.get("tts_use_continuations", True))
    first_clause_chars = int(vm.get("tts_first_clause_chars") or (60 if use_continuations else 18))
    subsequent_clause_chars = 160 if use_continuations else 75

    away_ctrl_ref: dict[str, AwayTimerController] = {}

    async def _close_after_reply(sip_drain_seconds: float = 1.2) -> None:
        if state.closing:
            return
        state.closing = True
        ctrl = away_ctrl_ref.get("ctrl")
        if ctrl is not None:
            ctrl.cancel()
        try:
            sess = session_ref.get("session")
            await wait_and_close_session(
                sess,
                sip_drain_seconds=sip_drain_seconds,
                initial_grace_seconds=1.6,
                goodbye_check=lambda: bool(
                    state.outcome in ("FAILED", "CALLER_AWAY")
                    or (state.agent_turns and has_closing_thanks(state.agent_turns[-1]))
                ),
                fallback_goodbye=fallback_goodbye_for_language(state.language_code),
            )
        except Exception:
            log.warning("Error during close_after_reply for %s", call_id)

    stt_engine = _build_stt(vm, company_name=str(ident.get("spoken_company_name") or ""), agent_name=agent_label)
    using_smallest_stt = _is_smallest_stt(vm)
    pulse_lang_active = _resolve_pulse_language(vm) if using_smallest_stt else ""

    async def _on_switch_language(new_code: str, new_name: str) -> str:
        nonlocal pulse_lang_active
        stt_langs = stt_languages_for_active(
            new_code,
            default_language=default_lang,
            supported_languages=state.supported_languages,
            auto_detect=state.auto_detect_language_switch,
            allow_switch=state.allow_language_switch,
        )
        if using_smallest_stt:
            # Lock onto the confirmed target language (including from 'indic' -> 'hi') so follow-up
            # turns use the sharper, faster single-language Pulse model.
            if pulse_lang_active.lower() != new_code.lower() and hasattr(stt_engine, "update_options"):
                try:
                    stt_engine.update_options(language=new_code)
                    pulse_lang_active = new_code
                except Exception:
                    log.warning("Failed updating Pulse STT language to %s for %s", new_code, call_id)
        elif hasattr(stt_engine, "update_options"):
            try:
                stt_engine.update_options(language=stt_langs if len(stt_langs) > 1 else stt_langs[0])
            except Exception:
                log.warning("Failed updating STT language to %s for %s", stt_langs, call_id)
        new_prompt = compile_system_prompt(bp, variables, caller_history, active_language=new_name)
        agent_obj = session_ref.get("agent")
        if agent_obj is not None:
            await agent_obj.update_instructions(new_prompt)
        log.info("Language switched for %s -> %s (%s) [stt=%s]", call_id, new_name, new_code, pulse_lang_active or stt_langs)
        return new_prompt

    async def _on_mark_finished() -> None:
        asyncio.create_task(_close_after_reply(1.2))

    opening_finished_ts = [0.0]
    bare_hello_suppressed = [False]

    class HeadroomVoiceAgent(Agent):
        def __init__(self, instructions: str, tools: list[Any]) -> None:
            super().__init__(instructions=instructions, tools=tools)

        async def on_user_turn_completed(self, turn_ctx: Any, new_message: Any) -> None:
            # Block stray LLM replies once end_call has been accepted or session is closing.
            if state.finished or state.closing:
                from livekit.agents.llm import StopResponse

                raise StopResponse()
            # Reset spoken tracker for the new turn, cancel any pending away check, and perform
            # same-turn language switching and short-yes auto-verification synchronously.
            state.last_turn_spoke = False
            ctrl = away_ctrl_ref.get("ctrl")
            if ctrl is not None:
                ctrl.cancel()
            raw_txt = getattr(new_message, "text_content", "") or ""
            if callable(raw_txt):
                raw_txt = raw_txt()
            text = clean_stt_text(str(raw_txt or ""))
            if text and should_suppress_pickup_hello(
                text,
                has_opening=state.has_opening,
                verified=state.verified,
                already_suppressed=bare_hello_suppressed[0],
                agent_turns_count=len(state.agent_turns),
                opening_finished_ts=opening_finished_ts[0],
                now_ts=time.monotonic(),
            ):
                bare_hello_suppressed[0] = True
                log.info("Suppressing bare pickup greeting %r on %s", text, call_id)
                from livekit.agents.llm import StopResponse

                raise StopResponse()
            if text:
                maybe_auto_verify_short_yes(state, text)
            if not (state.auto_detect_language_switch and state.allow_language_switch):
                return
            if not text:
                return
            detected = detect_spoken_language(
                text,
                current_code=state.language_code,
                supported_languages=state.supported_languages,
                entity_words=state.entity_words,
                recent_caller_turns=[*state.caller_turns, text],
                allow_auto=True,
            )
            if detected and detected != state.language_code:
                new_name = code_to_lang(detected)
                state.language_code = detected
                state.language_name = new_name
                new_prompt = await _on_switch_language(detected, new_name)
                if new_prompt:
                    replace_system_prompt(turn_ctx, new_prompt)

        async def stt_node(self, audio: AsyncIterable[Any], model_settings: Any) -> AsyncIterable[Any]:
            async def _tap() -> AsyncIterable[Any]:
                async for frame in audio:
                    data = getattr(frame, "data", None)
                    if data:
                        recent_audio.append(bytes(data))
                    yield frame

            async for ev in Agent.default.stt_node(self, _tap(), model_settings):
                alts = getattr(ev, "alternatives", None)
                if alts:
                    cleaned = clean_stt_text(getattr(alts[0], "text", "") or "")
                    if not cleaned:
                        continue
                    alts[0].text = cleaned
                    ev_type = str(getattr(ev, "type", "") or "").upper()
                    is_final = "FINAL" in ev_type
                    if ("INTERIM" in ev_type or is_final) and played_matcher.echoes(cleaned, final=is_final):
                        continue
                yield ev

        async def tts_node(self, text: AsyncIterable[str], model_settings: Any) -> AsyncIterable[Any]:
            clause_stream = iter_tts_clauses(
                text,
                active_lang_code_fn=lambda: state.language_code,
                entity_words=state.entity_words,
                finished_fn=lambda: state.finished,
                first_clause_chars=first_clause_chars,
                subsequent_clause_chars=subsequent_clause_chars,
            )
            async for audio_frame in Agent.default.tts_node(self, clause_stream, model_settings):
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

    # Reuse prewarmed Silero VAD when available to avoid cold ONNX load per call.
    proc_userdata = getattr(getattr(ctx, "proc", None), "userdata", None)
    vad = proc_userdata.get("vad") if isinstance(proc_userdata, dict) else None
    vad_opts = resolve_vad_options(vm)
    if vad is not None and hasattr(vad, "update_options"):
        try:
            vad.update_options(**vad_opts)
        except TypeError:
            vad.update_options(
                min_silence_duration=vad_opts["min_silence_duration"],
                min_speech_duration=vad_opts["min_speech_duration"],
                activation_threshold=vad_opts["activation_threshold"],
            )
    else:
        vad = _build_vad(vm)

    llm_engine = _build_llm(vm)
    away_timeout_s = float(vm.get("user_away_timeout") or 14.0)
    session_kwargs: dict[str, Any] = {
        "vad": vad,
        "stt": stt_engine,
        "llm": llm_engine,
        "tts": _build_tts(vm),
        "user_away_timeout": away_timeout_s,
        "aec_warmup_duration": float(vm.get("aec_warmup_duration") or 0.5),
        "turn_handling": build_turn_handling(vm),
    }
    try:
        from livekit.agents.types import APIConnectOptions
        from livekit.agents.voice.agent_session import SessionConnectOptions

        session_kwargs["conn_options"] = SessionConnectOptions(
            llm_conn_options=APIConnectOptions(
                max_retry=2, retry_interval=0.3, timeout=14.0, liveness_timeout=8.0
            )
        )
    except Exception:
        pass

    session = AgentSession(**session_kwargs)
    session_ref["agent"] = agent
    session_ref["session"] = session

    @session.on("metrics_collected")
    def _on_metrics(ev: Any) -> None:
        metric = getattr(ev, "metrics", None)
        if metric is None:
            return
        usage.observe(metric)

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
            ctrl = away_ctrl_ref.get("ctrl")
            if ctrl is not None:
                ctrl.cancel()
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
            state.last_turn_spoke = True
            state.agent_turns.append(text)
            item_metrics = getattr(item, "metrics", None)
            turn_ms = extract_turn_latency_ms(item_metrics)
            if isinstance(item_metrics, dict):
                hop_ms = {
                    k: round(float(item_metrics[k]) * 1000.0, 1)
                    for k in (
                        "transcription_delay",
                        "end_of_turn_delay",
                        "llm_node_ttft",
                        "tts_node_ttfb",
                        "playback_latency",
                        "e2e_latency",
                    )
                    if isinstance(item_metrics.get(k), (int, float)) and item_metrics[k] > 0
                }
                if hop_ms:
                    log.info("Turn latency %s lang=%s hops_ms=%s", call_id, state.language_code, hop_ms)
            entry: dict[str, Any] = {
                "speaker": "agent",
                "label": agent_label,
                "language": state.language_code,
                "text": text,
                "interrupted": interrupted,
                "at": now_w,
                "until": now_w,
            }
            if turn_ms is not None:
                entry["ttft_ms"] = turn_ms
            turns_log.append(entry)
            if (
                not interrupted
                and not state.closing
                and not state.finished
                and len(state.caller_turns) >= 1
                and len(state.agent_turns) >= 2
                and has_explicit_farewell(text)
            ):
                log.info("Auto-closing after explicit agent farewell on %s", call_id)
                state.outcome = state.outcome or "COMPLETED"
                state.finished = True
                asyncio.create_task(_close_after_reply(1.8))

    @session.on("agent_false_interruption")
    def _on_false_interruption(ev: Any) -> None:
        state.false_interrupts += 1
        log.info(
            "False interruption on %s resumed=%s (count=%d)",
            call_id,
            getattr(ev, "resumed", None),
            state.false_interrupts,
        )

    @session.on("function_tools_executed")
    def _on_tools_executed(ev: Any) -> None:
        if should_cancel_tool_reply(
            getattr(ev, "function_calls", None),
            getattr(ev, "function_call_outputs", None),
            spoke_text=state.last_turn_spoke,
            single_turn_enabled=bool(orch.get("single_turn_state_tools", True)),
            last_agent_text=state.agent_turns[-1] if state.agent_turns else "",
        ) and hasattr(ev, "cancel_tool_reply"):
            ev.cancel_tool_reply()

    async def _prompt_away() -> None:
        await session.generate_reply(
            instructions=f"Briefly check if the caller is still on the line in {state.language_name}."
        )

    async def _close_away() -> None:
        if state.closing or state.finished:
            return
        state.outcome = state.outcome or "CALLER_AWAY"
        state.finished = True
        await session.generate_reply(instructions=FINAL_GOODBYE_DIRECTIVE)
        await _close_after_reply(1.8)

    away_ctrl = AwayTimerController(
        timeout_seconds=away_timeout_s,
        is_terminal=lambda: state.closing or state.finished,
        prompt_away=_prompt_away,
        close_away=_close_away,
    )
    away_ctrl_ref["ctrl"] = away_ctrl

    @session.on("user_state_changed")
    def _on_user_state(ev: Any) -> None:
        if getattr(ev, "new_state", "") == "away":
            away_ctrl.schedule()
        else:
            away_ctrl.cancel()

    await control.mark_answered(call_id, room_name=ctx.room.name)
    closed_evt = asyncio.Event()

    @session.on("close")
    def _on_close(ev: Any) -> None:
        away_ctrl.cancel()
        log.info(
            "Session closed for %s reason=%s error=%s",
            call_id,
            getattr(ev, "reason", None),
            getattr(ev, "error", None),
        )
        closed_evt.set()

    try:
        opening = resolve_opening_text(bp, state.language_name, variables)
        state.has_opening = bool(opening)
        synth_task = asyncio.create_task(_synthesize_opening(session_kwargs["tts"], opening)) if opening else None
        room_opts_kwargs: dict[str, Any] = {
            "audio_input": room_io.AudioInputOptions(
                noise_cancellation=audio_filter,
                frame_size_ms=10 if audio_filter is not None else 50,
                auto_gain_control=bool(vm.get("auto_gain_control", False)),
            ),
        }
        if played_output is not None and hasattr(room_io, "TextOutputOptions"):
            room_opts_kwargs["text_output"] = room_io.TextOutputOptions(next_in_chain=played_output)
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
            room_options=room_io.RoomOptions(**room_opts_kwargs),
        )

        async def _warmup_llm() -> None:
            try:
                from livekit.agents.llm import ChatContext

                cctx = ChatContext()
                cctx.add_message(role="user", content="ok")
                async with llm_engine.chat(chat_ctx=cctx, tools=tools) as stream:
                    async for _ in stream:
                        break
                log.info("LLM warmup ok for %s model=%s", call_id, vm.get("llm_model") or "gpt-5.4-mini")
            except Exception as exc:
                log.debug("LLM warmup skipped for %s: %s", call_id, exc)

        warmup_task = asyncio.create_task(_warmup_llm())
        if opening:
            opening_frames = None
            if synth_task is not None:
                try:
                    opening_frames = await asyncio.wait_for(synth_task, timeout=1.5)
                except asyncio.TimeoutError:
                    synth_task.cancel()
                except Exception:
                    opening_frames = None
            say_kwargs: dict[str, Any] = {"allow_interruptions": bool(vm.get("allow_interrupt_opening", True))}
            if opening_frames:
                say_kwargs["audio"] = _iter_frames(opening_frames)
            if state.closing or closed_evt.is_set():
                log.info("Skipping opening greeting for %s; session already closing", call_id)
                warmup_task.cancel()
                await asyncio.gather(warmup_task, return_exceptions=True)
                if not state.finished:
                    state.status = "completed"
                    state.outcome = state.outcome or "NO-RESPONSE"
                return
            await session.say(opening, **say_kwargs)
            opening_finished_ts[0] = time.monotonic()
        await asyncio.gather(warmup_task, return_exceptions=True)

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
                    backup_stt_model = "gpt-transcribe" if using_smallest_stt else str(vm.get("stt_model") or "gpt-transcribe")
                    recovered = await transcribe_backup_wav(
                        wav_bytes(pcm, sample_rate=16000),
                        language=state.language_code,
                        model=backup_stt_model,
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
