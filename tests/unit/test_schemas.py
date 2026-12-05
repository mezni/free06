from __future__ import annotations

import pytest
from pydantic import ValidationError

from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    FallbackReason,
    IdempotencyErrorResponse,
    IdempotencyStatus,
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
    build_fallback_classification,
)


def _valid_classification_payload(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "category": TicketCategory.BILLING,
        "priority": TicketPriority.NORMAL,
        "confidence": 0.92,
        "order_id": None,
        "language": "en",
        "needs_order_lookup": False,
        "needs_human_review": False,
        "assumptions": [],
        "source": ClassificationSource.LLM,
        "fallback_reason": None,
        "prompt_version": "v1.0.0",
        "model_version": "claude-sonnet-4-5",
        "schema_version": "3.2.0",
        "policy_version": "pol-v1-abc123",
    }
    base.update(overrides)
    return base


class TestTicketIn:
    def test_valid_minimal_ticket(self) -> None:
        ticket = TicketIn(ticket_id="tkt-100", body="Where is my invoice?")
        assert ticket.ticket_id == "tkt-100"
        assert ticket.subject == ""
        assert ticket.body == "Where is my invoice?"
        assert ticket.order_id is None

    def test_strips_whitespace_and_accepts_subject_only_when_body_non_empty(self) -> None:
        ticket = TicketIn(
            ticket_id="  tkt-101  ",
            subject="  Refund request  ",
            body="  Please refund order ORD-42.  ",
            customer_id="cust-9",
            thread_id="thr-1",
            order_id="ORD-42",
            language_hint="en",
        )
        assert ticket.ticket_id == "tkt-101"
        assert ticket.subject == "Refund request"
        assert ticket.body == "Please refund order ORD-42."
        assert ticket.order_id == "ORD-42"

    @pytest.mark.parametrize(
        ("kwargs", "description"),
        [
            ({"ticket_id": "", "body": "Help"}, "empty ticket_id"),
            ({"ticket_id": "tkt-1", "body": ""}, "empty body with no subject"),
            (
                {"ticket_id": "tkt-1", "subject": "   ", "body": "   "},
                "whitespace-only body/subject",
            ),
            ({"ticket_id": "tkt-1", "body": "x" * 16_001}, "body exceeds max length"),
            ({"ticket_id": "tkt-1", "body": "ok", "extra_field": "nope"}, "unexpected extra field"),
            ({"ticket_id": "tkt-1", "body": "ok", "language_hint": "e"}, "language_hint too short"),
        ],
    )
    def test_rejected_ticket_payloads(self, kwargs: dict[str, object], description: str) -> None:
        with pytest.raises(ValidationError, match="."):
            TicketIn.model_validate(kwargs)


class TestClassificationContract:
    @pytest.mark.parametrize("category", list(TicketCategory))
    def test_all_categories_accepted(self, category: TicketCategory) -> None:
        payload = _valid_classification_payload(category=category)
        result = Classification.model_validate(payload)
        assert result.category == category

    @pytest.mark.parametrize("priority", list(TicketPriority))
    def test_all_priorities_accepted(self, priority: TicketPriority) -> None:
        payload = _valid_classification_payload(priority=priority)
        result = Classification.model_validate(payload)
        assert result.priority == priority

    @pytest.mark.parametrize(
        "source", [ClassificationSource.CACHE, ClassificationSource.RULES, ClassificationSource.LLM]
    )
    def test_non_fallback_sources_require_null_fallback_reason(
        self, source: ClassificationSource
    ) -> None:
        payload = _valid_classification_payload(source=source, fallback_reason=None)
        result = Classification.model_validate(payload)
        assert result.source == source
        assert result.fallback_reason is None

    @pytest.mark.parametrize("confidence", [0.0, 0.001, 0.5, 0.999, 1.0])
    def test_confidence_within_bounds(self, confidence: float) -> None:
        result = Classification.model_validate(_valid_classification_payload(confidence=confidence))
        assert result.confidence == pytest.approx(confidence)

    @pytest.mark.parametrize("confidence", [-0.01, -1.0, 1.001, 2.5, float("nan")])
    def test_confidence_outside_bounds_rejected(self, confidence: float) -> None:
        with pytest.raises(ValidationError):
            Classification.model_validate(_valid_classification_payload(confidence=confidence))

    @pytest.mark.parametrize(
        "bad_field",
        ["prompt_version", "model_version", "schema_version", "policy_version"],
    )
    def test_missing_or_empty_provenance_fields_rejected(self, bad_field: str) -> None:
        payload = _valid_classification_payload()
        payload[bad_field] = ""
        with pytest.raises(ValidationError):
            Classification.model_validate(payload)

        payload.pop(bad_field)
        with pytest.raises(ValidationError):
            Classification.model_validate(payload)

    def test_extra_fields_rejected_on_classification(self) -> None:
        payload = _valid_classification_payload(unexpected="field")
        with pytest.raises(ValidationError):
            Classification.model_validate(payload)


