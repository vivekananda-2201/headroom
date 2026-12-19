"""LiveKit Agents v1.9+ usage and latency collector (exact LLMMetrics/STTMetrics/TTSMetrics/EOUMetrics)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from headroom.usage import percentile


@dataclass
class UsageCollector:
    """Accumulates exact provider token, audio-second, character, and latency metrics per call."""

    model: str = ""
    stt_audio_seconds: float = 0.0
    llm_input_tokens: int = 0
    llm_cached_tokens: int = 0
    llm_output_tokens: int = 0
    llm_reasoning_tokens: int = 0
    tts_characters: int = 0
    last_llm_ttft_ms: float = 0.0
    turn_latencies_ms: list[float] = field(default_factory=list)
    eou_samples_ms: list[float] = field(default_factory=list)

    def observe(self, metric: Any) -> float | None:
        """Consume a livekit.agents.metrics object; returns combined turn latency ms on TTS metric."""
        m_type = getattr(metric, "type", "")
        if m_type == "llm_metrics":
            self.llm_input_tokens += int(getattr(metric, "prompt_tokens", 0) or 0)
            self.llm_cached_tokens += int(getattr(metric, "prompt_cached_tokens", 0) or 0)
            self.llm_output_tokens += int(getattr(metric, "completion_tokens", 0) or 0)
            self.llm_reasoning_tokens += int(getattr(metric, "reasoning_tokens", 0) or 0)
            ttft_s = float(getattr(metric, "ttft", 0.0) or 0.0)
            if ttft_s > 0:
                self.last_llm_ttft_ms = round(ttft_s * 1000.0, 1)
            return None

        if m_type == "stt_metrics":
            self.stt_audio_seconds += float(getattr(metric, "audio_duration", 0.0) or 0.0)
            return None

        if m_type == "tts_metrics":
            self.tts_characters += int(getattr(metric, "characters_count", 0) or 0)
            ttfb_s = float(getattr(metric, "ttfb", 0.0) or 0.0)
            ttfb_ms = round(ttfb_s * 1000.0, 1) if ttfb_s > 0 else 0.0
            total_ms = round(self.last_llm_ttft_ms + ttfb_ms, 1)
            if total_ms > 0:
                self.turn_latencies_ms.append(total_ms)
            self.last_llm_ttft_ms = 0.0
            return total_ms if total_ms > 0 else None

        if m_type == "eou_metrics":
            eou_s = float(getattr(metric, "end_of_utterance_delay", 0.0) or 0.0)
            if eou_s > 0:
                self.eou_samples_ms.append(round(eou_s * 1000.0, 1))
            return None

        return None

    def to_usage_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "stt_audio_seconds": round(self.stt_audio_seconds, 2),
            "llm_input_tokens": self.llm_input_tokens,
            "llm_cached_tokens": self.llm_cached_tokens,
            "llm_output_tokens": self.llm_output_tokens,
            "llm_reasoning_tokens": self.llm_reasoning_tokens,
            "tts_characters": self.tts_characters,
        }

    def to_latency_dict(self, *, interrupted_turns: int = 0, false_interrupts: int = 0) -> dict[str, Any]:
        avg_ms = (
            round(sum(self.turn_latencies_ms) / len(self.turn_latencies_ms), 1)
            if self.turn_latencies_ms
            else None
        )
        return {
            "avg_turn_ms": avg_ms,
            "eou_p50_ms": percentile(self.eou_samples_ms, 50),
            "eou_p95_ms": percentile(self.eou_samples_ms, 95),
            "interrupted_turns": int(interrupted_turns),
            "false_interrupts": int(false_interrupts),
        }
