"""Tenant-scoped STT language hints, keyword lists, Unicode-safe request detection, and auto-switching."""

from __future__ import annotations

import re
from typing import Sequence

from headroom.blueprint import CODE_TO_LANG_NAME, lang_to_code

_LEFT_NEGATION_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:don't|do not|not in|not|no|stop|without|why|can't|cannot)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RIGHT_NEGATION_OR_COMPLAINT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:not|no|nahi|mat|why)(?![A-Za-z0-9])|"
    r"వద్దు|కాదు|రాదు|రాట్లేదు|రావడం\s*లేదు|ఎందుకు|"
    r"మాట్లాడనా|మాట్లాడాలా|మాట్లాడుతున్నారు|మాట్లాడుతున్నావు|మాట్లాడుతున్నావ్|అర్థం\s*కాలేదు|"
    r"नहीं|नही|मत|क्यों|बोल\s*रहे|बोल\s*रही|नहीं\s*आती|नहीं\s*आता|"
    r"ಬೇಡ|வேண்டாம்|വേണ്ട)",
    re.IGNORECASE,
)
_CLAUSE_STOP_RE = re.compile(r"[,.;!?\u0964\n]")


def _is_negated_or_complaint(text: str, start: int, end: int) -> bool:
    left_raw = text[max(0, start - 28):start]
    left_parts = _CLAUSE_STOP_RE.split(left_raw)
    left = left_parts[-1] if left_parts else left_raw
    if _LEFT_NEGATION_RE.search(left):
        return True
    right_raw = text[end:min(len(text), end + 36)]
    right = _CLAUSE_STOP_RE.split(right_raw, maxsplit=1)[0]
    return bool(_RIGHT_NEGATION_OR_COMPLAINT_RE.search(right))

# Python `\b` treats Indic combining vowel signs (e.g. `ు`, `ీ`, `्`, `്`, `்`) as non-word characters,
# so standalone `"తెలుగు."` or `"हिंदी."` fail `\b...\b`. Match ASCII and Indic forms with explicit boundaries.
_INDIC_LEFT = r"(?<![\u0900-\u0DFF])"
_INDIC_RIGHT = r"(?:$|[\s.,!?।;:()\"'\-]|లో|లోనే|కి|భాష|में|मे|की|का|ಲ್ಲಿ|ಗೆ|இல்|ൽ)"
_SWITCH_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "te": (
        re.compile(r"\btelugu\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:తెలుగు|तेलुगु|तेलुगू|தெலுங்கு|ತೆಲುಗು|തെലുങ്ക്){_INDIC_RIGHT}"),
    ),
    "en": (
        re.compile(r"\benglish\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:ఇంగ్లీష్|ఇంగ్లీషు|అంగ్లం|अंग्रेज़ी|अंग्रेजी|इंग्लिश|ஆங்கிலம்|ಇಂಗ್ಲಿಷ್|ഇംഗ്ലീഷ്){_INDIC_RIGHT}"),
    ),
    "hi": (
        re.compile(r"\bhindi\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:హిందీ|हिन्दी|हिंदी|இந்தி|ಹಿಂದಿ|ഹിന്ദി){_INDIC_RIGHT}"),
    ),
    "kn": (
        re.compile(r"\bkannada\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:కన్నడ|కన్నడం|कन्नड़|கன்னடம்|ಕನ್ನಡ|കന്നഡ){_INDIC_RIGHT}"),
    ),
    "ta": (
        re.compile(r"\btamil\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:తమిళ్|తమిళం|तमिल|தமிழ்|ತಮಿಳು|തമിഴ്){_INDIC_RIGHT}"),
    ),
    "ml": (
        re.compile(r"\bmalayalam\b", re.IGNORECASE),
        re.compile(rf"{_INDIC_LEFT}(?:మలయాళం|मलयालम|மலையாளம்|ಮಲಯಾಳಂ|മലയാളം){_INDIC_RIGHT}"),
    ),
}

_INDIC_ANY_RE = re.compile(r"[\u0900-\u0DFF]")
_SCRIPT_PATTERNS: dict[str, re.Pattern[str]] = {
    "te": re.compile(r"[\u0C00-\u0C7F]"),
    "hi": re.compile(r"[\u0900-\u097F]"),
    "kn": re.compile(r"[\u0C80-\u0CFF]"),
    "ta": re.compile(r"[\u0B80-\u0BFF]"),
    "ml": re.compile(r"[\u0D00-\u0D7F]"),
}
_HOLD_PROMPT_RE = re.compile(r"(?:stay|hold)\s+on\s+the\s+line|please\s+hold", re.I)
# When the caller says they do not understand Telugu (in English, Devanagari, or phonetic Telugu script),
# route to Hindi immediately if Hindi is a supported language for the call.
_NO_TELUGU_TO_HI_RE = re.compile(
    r"(?:telugu\s+(?:nahi|nahin|nahee|niyati|nayi|nathi)|(?:don'?t|do\s+not)\s+(?:know|understand|speak)\s+telugu|"
    r"no\s+telugu|తెలుగు\s*(?:రాదు|నహి|నహీ|నియాతి|నీయాతి|రాట్లేదు|తెలియదు)|"
    r"तेलुगु\s*(?:नहीं|नही|नाही)|तेलुगू\s*(?:नहीं|नही|नाही)|तेल\s*को\s*नहीं)",
    re.IGNORECASE,
)
_FAST_HI_SCRIPT_CHARS = 6

