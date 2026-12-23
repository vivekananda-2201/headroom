"""Speech hygiene, Telinglish-safe off-language guard, clause chunker, and claim-guard helpers."""

from __future__ import annotations

import re
from typing import Any, AsyncIterable

from headroom.worker.language import tokenize_entity_words

FINAL_GOODBYE_DIRECTIVE = (
    "Deliver one short, warm goodbye sentence in the active language without asking any new question."
)

LEAKED_CODE_RE = re.compile(r"functions?\.|end_call|finish_call|switch_language|```|\{\s*\"", re.I)
OPEN_BRACKET_RE = re.compile(r"^\s*[\[{]")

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
        "ok", "okay", "yes", "yeah", "no", "hello", "hi", "bye", "thanks", "thank", "please", "sorry",
        "order", "orders", "enquiry", "inquiry", "invoice", "bill", "amount", "payment", "pay", "paid",
        "price", "rate", "rates", "stock", "quantity", "qty", "delivery", "dispatch", "whatsapp", "email", "sms",
        "upi", "phonepe", "gpay", "paytm", "cash", "credit", "gst", "discount", "offer", "offers", "brand", "brands",
        "parts", "part", "spare", "spares", "oem", "aftermarket", "genuine", "automobile", "automotive",
        "product", "products", "item", "items", "batch", "date", "time", "tomorrow", "today", "callback",
        "number", "phone", "address", "shop", "dealer", "retailer", "wholesaler", "mechanic", "garage",
        "account", "balance", "promise", "dispute", "complaint", "ticket", "reference", "sir", "madam",
        "rupees", "rs", "lakh", "crore", "percent", "minimum", "maximum", "moq", "margin", "warranty",
        "sample", "catalogue", "catalog", "details", "brochure", "supplier", "vendor", "institutional",
        "furniture", "lighting", "school", "schools", "hospital", "hospitals", "office", "offices", "export",
        "brake", "pad", "pads", "clutch", "filter", "oil", "battery", "tyre", "tyres", "chain", "kit",
    }
)


_REPEATED_STT_TOKEN_RE = re.compile(r"(?<!\S)(\S+)(?:\s+\1){3,}(?!\S)", re.IGNORECASE)


