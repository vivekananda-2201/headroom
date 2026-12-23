"""Tests for STT repeated-token loop suppression and pre-opening closing guard."""

from __future__ import annotations

from pathlib import Path

from headroom.worker.evidence import clean_stt_text


def test_clean_stt_text_collapses_pathological_loops_only():
    assert (
        clean_stt_text("మేడం అవును ఉన్నాయి ఉన్నాయి ఉన్నాయి ఉన్నాయి ఉన్నాయి ఉన్నాయి")
        == "మేడం అవును ఉన్నాయి ఉన్నాయి"
    )
    assert clean_stt_text("yes yes yes yes yes") == "yes yes"
    assert clean_stt_text("hello hello") == "hello hello"
    assert clean_stt_text("ha ha ha") == "ha ha ha"
    assert clean_stt_text("   multiple   spaces   ") == "multiple spaces"
    assert clean_stt_text("") == ""


def test_session_guards_opening_say_when_already_closing():
    src = Path(__file__).resolve().parents[1] / "src" / "headroom" / "worker" / "session.py"
    text = src.read_text(encoding="utf-8")
    guard_idx = text.find("if state.closing or closed_evt.is_set():")
    say_idx = text.find("await session.say(opening, **say_kwargs)")
    assert guard_idx != -1 and say_idx != -1 and guard_idx < say_idx
    snippet = text[guard_idx:say_idx]
    assert "warmup_task.cancel()" in snippet
    assert 'state.outcome = state.outcome or "NO-RESPONSE"' in snippet
    assert "return" in snippet
