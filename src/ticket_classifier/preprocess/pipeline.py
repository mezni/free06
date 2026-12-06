from __future__ import annotations

from dataclasses import dataclass

from ticket_classifier.preprocess.cleaning import compose_raw_ticket_text
from ticket_classifier.preprocess.language import detect_language
from ticket_classifier.preprocess.order_ids import protect_order_ids, restore_order_ids
from ticket_classifier.preprocess.pii import redact_pii
from ticket_classifier.schemas import TicketIn


@dataclass(frozen=True)
class PreprocessResult:
    preprocessed_text: str
    order_id: str | None
    order_ids: list[str]
    language: str
    had_pii: bool
    redaction_counts: dict[str, int]


def preprocess_ticket(ticket: TicketIn) -> PreprocessResult:
    """
    Order of operations (Step 7):
    1. Clean & normalize text
    2. Protect order IDs before PII redaction so order numbers are never mistaken for cards/phones
    3. Redact PII (Luhn-checked cards, emails, SSNs, phones)
    4. Restore protected order IDs
    5. Detect language (honoring valid language_hint)
    """
    combined = compose_raw_ticket_text(ticket.subject, ticket.body)
    protected = protect_order_ids(combined, explicit_order_id=ticket.order_id)
    redacted = redact_pii(protected.protected_text)
    final_text = restore_order_ids(redacted.redacted_text, protected.placeholders)
    language = detect_language(final_text, language_hint=ticket.language_hint)

    return PreprocessResult(
        preprocessed_text=final_text,
        order_id=protected.primary_order_id,
        order_ids=protected.order_ids,
        language=language,
        had_pii=redacted.had_pii,
        redaction_counts=redacted.redaction_counts,
    )
