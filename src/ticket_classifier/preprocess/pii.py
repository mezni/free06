from __future__ import annotations

import re
from dataclasses import dataclass

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}[- ](?!00)\d{2}[- ](?!0000)\d{4}\b")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?!\w)"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\w)(?:\d[ -]*?){13,19}(?!\w)")


@dataclass(frozen=True)
class PIIRedactionResult:
    redacted_text: str
    redaction_counts: dict[str, int]

    @property
    def had_pii(self) -> bool:
        return sum(self.redaction_counts.values()) > 0


def passes_luhn(digits_only: str) -> bool:
    """Return True if a 13-19 digit string passes the Luhn checksum algorithm."""
    if not digits_only.isdigit() or not (13 <= len(digits_only) <= 19):
        return False
    total = 0
    reverse_digits = [int(ch) for ch in reversed(digits_only)]
    for idx, digit in enumerate(reverse_digits):
        if idx % 2 == 1:
            doubled = digit * 2
            total += doubled - 9 if doubled > 9 else doubled
        else:
            total += digit
    return total % 10 == 0


def redact_pii(text: str) -> PIIRedactionResult:
    """Redact cards (Luhn-verified), emails, SSNs, and phone numbers."""
    counts: dict[str, int] = {
        "card": 0,
        "email": 0,
        "ssn": 0,
        "phone": 0,
    }
    output = text

    def _replace_card(match: re.Match[str]) -> str:
        raw_match = match.group(0)
        digits = re.sub(r"\D", "", raw_match)
        if passes_luhn(digits):
            counts["card"] += 1
            return "[REDACTED_CARD]"
        return raw_match

    output = _CARD_CANDIDATE_RE.sub(_replace_card, output)

    def _replace_email(_: re.Match[str]) -> str:
        counts["email"] += 1
        return "[REDACTED_EMAIL]"

    output = _EMAIL_RE.sub(_replace_email, output)

    def _replace_ssn(_: re.Match[str]) -> str:
        counts["ssn"] += 1
        return "[REDACTED_SSN]"

    output = _SSN_RE.sub(_replace_ssn, output)

    def _replace_phone(match: re.Match[str]) -> str:
        candidate = match.group(0)
        if "__ORDER_ID_" in candidate or "[REDACTED_" in candidate:
            return candidate
        digits = re.sub(r"\D", "", candidate)
        if len(digits) < 7 or len(digits) > 15:
            return candidate
        counts["phone"] += 1
        return "[REDACTED_PHONE]"

    output = _PHONE_RE.sub(_replace_phone, output)

    return PIIRedactionResult(redacted_text=output, redaction_counts=counts)