_EN_LOANWORDS: frozenset[str] = frozenset(
    {
        "hello", "helo", "hi", "hey", "ok", "okay", "yes", "yeah", "yep", "no", "not", "good",
        "fine", "thanks", "thank", "you", "please", "sir", "madam", "mam", "bro", "brother",
        "software", "renewal", "renew", "plan", "package", "license", "expiry", "expire",
        "appointment", "slot", "booking", "confirm", "schedule", "order", "orders", "ticket", "status",
        "payment", "pay", "paid", "bill", "bills", "invoice", "amount", "fee", "fees",
        "balance", "due", "date", "today", "tomorrow", "week", "weeks", "days", "day", "month",
        "upi", "phonepe", "gpay", "google", "paytm", "account", "accounts", "team", "number", "phone",
        "call", "back", "callback", "wait", "minute", "minutes", "sorry", "check", "update",
        "record", "already", "half", "percent", "message", "one", "two", "three", "four", "five",
        "stay", "line", "hold", "on", "the", "whatsapp", "email", "sms", "gst", "cash", "credit",
        "enquiry", "inquiry", "price", "rate", "rates", "stock", "quantity", "qty", "delivery",
        "dispatch", "discount", "offer", "offers", "brand", "brands", "parts", "part", "spare",
        "spares", "automobile", "automobiles", "automotive", "oem", "aftermarket", "genuine",
        "product", "products", "item", "items", "shop", "dealer", "retailer", "wholesaler",
        "mechanic", "garage", "office", "school", "hospital", "furniture", "lighting", "export",
        "catalog", "catalogue", "details", "brochure", "sample", "moq", "margin", "warranty",
        "complaint", "issue", "done", "bye", "adios",
    }
)


def tokenize_entity_words(entity_words: set[str] | frozenset[str] | Sequence[str]) -> set[str]:
    """Flatten multi-word phrases (company, agent, catalog keywords) into lowercase alpha tokens."""
    tokens: set[str] = set()
    for item in entity_words:
        for w in re.findall(r"[a-z]{2,}", str(item or "").lower()):
            tokens.add(w)
    return tokens


def _substantive_english_words(text: str, entity_tokens: set[str]) -> list[str]:
    words = re.findall(r"[a-z]{2,}", (text or "").lower())
    return [w for w in words if w not in _EN_LOANWORDS and w not in entity_tokens]