def clean_stt_text(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if not cleaned:
        return ""
    # Collapse pathological 4+ identical consecutive token loops (e.g. "word word word word...")
    # while leaving natural doubles/triples untouched.
    return _REPEATED_STT_TOKEN_RE.sub(r"\1 \1", cleaned)


def looks_like_question(text: str) -> bool:
    return bool(_QUESTION_RE.search(str(text or "")))


def is_passive_invitation(text: str) -> bool:
    return bool(_PASSIVE_INVITATION_RE.search(str(text or "")))


_INDIC_DIGIT_TRANS = str.maketrans(
    "०१२३४५६७८९"  # Devanagari
    "౦౧౨౩౪౫౬౭౮౯"  # Telugu
    "೦೧೨೩೪೫೬೭೮೯"  # Kannada
    "௦௧௨௩௪௫௬௭൮൯"  # Tamil
    "൦൧൨൩൪൫൬൭൮൯",  # Malayalam
    "0123456789" * 5,
)

_CLOSING_THANKS_RE = re.compile(
    r"(?:\b(?:thank\s+you|thanks|have\s+a\s+(?:good|great|nice)\s+day|goodbye|bye)\b|"
    r"ధన్యవాద|థాంక్స్|థాంక్యూ|మంచి\s*రోజు|ఉంటానం|ఉంటాను|నమస్కార|"
    r"धन्यवाद|शुक्रिया|दिन\s*शुभ|नमस्ते|"
    r"ಧನ್ಯವಾದ|ಒಳ್ಳೆಯ\s*ದಿನ|ನಮಸ್ಕಾರ|"
    r"நன்றி|நல்ல\s*நாள்|வணக்கம்|"
    r"നന്ദി|നല്ല\s*ദിവസം|നമസ്കാരം)",
    re.IGNORECASE,
)


def normalize_indic_digits(text: str) -> str:
    """Convert Devanagari/Telugu/Kannada/Tamil/Malayalam numerals to ASCII 0-9."""
    return str(text or "").translate(_INDIC_DIGIT_TRANS)


def has_closing_thanks(text: str) -> bool:
    """Return True if an assistant turn already includes a warm thank-you or goodbye."""
    return bool(_CLOSING_THANKS_RE.search(str(text or "")))


_THANKS_TOKEN_RE = re.compile(
    r"(?:\b(?:thank\s+you|thanks|thank\s+u)\b|ధన్యవాద|థాంక్స్|థాంక్యూ|धन्यवाद|शुक्रिया|ಧನ್ಯವಾದ|நன்றி|നന്ദി)",
    re.IGNORECASE,
)
_FAREWELL_TOKEN_RE = re.compile(
    r"(?:\b(?:goodbye|good\s+bye|bye|have\s+a\s+(?:good|great|nice)\s+day|talk\s+soon)\b|"
    r"నమస్కార|మంచి\s*రోజు|ఉంటాను|ఉంటానండి|ఉంటానండీ|బై|"
    r"नमस्कार|नमस्ते|दिन\s*शुभ|बाय|"
    r"ನಮಸ್ಕಾರ|ಒಳ್ಳೆಯ\s*ದಿನ|ಬಾಯ್|"
    r"வணக்கம்|நல்ல\s*நாள்|"
    r"നമസ്കാരം|നല്ല\s*ദിവസം)",
    re.IGNORECASE,
)
_EXPLICIT_GOODBYE_ONLY_RE = re.compile(
    r"(?:\b(?:goodbye|good\s+bye|have\s+a\s+(?:good|great|nice)\s+day)\b|మంచి\s*రోజు|दिन\s*शुभ|ಒಳ್ಳೆಯ\s*ದಿನ|நல்ல\s*நாள்|നല്ല\s*ദിവസം)",
    re.IGNORECASE,
)


def has_explicit_farewell(text: str) -> bool:
    """Return True ONLY when an assistant turn clearly delivers an end-of-call farewell.

    Requires either a dedicated farewell phrase (e.g. 'goodbye', 'have a great day')
    OR both a thank-you token AND a greeting/farewell token (e.g. 'ధన్యవాదాలు, నమస్కారం'),
    and never matches questions or passive help invitations.
    """
    cleaned = str(text or "").strip()
    if not cleaned or looks_like_question(cleaned) or is_passive_invitation(cleaned):
        return False
    if _EXPLICIT_GOODBYE_ONLY_RE.search(cleaned):
        return True
    return bool(_THANKS_TOKEN_RE.search(cleaned) and _FAREWELL_TOKEN_RE.search(cleaned))


def fallback_goodbye_for_language(lang_code: str) -> str:
    return {
        "te": "మీ సమయానికి ధన్యవాదాలు అండి. మంచి రోజు అండి, నమస్కారం.",
        "hi": "आपके समय के लिए धन्यवाद जी। आपका दिन शुभ हो, नमस्कार।",
        "kn": "ನಿಮ್ಮ ಸಮಯಕ್ಕೆ ಧನ್ಯವಾದಗಳು. ಒಳ್ಳೆಯ ದಿನ, ನಮಸ್ಕಾರ.",
        "ta": "உங்கள் நேரத்திற்கு நன்றி. நல்ல நாள், வணக்கம்.",
        "ml": "നിങ്ങളുടെ സമയത്തിന് നന്ദി. നല്ല ദിവസം, നമസ്കാരം.",
        "en": "Thank you for your time. Have a great day!",
    }.get(lang_code, "Thank you for your time. Have a great day!")


def strip_foreign_indic_words(text: str, active_lang_code: str) -> str:
    """Normalize Indic numerals to ASCII and drop tokens containing foreign Indic letters."""
    normalized = normalize_indic_digits(text)
    active_re = _SCRIPT_RANGES.get(active_lang_code)
    if not active_re or not normalized:
        return normalized
    cleaned_tokens: list[str] = []
    for tok in str(normalized).split():
        has_foreign = False
        for ch in tok:
            cp = ord(ch)
            if 0x0900 <= cp <= 0x0D7F and cp not in (0x0964, 0x0965) and not active_re.match(ch):
                has_foreign = True
                break
        if not has_foreign:
            cleaned_tokens.append(tok)
    return " ".join(cleaned_tokens).strip()


_DOTTED_INITIAL_GLUED_RE = re.compile(r"\b([A-Za-z])\.(?=[A-Za-z])")
_DOTTED_INITIAL_PAIR_END_RE = re.compile(r"\b([A-Za-z])\s+([A-Za-z])\.(?=\s|$)")


def normalize_dotted_initials(text: str) -> str:
    """Replace glued initial dots (e.g. 'B.A.Automobiles', 'A.R. Spares') with spaces for natural TTS."""
    out = _DOTTED_INITIAL_GLUED_RE.sub(r"\1 ", str(text or ""))
    out = _DOTTED_INITIAL_PAIR_END_RE.sub(r"\1 \2", out)
    return re.sub(r"\s{2,}", " ", out)


def speakable(text: str) -> str:
    """Strip markdown/control artifacts and normalize dotted initials so TTS speaks clean prose."""
    out = normalize_dotted_initials(str(text or ""))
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
    Safe for opening 28-char clauses and Telinglish phrases starting with brand/product loanwords.
    """
    if finished or active_lang_code == "en":
        return False
    text = str(chunk or "").strip()
    if len(text) < 36:
        return False
    script_re = _SCRIPT_RANGES.get(active_lang_code)
    if script_re and script_re.search(text):
        return False
    words = [w.lower() for w in _LATIN_WORD_RE.findall(text)]
    if len(words) < 7:
        return False
    whitelist = DEFAULT_LOANWORDS | tokenize_entity_words(entity_words)
    non_whitelisted = [w for w in words if w not in whitelist]
    return len(non_whitelisted) >= 6 and (len(non_whitelisted) / len(words)) >= 0.70


def fallback_prompt_for_language(lang_code: str) -> str:
    return {
        "te": "చెప్పండి అండీ?",
        "hi": "बताइए जी?",
        "kn": "ಹೇಳಿ?",
        "ta": "சொல்லுங்க?",
        "ml": "പറയൂ?",
        "en": "Could you share a bit more?",
    }.get(lang_code, "Could you share a bit more?")


async def iter_tts_clauses(
    chunks: AsyncIterable[str],
    *,
    active_lang_code_fn: Any,
    entity_words: set[str] | frozenset[str] = frozenset(),
    finished_fn: Any = lambda: False,
    first_clause_chars: int = 18,
    subsequent_clause_chars: int = 75,
) -> AsyncIterable[str]:
    """Buffer streaming LLM tokens into natural clause chunks before TTS & off-language filtering."""
    first_limit = max(10, min(int(first_clause_chars or 18), 100))
    pending = ""
    emitted = False
    saw_stripped = False
    need_space = False

    def _emit(val: str) -> str:
        nonlocal emitted, need_space
        out_str = (" " if need_space and not val.startswith(" ") else "") + val
        emitted = True
        need_space = True
        return out_str

    def _filter(piece: str) -> str:
        active_code = str(active_lang_code_fn())
        cleaned = strip_foreign_indic_words(normalize_indic_digits(speakable(piece)), active_code)
        if not cleaned:
            return ""
        if is_off_language_english(
            cleaned,
            active_lang_code=active_code,
            entity_words=entity_words,
            finished=bool(finished_fn()),
        ):
            return ""
        return cleaned

    async for chunk in chunks:
        pending += str(chunk or "")
        if code := LEAKED_CODE_RE.search(pending):
            before = pending[: code.start()].strip()
            if before:
                out = _filter(before)
                if out:
                    yield _emit(out)
            async for _ in chunks:
                pass
            return
        if OPEN_BRACKET_RE.search(pending):
            continue
        if m := re.search(r"[,.;?!—\n](?=\s|$)", pending):
            cut = m.end()
        else:
            clause_limit = subsequent_clause_chars if emitted else first_limit
            if len(pending) >= clause_limit:
                cand = max(pending.rfind(" "), pending.rfind("\n"))
                cut = cand if (emitted or cand >= 12) else -1
            else:
                cut = -1
        if cut > 0:
            piece = pending[: cut + 1] if cut < len(pending) and pending[cut] in " \n" else pending[:cut]
            out = _filter(piece)
            if out:
                yield _emit(out)
            elif piece.strip():
                saw_stripped = True
            pending = pending[cut:].lstrip(" ")

    if pending.strip():
        out = _filter(pending)
        if out:
            yield _emit(out)
        else:
            saw_stripped = True

    if not emitted and saw_stripped and not bool(finished_fn()):
        yield fallback_prompt_for_language(str(active_lang_code_fn()))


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