class TestFallbackInvariants:
    @pytest.mark.parametrize("reason", list(FallbackReason))
    def test_valid_fallback_classification(self, reason: FallbackReason) -> None:
        payload = _valid_classification_payload(
            category=TicketCategory.OTHER,
            confidence=0.0,
            needs_human_review=True,
            source=ClassificationSource.FALLBACK,
            fallback_reason=reason,
        )
        result = Classification.model_validate(payload)
        assert result.source == ClassificationSource.FALLBACK
        assert result.fallback_reason == reason
        assert result.category == TicketCategory.OTHER
        assert result.needs_human_review is True

    def test_fallback_rejects_missing_reason(self) -> None:
        payload = _valid_classification_payload(
            category=TicketCategory.OTHER,
            needs_human_review=True,
            source=ClassificationSource.FALLBACK,
            fallback_reason=None,
        )
        with pytest.raises(ValidationError, match="fallback_reason"):
            Classification.model_validate(payload)

    def test_fallback_rejects_non_other_category(self) -> None:
        payload = _valid_classification_payload(
            category=TicketCategory.SHIPPING,
            needs_human_review=True,
            source=ClassificationSource.FALLBACK,
            fallback_reason=FallbackReason.LLM_TIMEOUT,
        )
        with pytest.raises(ValidationError, match="category='other'"):
            Classification.model_validate(payload)

    def test_fallback_rejects_needs_human_review_false(self) -> None:
        payload = _valid_classification_payload(
            category=TicketCategory.OTHER,
            needs_human_review=False,
            source=ClassificationSource.FALLBACK,
            fallback_reason=FallbackReason.LLM_ERROR,
        )
        with pytest.raises(ValidationError, match="needs_human_review"):
            Classification.model_validate(payload)

    def test_non_fallback_rejects_non_null_fallback_reason(self) -> None:
        payload = _valid_classification_payload(
            source=ClassificationSource.LLM,
            fallback_reason=FallbackReason.INVALID_OUTPUT,
        )
        with pytest.raises(ValidationError, match="fallback_reason must be null"):
            Classification.model_validate(payload)

    def test_build_fallback_classification_helper(self) -> None:
        fb = build_fallback_classification(
            fallback_reason=FallbackReason.LLM_TIMEOUT,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1-abc123",
            order_id="ORD-777",
        )
        assert fb.category == TicketCategory.OTHER
        assert fb.needs_human_review is True
        assert fb.needs_order_lookup is True
        assert fb.order_id == "ORD-777"
        assert fb.source == ClassificationSource.FALLBACK
        assert fb.fallback_reason == FallbackReason.LLM_TIMEOUT
        assert fb.confidence == 0.0


class TestSupportingSchemas:
    def test_llm_tool_input_rejects_extra_fields(self) -> None:
        with pytest.raises(ValidationError):
            LLMClassificationToolInput.model_validate(
                {
                    "category": "technical",
                    "priority": "high",
                    "confidence": 0.85,
                    "needs_human_review": False,  # not part of tool input schema
                }
            )

    def test_idempotency_enums_and_error_response(self) -> None:
        assert set(IdempotencyStatus) == {
            IdempotencyStatus.IN_PROGRESS,
            IdempotencyStatus.COMPLETED,
            IdempotencyStatus.FAILED_RETRYABLE,
            IdempotencyStatus.FAILED_TERMINAL,
        }
        err = IdempotencyErrorResponse(
            code="idempotency_key_payload_mismatch",
            message="Payload hash does not match original request.",
        )
        assert err.code == "idempotency_key_payload_mismatch"
        assert err.retry_after_seconds is None