def requested_language(text: str) -> str | None:
    """Detect explicit caller request to switch language, ignoring local negations & complaints."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for code, patterns in _SWITCH_PATTERNS.items():
        for pat in patterns:
            for m in pat.finditer(raw):
                if not _is_negated_or_complaint(raw, m.start(), m.end()):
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


def stt_languages_for_active(
    active_code: str,
    *,
    default_language: str,
    supported_languages: list[str] | None = None,
    auto_detect: bool = False,
    allow_switch: bool = True,
) -> list[str]:
    """Return STT language hints for the active turn language.

    Locks active regional language + English so gpt-transcribe never confuses Telugu with Hindi
    mid-call; keeps tenant list on English when switching/auto_detect is allowed so Turn-1 callers
    can still transition cleanly into any supported regional language.
    """
    code = lang_to_code(active_code, default="en")
    if code != "en":
        return [code, "en"]
    if auto_detect or allow_switch:
        return build_stt_languages(default_language, supported_languages)
    return ["en"]


def _dominant_indic_script(text: str, current_code: str, allowed_codes: set[str]) -> str | None:
    cur_count = len(_SCRIPT_PATTERNS[current_code].findall(text)) if current_code in _SCRIPT_PATTERNS else 0
    best_code: str | None = None
    best_count = 0
    for code, pat in _SCRIPT_PATTERNS.items():
        if code == current_code or (allowed_codes and code not in allowed_codes):
            continue
        cnt = len(pat.findall(text))
        if cnt >= 4 and (cur_count == 0 or cnt >= cur_count * 2) and cnt > best_count:
            best_code = code
            best_count = cnt
    return best_code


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


def detect_spoken_language(
    caller_text: str,
    *,
    current_code: str,
    supported_languages: list[str] | None = None,
    entity_words: set[str] | frozenset[str] = frozenset(),
    recent_caller_turns: Sequence[str] = (),
    allow_auto: bool = False,
) -> str | None:
    """Return a new ISO language code if caller explicitly requested or clearly spoke it.

    - Explicit mentions (`"Telugu"`, `"తెలుగు."`, `"हिंदी."`, etc.) always win.
    - When `allow_auto=True`:
      - Any single turn with >= 4 chars of a supported Indic script switches immediately
        (without requiring `turn_index <= 1` or asking permission).
      - Switching regional -> English requires >= 4 substantive non-loanword English words
        in the turn OR 2 consecutive pure-English turns with >= 2 substantive words each.
    """
    raw = str(caller_text or "").strip()
    if not raw:
        return None
    cur = lang_to_code(current_code, default="en")
    allowed_codes = {
        lang_to_code(x, default="")
        for x in (supported_languages or list(CODE_TO_LANG_NAME))
        if lang_to_code(x, default="") in CODE_TO_LANG_NAME
    }

    explicit = requested_language(raw)
    if explicit and explicit != cur and (not allowed_codes or explicit in allowed_codes):
        return explicit

    if not allow_auto:
        return None

    if cur == "te" and (not allowed_codes or "hi" in allowed_codes) and _NO_TELUGU_TO_HI_RE.search(raw):
        return "hi"

    # Regional script detection:
    # - Immediate from English.
    # - Immediate te -> hi on a clear Hindi sentence (>= 6 Devanagari chars) BEFORE the caller has
    #   spoken Telugu (Turn-1 Hindi callers), ignoring short 'हाँ'/'हम्म' noise.
    # - Mid-call (after prior Telugu speech or other regional pairs), require 2 consecutive turns
    #   so one mis-transcribed utterance never flips an active Telugu caller to Hindi.
    best_code = _dominant_indic_script(raw, cur, allowed_codes)
    if best_code:
        if cur != "en":
            prior_turns = [str(t or "").strip() for t in (recent_caller_turns or [])[:-1] if str(t or "").strip()]
            has_prior_current_script = any(_SCRIPT_PATTERNS[cur].search(t) for t in prior_turns) if cur in _SCRIPT_PATTERNS else False
            if (
                cur == "te"
                and best_code == "hi"
                and not has_prior_current_script
                and len(_SCRIPT_PATTERNS["hi"].findall(raw)) >= _FAST_HI_SCRIPT_CHARS
            ):
                return "hi"
            tail = [str(t or "").strip() for t in (recent_caller_turns or [raw])[-2:] if str(t or "").strip()]
            if len(tail) < 2 or not all(_dominant_indic_script(t, cur, allowed_codes) == best_code for t in tail):
                return None
        return best_code

    # Sustained English detection (never flip regional -> English on loanwords or mixed Indic turns).
    if cur != "en" and (not allowed_codes or "en" in allowed_codes):
        if _INDIC_ANY_RE.search(raw) or _HOLD_PROMPT_RE.search(raw):
            return None
        ent_tokens = tokenize_entity_words(entity_words)
        if len(_substantive_english_words(raw, ent_tokens)) >= 4:
            return "en"
        tail = [str(t or "").strip() for t in (recent_caller_turns or [raw])[-2:] if str(t or "").strip()]
        if len(tail) == 2 and all(
            not _INDIC_ANY_RE.search(t)
            and not _HOLD_PROMPT_RE.search(t)
            and len(_substantive_english_words(t, ent_tokens)) >= 2
            for t in tail
        ):
            return "en"

    return None


def can_switch_language(
    *,
    current_code: str,
    target_code: str,
    caller_text: str,
    supported_languages: list[str] | None = None,
    allow_switch: bool = True,
    turn_index: int = 1,
    auto_detect: bool = False,
    entity_words: set[str] | frozenset[str] = frozenset(),
    recent_caller_turns: Sequence[str] = (),
) -> bool:
    """Allow explicit requests globally, Turn-1 regional script, and smooth detection when `auto_detect=True`."""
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
    if auto_detect:
        detected = detect_spoken_language(
            caller_text,
            current_code=cur,
            supported_languages=supported_languages,
            entity_words=entity_words,
            recent_caller_turns=recent_caller_turns,
            allow_auto=True,
        )
        return detected == tgt
    # Strict mode (Collection default): permit Turn-1 upgrade from English to regional script.
    if turn_index <= 1 and cur == "en" and tgt in _SCRIPT_PATTERNS:
        return bool(_SCRIPT_PATTERNS[tgt].search(caller_text))
    # Never flip from regional -> English without an explicit request in strict mode.
    if cur != "en" and tgt == "en":
        return False
    return False
