"""Unit-cost estimation for voice calls and standalone AI requests."""

from __future__ import annotations

import math
from typing import Any

from .config import PricingConfig


def estimate_call_cost_inr(
    pricing: PricingConfig,
    *,
    duration_seconds: int = 0,
    stt_audio_seconds: float = 0.0,
    llm_input_tokens: int = 0,
    llm_cached_tokens: int = 0,
    llm_output_tokens: int = 0,
    tts_characters: int = 0,
) -> tuple[float, float]:
    """Return (sip_minutes_billed, estimated_cost_inr)."""
    uncached_in = max(0, llm_input_tokens - llm_cached_tokens)
    llm_usd = (
        (uncached_in / 1_000_000.0) * pricing.llm_input_per_1m_usd
        + (max(0, llm_cached_tokens) / 1_000_000.0) * pricing.llm_cached_per_1m_usd
        + (max(0, llm_output_tokens) / 1_000_000.0) * pricing.llm_output_per_1m_usd
    )
    stt_usd = (max(0.0, stt_audio_seconds) / 60.0) * pricing.stt_per_min_usd
    tts_usd = (max(0, tts_characters) / 10_000.0) * pricing.tts_per_10k_chars_usd
    sip_minutes = round(max(0, duration_seconds) / 60.0, 2) if duration_seconds > 0 else 0.0
    sip_inr = sip_minutes * pricing.vobiz_sip_per_min_inr
    total_inr = round((llm_usd + stt_usd + tts_usd) * pricing.usd_to_inr + sip_inr, 4)
    return sip_minutes, total_inr


def estimate_ai_cost_inr(
    pricing: PricingConfig,
    *,
    llm_input_tokens: int = 0,
    llm_cached_tokens: int = 0,
    llm_output_tokens: int = 0,
) -> float:
    """Return estimated INR cost for standalone AI endpoint calls."""
    _, cost = estimate_call_cost_inr(
        pricing,
        duration_seconds=0,
        stt_audio_seconds=0.0,
        llm_input_tokens=llm_input_tokens,
        llm_cached_tokens=llm_cached_tokens,
        llm_output_tokens=llm_output_tokens,
        tts_characters=0,
    )
    return cost


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 2)


def summarize_usage_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Build aggregate totals alongside grouped usage buckets."""
    totals = {
        "events": 0,
        "duration_seconds": 0,
        "stt_audio_seconds": 0.0,
        "llm_input_tokens": 0,
        "llm_cached_tokens": 0,
        "llm_output_tokens": 0,
        "llm_reasoning_tokens": 0,
        "tts_characters": 0,
        "sip_minutes_billed": 0.0,
        "estimated_cost_inr": 0.0,
    }
    for row in rows:
        totals["events"] += int(row.get("events") or 0)
        totals["duration_seconds"] += int(row.get("duration_seconds") or 0)
        totals["stt_audio_seconds"] = round(totals["stt_audio_seconds"] + float(row.get("stt_audio_seconds") or 0.0), 2)
        totals["llm_input_tokens"] += int(row.get("llm_input_tokens") or 0)
        totals["llm_cached_tokens"] += int(row.get("llm_cached_tokens") or 0)
        totals["llm_output_tokens"] += int(row.get("llm_output_tokens") or 0)
        totals["llm_reasoning_tokens"] += int(row.get("llm_reasoning_tokens") or 0)
        totals["tts_characters"] += int(row.get("tts_characters") or 0)
        totals["sip_minutes_billed"] = round(totals["sip_minutes_billed"] + float(row.get("sip_minutes_billed") or 0.0), 2)
        totals["estimated_cost_inr"] = round(totals["estimated_cost_inr"] + float(row.get("estimated_cost_inr") or 0.0), 4)
    return {"totals": totals, "buckets": rows}
