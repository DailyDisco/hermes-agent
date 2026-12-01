"""Voice transcript, payment-card (Luhn), and OAuth URL ``state`` redaction.

Adapted from CopilotKit/openbot's ``shared/recorder-masking.ts`` to protect
speech-to-text transcripts, payment card numbers, and OAuth callback ``state``
parameters without importing heavy dependencies or creating circular imports with
``agent.redact``.
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qsl, unquote_plus, urlsplit

REDACTED = "[redacted]"

_CARD_MIN_DIGITS = 13
_CARD_MAX_DIGITS = 19
_CARD_MIN_GROUP_DIGITS = 3

# Standard ISO/IEC 7812 payment-card IIN prefixes so unspaced numeric IDs/timestamps
# (e.g. 13-digit Unix ms timestamps) do not trigger false positives in general tool text.
_KNOWN_CARD_IIN_RE = re.compile(
    r"^(?:"
    r"4\d{12}(?:\d{3})?(?:\d{3})?"
    r"|5[1-5]\d{14}"
    r"|2(?:22[1-9]|2[3-9]\d|[3-6]\d{2}|7[01]\d|720)\d{12}"
    r"|3[47]\d{13}"
    r"|6(?:011|5\d{2})\d{12}"
    r")$"
)

_CARD_GROUPS_RE = re.compile(r"(?<!\w)\d+(?:[ -]\d+)*(?!\w)")
_DIGIT_GROUP_RE = re.compile(r"\d+")

# Spoken transcript redaction (OpenBot recorder-masking.ts::scrubTranscript)
_SPOKEN_DIGITS_REDACTED = 6
_SPOKEN_GAP = r"(?:\s*[,.\-\u2013]\s*|\s+)"
_SPOKEN_NUMBER_RE = re.compile(
    rf"(\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+)?"
    rf"(?<!\d)(\d+(?:{_SPOKEN_GAP}\d+)*)",
    re.IGNORECASE,
)
_SPOKEN_SECRET_RE = re.compile(
    r"\b(?:cards?|credit|debit|accounts?|routing|iban|ssn|social\s+security|"
    r"pin|cvv\d?|cvc|security\s+codes?|pass[\s-]?codes?|pass[\s-]?words?|"
    r"otp|verification\s+codes?)\b",
    re.IGNORECASE,
)
_SPOKEN_WORD_RE = re.compile(r"[^\W_]+")
_REDACTED_RUN_RE = re.compile(
    rf"{re.escape(REDACTED)}(?:{_SPOKEN_GAP}{re.escape(REDACTED)})+"
)
_DAY_AND_YEAR_RE = re.compile(r"^\d{1,2},?\s+(?:1[89]|20)\d\d$")

# OAuth / auth-flow URL detection (OpenBot recorder-masking.ts::authFlowUrl)
_AUTH_URL_WORDS_RE = re.compile(
    r" (?:auth(?!or)[a-z\d]*|oauth[a-z\d]*|login|logon|log in|signin|sign in|"
    r"sso|saml|oidc|openid|mfa|2 ?fa|two ?factor|2 ?step|two ?step|otp|totp|"
    r"verif[a-z]*|tokens?|callback|challenge) "
)
_URL_CANDIDATE_RE = re.compile(
    r"(?:https?://[^\s\"'<>]+|(?<![A-Za-z0-9_.-])/[^\s\"'<>]*\?[^\s\"'<>]+)"
)
_STATE_PARAM_RE = re.compile(
    r"([?&;])(state)=([^#&;\s\"'<>]*(?:'[A-Za-z0-9_~+%\-][^#&;\s\"'<>]*)*)",
    re.IGNORECASE,
)


def luhn_valid(digits: str) -> bool:
    """Return True if *digits* is a non-empty ASCII digit string passing Luhn check."""
    if not digits or not digits.isascii() or not digits.isdigit():
        return False
    total = 0
    double = False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if double:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        double = not double
    return total % 10 == 0


def _is_card_number(digits: str, *, require_iin: bool) -> bool:
    if not (_CARD_MIN_DIGITS <= len(digits) <= _CARD_MAX_DIGITS):
        return False
    if not luhn_valid(digits):
        return False
    if require_iin and not _KNOWN_CARD_IIN_RE.match(digits):
        return False
    return True


def _redact_spans(text: str, spans: list[tuple[int, int]], marker: str) -> str:
    if not spans:
        return text
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(text[cursor:start])
        parts.append(marker)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _scrub_card_run(
    run: str, *, marker: str, strict_iin_for_unspaced: bool
) -> str:
    groups = [
        (m.group(0), m.start(), m.end())
        for m in _DIGIT_GROUP_RE.finditer(run)
    ]
    if not groups:
        return run
    if len(groups) == 1:
        digits = groups[0][0]
        return (
            marker
            if _is_card_number(digits, require_iin=strict_iin_for_unspaced)
            else run
        )
    joined_all = "".join(g[0] for g in groups)
    if all(len(g[0]) >= _CARD_MIN_GROUP_DIGITS for g in groups) and _is_card_number(
        joined_all, require_iin=False
    ):
        return marker
    spans: list[tuple[int, int]] = []
    for first in range(len(groups)):
        head_start = groups[first][1]
        digits = ""
        for last in range(first, len(groups)):
            grp_digits, _, grp_end = groups[last]
            if len(grp_digits) < _CARD_MIN_GROUP_DIGITS:
                break
            digits += grp_digits
            if len(digits) > _CARD_MAX_DIGITS:
                break
            if _is_card_number(digits, require_iin=False):
                spans.append((head_start, grp_end))
    return _redact_spans(run, spans, marker)


def scrub_card_numbers(
    text: str,
    *,
    marker: str = REDACTED,
    strict_iin_for_unspaced: bool = False,
) -> str:
    """Redact 13-to-19-digit Luhn-valid payment card numbers in *text*."""
    if not text or len(text) < _CARD_MIN_DIGITS or not any(ch.isdigit() for ch in text):
        return text
    return _CARD_GROUPS_RE.sub(
        lambda m: _scrub_card_run(
            m.group(0),
            marker=marker,
            strict_iin_for_unspaced=strict_iin_for_unspaced,
        ),
        text,
    )


def _scrub_spoken_run(run: str, *, after_month: bool, marker: str) -> str:
    digits = "".join(ch for ch in run if ch.isdigit())
    if len(digits) >= _SPOKEN_DIGITS_REDACTED:
        if after_month and _DAY_AND_YEAR_RE.match(run):
            return run
        return marker
    return run


def scrub_transcript(
    text: str,
    *,
    before: Optional[str] = None,
    marker: str = REDACTED,
) -> str:
    """Scrub spoken digits, secret-keyword numerals, card runs, and tokens from STT text.

    - Spoken numeric runs of >= 6 digits are redacted unless they form a full calendar
      date (e.g. ``October 18, 2026``).
    - Once a secret keyword (``pin``, ``cvv``, ``card``, ``otp``, ``password``, etc.)
      appears in *before* or in *text*, every subsequent alphanumeric word containing a
      digit is redacted to the end of the phrase and adjacent markers are folded.
    - Payment card numbers and general credential shapes are also redacted.
    """
    if not text:
        return text

    secret_match = _SPOKEN_SECRET_RE.search(text)
    if before and _SPOKEN_SECRET_RE.search(before):
        from_idx = 0
    elif secret_match:
        from_idx = secret_match.end()
    else:
        from_idx = len(text)

    head = text[:from_idx]
    tail = text[from_idx:]

    head = _SPOKEN_NUMBER_RE.sub(
        lambda m: (m.group(1) or "")
        + _scrub_spoken_run(
            m.group(2), after_month=m.group(1) is not None, marker=marker
        ),
        head,
    )

    if tail:
        tail = _SPOKEN_WORD_RE.sub(
            lambda m: marker if any(ch.isdigit() for ch in m.group(0)) else m.group(0),
            tail,
        )
        if marker == REDACTED:
            tail = _REDACTED_RUN_RE.sub(REDACTED, tail)
        else:
            custom_run = re.compile(
                rf"{re.escape(marker)}(?:{_SPOKEN_GAP}{re.escape(marker)})+"
            )
            tail = custom_run.sub(marker, tail)

    combined = scrub_card_numbers(
        head + tail, marker=marker, strict_iin_for_unspaced=False
    )
    from agent.redact import redact_sensitive_text

    return redact_sensitive_text(combined, force=False)


def _field_words(text: str) -> str:
    spaced = re.sub(r"([a-z])(?=[A-Z])", r"\1 ", text)
    spaced = re.sub(r"(\d)(?=[A-Z][a-z])", r"\1 ", spaced)
    spaced = re.sub(r"([A-Z]+)(?=[A-Z][a-z])", r"\1 ", spaced)
    tokens = [tok for tok in re.split(r"[^a-z\d]+", spaced.lower()) if tok]
    return f" {' '.join(tokens)} " if tokens else " "


def auth_flow_url(url: str) -> bool:
    """Return True when *url*'s host or path indicates sign-in, verification, or OAuth."""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
        where = f"{parsed.hostname or ''} {parsed.path or ''}".strip()
        if not where:
            where = re.sub(r"[?#].*$", "", url)
    except ValueError:
        where = re.sub(r"[?#].*$", "", url)
    return bool(_AUTH_URL_WORDS_RE.search(_field_words(unquote_plus(where))))


def redact_oauth_state_in_url(text: str) -> str:
    """Mask ``state=`` in OAuth callback / auth-flow URLs while sparing ``?state=open``."""
    if not text or "state=" not in text.lower():
        return text

    def _scrub_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        if "state=" not in raw_url.lower():
            return raw_url
        try:
            query = urlsplit(raw_url).query
        except ValueError:
            query = ""
        has_code = any(k.lower() == "code" for k, _ in parse_qsl(query, keep_blank_values=True))
        if not (has_code or auth_flow_url(raw_url)):
            return raw_url
        return _STATE_PARAM_RE.sub(r"\1\2=***", raw_url)

    return _URL_CANDIDATE_RE.sub(_scrub_url, text)
