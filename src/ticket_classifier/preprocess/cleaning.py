from __future__ import annotations

import re
import unicodedata

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_SPACE_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def normalize_text(raw: str) -> str:
    """Normalize Unicode, strip unsafe control chars, and collapse excess whitespace."""
    normalized = unicodedata.normalize("NFKC", raw)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _CONTROL_CHARS_RE.sub("", normalized)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in normalized.split("\n")]
    joined = "\n".join(lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def compose_raw_ticket_text(subject: str, body: str) -> str:
    """Combine normalized subject and body into a single deterministic document."""
    clean_subject = normalize_text(subject)
    clean_body = normalize_text(body)
    if clean_subject and clean_body:
        return f"subject: {clean_subject}\nbody: {clean_body}"
    if clean_subject:
        return f"subject: {clean_subject}"
    return f"body: {clean_body}"
