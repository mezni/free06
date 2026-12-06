from __future__ import annotations

from enum import StrEnum
from typing import Literal

SCHEMA_VERSION = "3.2.0"

from pydantic import BaseModel, ConfigDict, Field, model_validator


class TicketCategory(StrEnum):
    REFUND = "refund"
    SHIPPING = "shipping"
    BILLING = "billing"
    TECHNICAL = "technical"
    ACCOUNT = "account"
    OTHER = "other"


class TicketPriority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class ClassificationSource(StrEnum):
    CACHE = "cache"
    RULES = "rules"
    LLM = "llm"
    FALLBACK = "fallback"


class FallbackReason(StrEnum):
    LLM_TIMEOUT = "llm_timeout"
    LLM_ERROR = "llm_error"
    INVALID_OUTPUT = "invalid_output"


class IdempotencyStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"


class TicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ticket_id: str = Field(min_length=1, max_length=128)
    subject: str = Field(default="", max_length=500)
    body: str = Field(min_length=1, max_length=16_000)
    customer_id: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    order_id: str | None = Field(default=None, max_length=128)
    language_hint: str | None = Field(default=None, min_length=2, max_length=16)

    @model_validator(mode="after")
    def validate_content_not_blank(self) -> TicketIn:
        if not self.subject and not self.body.strip():
            raise ValueError("Ticket body must not be blank.")
        return self


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: TicketCategory
    priority: TicketPriority
    confidence: float = Field(ge=0.0, le=1.0)
    order_id: str | None = Field(default=None, max_length=128)
    language: str = Field(default="en", min_length=2, max_length=16)
    needs_order_lookup: bool = False
    needs_human_review: bool = False
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    source: ClassificationSource
    fallback_reason: FallbackReason | None = None
    prompt_version: str = Field(min_length=1, max_length=64)
    model_version: str = Field(min_length=1, max_length=64)
    schema_version: str = Field(min_length=1, max_length=32)
    policy_version: str = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def enforce_fallback_invariants(self) -> Classification:
        if self.source == ClassificationSource.FALLBACK:
            if self.fallback_reason is None:
                raise ValueError("fallback_reason is required when source is 'fallback'.")
            if self.category != TicketCategory.OTHER:
                raise ValueError("Fallback classifications must use category='other'.")
            if not self.needs_human_review:
                raise ValueError("Fallback classifications must set needs_human_review=True.")
        elif self.fallback_reason is not None:
            raise ValueError("fallback_reason must be null unless source is 'fallback'.")
        return self


class LLMClassificationToolInput(BaseModel):
    """Strict schema passed to Anthropic forced tool_choice and validated before policy."""

    model_config = ConfigDict(extra="forbid")

    category: TicketCategory
    priority: TicketPriority
    confidence: float = Field(ge=0.0, le=1.0)
    order_id: str | None = Field(default=None, max_length=128)
    language: str = Field(default="en", min_length=2, max_length=16)
    needs_order_lookup: bool = False
    assumptions: list[str] = Field(default_factory=list, max_length=20)


class IdempotencyErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["idempotency_key_payload_mismatch", "idempotency_in_progress"]
    message: str
    retry_after_seconds: int | None = Field(default=None, ge=1)


def build_fallback_classification(
    *,
    fallback_reason: FallbackReason,
    prompt_version: str,
    model_version: str,
    schema_version: str,
    policy_version: str,
    language: str = "en",
    order_id: str | None = None,
    assumptions: list[str] | None = None,
) -> Classification:
    """Construct a fail-safe fallback result (never cached, never marked completed)."""
    reasons = list(assumptions) if assumptions else []
    reasons.append(f"fail_safe_fallback:{fallback_reason.value}")
    return Classification(
        category=TicketCategory.OTHER,
        priority=TicketPriority.NORMAL,
        confidence=0.0,
        order_id=order_id,
        language=language,
        needs_order_lookup=bool(order_id),
        needs_human_review=True,
        assumptions=reasons[:20],
        source=ClassificationSource.FALLBACK,
        fallback_reason=fallback_reason,
        prompt_version=prompt_version,
        model_version=model_version,
        schema_version=schema_version,
        policy_version=policy_version,
    )
