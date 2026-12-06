from __future__ import annotations

import re
from dataclasses import dataclass

# Matches explicit order identifiers like ORD-10042, ord_20455_ab, or "order #987654"
_EXPLICIT_CODE_RE = re.compile(r"\b(?:ORD|ORDER|SO|PO)[-_#:]?[A-Z0-9]{3,24}\b", re.IGNORECASE)
_CONTEXT_REF_RE = re.compile(
    r"\b(?:order|order\s*(?:id|number|#|no\.?))\s*[:#-]?\s*([A-Z0-9][A-Z0-9_-]{2,23})\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ProtectedOrderText:
    protected_text: str
    order_ids: list[str]
    primary_order_id: str | None
    placeholders: dict[str, str]


def extract_order_ids(text: str, explicit_order_id: str | None = None) -> list[str]:
    """Extract unique order IDs in order of appearance, honoring explicit_order_id first."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str | None) -> None:
        if not candidate:
            return
        cleaned = candidate.strip().strip("#:")
        if len(cleaned) < 3:
            return
        norm_key = cleaned.upper()
        if norm_key not in seen:
            seen.add(norm_key)
            found.append(cleaned)

    _add(explicit_order_id)

    for match in _EXPLICIT_CODE_RE.finditer(text):
        _add(match.group(0))

    for match in _CONTEXT_REF_RE.finditer(text):
        _add(match.group(1))

    return found


def protect_order_ids(text: str, explicit_order_id: str | None = None) -> ProtectedOrderText:
    """Replace order IDs with __ORDER_ID_k__ tokens before PII redaction runs."""
    order_ids = extract_order_ids(text, explicit_order_id=explicit_order_id)
    placeholders: dict[str, str] = {}
    protected = text

    # Sort longest-first so longer order IDs are replaced before any shorter prefix substring
    candidates_in_text = sorted(
        {m.group(0) for m in _EXPLICIT_CODE_RE.finditer(text)}
        | {m.group(1) for m in _CONTEXT_REF_RE.finditer(text)},
        key=len,
        reverse=True,
    )

    counter = 0
    for token_val in candidates_in_text:
        pattern = re.compile(rf"(?<!\w){re.escape(token_val)}(?!\w)", re.IGNORECASE)
        if pattern.search(protected):
            placeholder = f"__ORDER_ID_{counter}__"
            counter += 1
            placeholders[placeholder] = token_val
            protected = pattern.sub(placeholder, protected)

    primary = order_ids[0] if order_ids else None
    return ProtectedOrderText(
        protected_text=protected,
        order_ids=order_ids,
        primary_order_id=primary,
        placeholders=placeholders,
    )


def restore_order_ids(text: str, placeholders: dict[str, str]) -> str:
    """Restore __ORDER_ID_k__ placeholders after PII redaction has completed."""
    restored = text
    for placeholder, original_value in placeholders.items():
        restored = restored.replace(placeholder, original_value)
    return restored
