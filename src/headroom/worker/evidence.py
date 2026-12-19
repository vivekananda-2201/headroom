"""Speech hygiene, off-language guard, question detection, and claim-guard helpers."""

from __future__ import annotations

import re

FINAL_GOODBYE_DIRECTIVE = (
    "Deliver one short, warm goodbye sentence in the active language without asking any new question."
)

_QUESTION_RE = re.compile(
    r"(\?|\b(?:when|what|which|where|who|how|can you|could you|would you|will you|is this|are you|do you|shall i)\b|"
    r"ఎప్పుడు|ఎంత|ఎలా|ఎక్కడ|ఉందా|గలరా|వస్తుందా|చేయవచ్చా|చెప్పగలరా|అవునా|"
    r"कब|कितना|क्या|कैसे|बताइए|हैं क्या|सकते हैं)",
    re.IGNORECASE,
)
_PASSIVE_INVITATION_RE = re.compile(
    r"\b(?:how can i help|how may i help|let me know if you need anything|anything else i can help|"
    r"సహాయం కావాలా|ఏమైనా సహాయం|और कुछ मदद)\b",
    re.IGNORECASE,
)
_LATIN_WORD_RE = re.compile(r"[a-zA-Z]{2,}")
_SCRIPT_RANGES = {
    "te": re.compile(r"[\u0C00-\u0C7F]"),
    "hi": re.compile(r"[\u0900-\u097F]"),
    "kn": re.compile(r"[\u0C80-\u0CFF]"),
    "ta": re.compile(r"[\u0B80-\u0BFF]"),
    "ml": re.compile(r"[\u0D00-\u0D7F]"),
}

DEFAULT_LOANWORDS: frozenset[str] = frozenset(
    {
        "ok", "okay", "yes", "no", "hello", "hi", "bye", "thanks", "thank", "please", "sorry",
        "order", "enquiry", "inquiry", "invoice", "bill", "amount", "payment", "pay", "paid",
        "price", "rate", "stock", "quantity", "delivery", "dispatch", "whatsapp", "email", "sms",
        "upi", "phonepe", "gpay", "paytm", "cash", "credit", "gst", "discount", "offer", "brand",
        "parts", "product", "item", "batch", "date", "time", "tomorrow", "today", "callback",
        "number", "phone", "address", "shop", "dealer", "retailer", "wholesaler", "mechanic",
        "account", "balance", "promise", "dispute", "complaint", "ticket", "reference", "sir", "madam",
        "rupees", "rs", "lakh", "crore", "percent", "minimum", "maximum", "sample", "catalogue", "catalog",
    }
)


def clean_stt_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    return cleaned


def looks_like_question(text: str) -> bool:
    return bool(_QUESTION_RE.search(str(text or "")))


def is_passive_invitation(text: str) -> bool:
    return bool(_PASSIVE_INVITATION_RE.search(str(text or "")))


def speakable(text: str) -> str:
    """Strip markdown/control artifacts so TTS speaks clean prose."""
    out = str(text or "")
    out = re.sub(r"\*{1,3}|_{1,2}|`{1,3}", "", out)
    out = re.sub(r"#+\s*", "", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def is_off_language_english(
    chunk: str,
    *,
    active_lang_code: str,
    entity_words: set[str] | frozenset[str] = frozenset(),
    finished: bool = False,
) -> bool:
    """Detect accidental full-English assistant drift during a non-English call.

    Always returns False once `finished=True` so closing goodbyes are never silenced.
    Allows loanwords, brand/catalog tokens, and short mixed Telinglish phrases.
    """
    if finished or active_lang_code == "en":
        return False
    text = str(chunk or "").strip()
    if len(text) < 28:
        return False
    script_re = _SCRIPT_RANGES.get(active_lang_code)
    if script_re and script_re.search(text):
        return False
    words = [w.lower() for w in _LATIN_WORD_RE.findall(text)]
    if len(words) < 6:
        return False
    whitelist = DEFAULT_LOANWORDS | {w.lower() for w in entity_words if w}
    non_whitelisted = [w for w in words if w not in whitelist]
    return len(non_whitelisted) >= 5 and (len(non_whitelisted) / len(words)) >= 0.65


def missing_claimed_tool(
    *,
    outcome: str,
    succeeded_tools: set[str],
    claim_guards: dict[str, set[str]],
) -> set[str] | None:
    """Return missing required tool set if `outcome` requires a succeeded tool first."""
    code = str(outcome or "").strip().upper()
    required = claim_guards.get(code)
    if not required:
        return None
    if succeeded_tools & required:
        return None
    return set(required)
