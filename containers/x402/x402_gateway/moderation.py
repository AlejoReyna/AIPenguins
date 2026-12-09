"""Input checks run before any payment is verified (never charge for a refused question).

The patterns mirror ``containers/bots/bots/safety.py`` (``OutputFilter``): the
gateway image cannot import the bots package, and a parity test keeps the
two in step. The bridge still runs the real ``OutputFilter`` afterwards.
"""

from __future__ import annotations

import re
import unicodedata

from .config import MAX_CALLER_CHARS, MAX_QUESTION_CHARS

MAX_DIGITS = 6

_SCHEME_RE = re.compile(r"(?:\b[a-z][a-z0-9+.-]{1,12}://|\bwww\s*\.)", re.IGNORECASE)
_DOMAIN_RE = re.compile(
    r"(?<![\w@])[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]{1,63})*\.[a-z]{2,24}(?![\w])",
    re.IGNORECASE,
)
_SPOKEN_DOMAIN_RE = re.compile(
    r"\b(?:punto|dot)\s+(?:com|net|org|es|mx|ar|cl|co|io|gg|tv|me|ly|xyz|app|dev|info|club|online|site)\b"
    r"|\[\s*\.\s*\]|\(\s*(?:punto|dot|\.)\s*\)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
_HANDLE_RE = re.compile(r"(?<!\w)@\w{2,}|\b(?:arroba)\b|\[\s*at\s*\]|\(\s*at\s*\)", re.IGNORECASE)
_DIGIT_RUN_RE = re.compile(r"\d(?:[\s().+-]?\d)*")
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value).casefold())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


def filter_reason(text: str, blocklist: tuple[str, ...] = ()) -> str | None:
    """Same reasons as the bots OutputFilter: email, url, digits, blocklist."""
    if _EMAIL_RE.search(text) or _HANDLE_RE.search(text):
        return "email"
    if _SCHEME_RE.search(text) or _SPOKEN_DOMAIN_RE.search(text) or _DOMAIN_RE.search(text):
        return "url"
    for run in _DIGIT_RUN_RE.findall(text):
        if sum(c.isdigit() for c in run) >= MAX_DIGITS:
            return "digits"
    if blocklist:
        folded = fold(text)
        tokens = set(folded.split()) | set(_WORD_RE.findall(folded))
        joined = " " + " ".join(_WORD_RE.findall(folded)) + " "
        for entry in blocklist:
            if " " in entry:
                if " " + " ".join(_WORD_RE.findall(entry)) + " " in joined:
                    return "blocklist"
            elif entry in tokens:
                return "blocklist"
    return None


class InputRejected(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def check_ask(document: object, blocklist: tuple[str, ...] = ()) -> None:
    """Raise InputRejected (400/422) unless the body is a question we may charge for."""
    if not isinstance(document, dict):
        raise InputRejected(400, "invalid_json")
    question, caller = document.get("question"), document.get("caller_name")
    if not isinstance(question, str) or not question.strip():
        raise InputRejected(400, "question_required")
    if len(question) > MAX_QUESTION_CHARS:
        raise InputRejected(400, "question_too_long")
    if caller is not None and (not isinstance(caller, str) or len(caller) > MAX_CALLER_CHARS):
        raise InputRejected(400, "invalid_caller_name")
    for value in (question, caller or ""):
        if any(unicodedata.category(c) == "Cc" for c in value):
            raise InputRejected(400, "control_characters")
        reason = filter_reason(value, blocklist)
        if reason:
            raise InputRejected(422, "input_" + reason)
