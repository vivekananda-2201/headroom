"""Stereo .ogg capture helpers, turn timing normalization, and short-turn re-transcription."""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any
import wave

log = logging.getLogger("headroom.worker.recording")


def wav_bytes(pcm_int16: bytes, *, sample_rate: int = 16000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_int16)
    return buf.getvalue()


def timed(turns: list[dict[str, Any]], call_start_wall: float) -> list[dict[str, Any]]:
    """Convert wall-clock `at`/`until` into call offsets (`t`, `d`) and merge <0.2s caller fragments."""
    out: list[dict[str, Any]] = []
    for raw in turns:
        item = {k: v for k, v in raw.items() if not k.startswith("_")}
        at = item.pop("at", None)
        until = item.pop("until", None)
        if at is not None:
            item["t"] = round(max(0.0, float(at) - call_start_wall), 2)
        if at is not None and until is not None:
            item["d"] = round(max(0.0, float(until) - float(at)), 2)

        if (
            out
            and item.get("speaker") == "caller"
            and out[-1].get("speaker") == "caller"
            and item.get("t") is not None
            and out[-1].get("t") is not None
        ):
            prev_end = float(out[-1]["t"]) + float(out[-1].get("d") or 0.0)
            if float(item["t"]) - prev_end <= 0.2:
                out[-1]["text"] = f"{out[-1].get('text', '')} {item.get('text', '')}".strip()
                out[-1]["d"] = round(max(0.0, float(item["t"]) + float(item.get("d") or 0.0) - float(out[-1]["t"])), 2)
                continue
        out.append(item)
    return out


async def transcribe_backup_wav(wav_data: bytes, *, language: str | None = None, model: str = "gpt-transcribe") -> str:
    """Best-effort backup STT transcription via AsyncOpenAI."""
    from openai import AsyncOpenAI

    client = AsyncOpenAI()
    fobj = io.BytesIO(wav_data)
    fobj.name = "turn.wav"
    kwargs: dict[str, Any] = {"model": model, "file": fobj}
    if language:
        kwargs["language"] = language
    resp = await client.audio.transcriptions.create(**kwargs)
    return str(getattr(resp, "text", "") or "").strip()


def read_recording_bytes(session_recorder_path: str | Path | None) -> bytes | None:
    if not session_recorder_path:
        return None
    path = Path(session_recorder_path)
    if not path.exists() or path.stat().st_size == 0:
        return None
    return path.read_bytes()
