"""Tenant-scoped STT language hints, keyword lists, and guarded mid-call switching."""

from __future__ import annotations

import re

from headroom.blueprint import CODE_TO_LANG_NAME, lang_to_code

_NEGATION_RE = re.compile(r"\b(?:don't|do not|not in|no|stop)\b|వద్దు|కాదు|नहीं|मत", re.IGNORECASE)
_SWITCH_PATTERNS: dict[str, re.Pattern[str]] = {
    "te": re.compile(r"\b(?:telugu|తెలుగు)\b", re.IGNORECASE),
    "en": re.compile(r"\b(?:english|ఇంగ్లీష్|అంగ్లం|अंग्रेज़ी|इंग्लिश)\b", re.IGNORECASE),
    "hi": re.compile(r"\b(?:hindi|హిందీ|हिन्दी|हिंदी)\b", re.IGNORECASE),
    "kn": re.compile(r"\b(?:kannada|కన్నడ|ಕನ್ನಡ)\b", re.IGNORECASE),
    "ta": re.compile(r"\b(?:tamil|తమిళ్|தமிழ்)\b", re.IGNORECASE),
    "ml": re.compile(r"\b(?:malayalam|మలయాళం|മലയാളം)\b", re.IGNORECASE),
}
_SCRIPT_PATTERNS: dict[str, re.Pattern[str]] = {
    "te": re.compile(r"[\u0C00-\u0C7F]"),
    "hi": re.compile(r"[\u0900-\u097F]"),
    "kn": re.compile(r"[\u0C80-\u0CFF]"),
    "ta": re.compile(r"[\u0B80-\u0BFF]"),
    "ml": re.compile(r"[\u0D00-\u0D7F]"),
}


def requested_language(text: str) -> str | None:
    """Detect explicit caller request to switch language, ignoring negated mentions."""
    raw = str(text or "").strip()
    if not raw or _NEGATION_RE.search(raw):
        return None
    for code, pat in _SWITCH_PATTERNS.items():
        if pat.search(raw):
            return code
    return None


def build_stt_languages(default_language: str, supported_languages: list[str] | None = None) -> list[str]:
    """Scope OpenAI Realtime gpt-transcribe strictly to tenant languages (never open autodetect)."""
    codes: list[str] = []
    for raw in [default_language, *(supported_languages or []), "en"]:
        code = lang_to_code(raw, default="")
        if code and code in CODE_TO_LANG_NAME and code not in codes:
            codes.append(code)
    return codes or ["en"]


def build_stt_keywords(
    *,
    company_name: str = "",
    agent_name: str = "",
    configured_keywords: list[str] | None = None,
    limit: int = 20,
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in [agent_name, company_name, *(configured_keywords or [])]:
        clean = str(item or "").strip()
        if not clean:
            continue
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(clean)
        if len(out) >= limit:
            break
    return out


def can_switch_language(
    *,
    current_code: str,
    target_code: str,
    caller_text: str,
    supported_languages: list[str] | None = None,
    allow_switch: bool = True,
    turn_index: int = 1,
) -> bool:
    """Block accidental loanword flips to English; allow explicit requests and Turn-1 regional script."""
    if not allow_switch:
        return False
    cur = lang_to_code(current_code, default="en")
    tgt = lang_to_code(target_code, default="")
    if not tgt or tgt == cur:
        return False
    if supported_languages:
        allowed_codes = {lang_to_code(x, default="") for x in supported_languages}
        if tgt not in allowed_codes:
            return False

    explicit = requested_language(caller_text)
    if explicit == tgt:
        return True
    # Permit Turn-1 upgrade from English to regional language if caller speaks regional script.
    if turn_index <= 1 and cur == "en" and tgt in _SCRIPT_PATTERNS:
        return bool(_SCRIPT_PATTERNS[tgt].search(caller_text))
    # Never flip from regional -> English without an explicit request.
    if cur != "en" and tgt == "en":
        return False
    return False
