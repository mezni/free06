from __future__ import annotations

import time
from dataclasses import dataclass

from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    FallbackReason,
    TicketCategory,
    TicketIn,
    TicketPriority,
    build_fallback_classification,
)


@dataclass(frozen=True)
class StageBudgets:
    """Millisecond latency budgets for AI Ticket Classifier v3.2."""

    total_deadline_ms: float = 1800.0
    preprocess_ms: float = 50.0
    rules_ms: float = 25.0
    memory_cap_ms: float = 50.0
    cache_ms: float = 30.0
    llm_cap_ms: float = 1200.0
    policy_ms: float = 25.0
    persist_ms: float = 150.0


class DeadlineBudget:
    """Tracks wall-clock elapsed time against the request deadline and computes stage timeouts."""

    def __init__(
        self,
        budgets: StageBudgets = StageBudgets(),
        *,
        started_monotonic_s: float | None = None,
    ) -> None:
        self._budgets = budgets
        self._started_s = (
            started_monotonic_s if started_monotonic_s is not None else time.monotonic()
        )
        self._deadline_s = self._started_s + (budgets.total_deadline_ms / 1000.0)

    @property
    def budgets(self) -> StageBudgets:
        return self._budgets

    def elapsed_ms(self) -> float:
        return max(0.0, (time.monotonic() - self._started_s) * 1000.0)

    def remaining_s(self) -> float:
        return max(0.0, self._deadline_s - time.monotonic())

    def remaining_ms(self) -> float:
        return self.remaining_s() * 1000.0

    def is_expired(self) -> bool:
        return time.monotonic() >= self._deadline_s

    def stage_timeout_s(self, stage_cap_ms: float) -> float:
        """Return remaining timeout in seconds bounded by both stage_cap_ms and total deadline."""
        capped_ms = min(max(0.0, stage_cap_ms), self.remaining_ms())
        return capped_ms / 1000.0

    def memory_timeout_s(self) -> float:
        return self.stage_timeout_s(self._budgets.memory_cap_ms)

    def llm_timeout_s(self) -> float:
        return self.stage_timeout_s(self._budgets.llm_cap_ms)


def build_fallback_with_provenance(
    *,
    fallback_reason: FallbackReason,
    prompt_version: str,
    model_version: str,
    schema_version: str,
    policy_version: str,
    ticket: TicketIn | None = None,
    detected_language: str | None = None,
    order_id: str | None = None,
    extra_assumptions: list[str] | tuple[str, ...] = (),
) -> Classification:
    """
    Construct a safe fallback Classification with full version provenance,
    category='other', priority='low', confidence=0.0, and needs_human_review=True.
    """
    base = build_fallback_classification(
        fallback_reason=fallback_reason,
        prompt_version=prompt_version,
        model_version=model_version,
        schema_version=schema_version,
        policy_version=policy_version,
    )
    resolved_order_id = order_id if order_id is not None else (ticket.order_id if ticket else None)
    resolved_lang = detected_language or (
        ticket.language_hint.strip().lower().split("-")[0]
        if ticket and ticket.language_hint
        else "en"
    )
    merged_assumptions = list(dict.fromkeys([*base.assumptions, *extra_assumptions]))[:20]

    return base.model_copy(
        update={
            "category": TicketCategory.OTHER,
            "priority": TicketPriority.LOW,
            "confidence": 0.0,
            "order_id": resolved_order_id,
            "language": resolved_lang[:8] if resolved_lang else "en",
            "needs_order_lookup": False,
            "needs_human_review": True,
            "source": ClassificationSource.FALLBACK,
            "fallback_reason": fallback_reason,
            "assumptions": merged_assumptions,
            "prompt_version": prompt_version,
            "model_version": model_version,
            "schema_version": schema_version,
            "policy_version": policy_version,
        }
    )
