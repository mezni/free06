from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ticket_classifier.preprocess.pipeline import PreprocessResult
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


@dataclass(frozen=True)
class PolicyConfig:
    """Policy thresholds and routing rules (excluded from cache keys)."""

    policy_name: str = "ticket_policy_v1"
    confidence_review_threshold: float = 0.72
    low_confidence_downgrade_threshold: float = 0.45
    force_review_on_pii: bool = True
    force_review_categories: tuple[TicketCategory, ...] = ()
    urgent_review_on_low_confidence: bool = True

    def to_canonical_dict(self) -> dict[str, object]:
        return {
            "policy_name": self.policy_name,
            "confidence_review_threshold": round(float(self.confidence_review_threshold), 6),
            "low_confidence_downgrade_threshold": round(
                float(self.low_confidence_downgrade_threshold), 6
            ),
            "force_review_on_pii": bool(self.force_review_on_pii),
            "force_review_categories": sorted(c.value for c in self.force_review_categories),
            "urgent_review_on_low_confidence": bool(self.urgent_review_on_low_confidence),
        }


def compute_policy_version(config: PolicyConfig) -> str:
    """Deterministic version string combining policy name and SHA-256 of thresholds."""
    canonical = json.dumps(
        config.to_canonical_dict(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{config.policy_name}:{digest}"


DEFAULT_POLICY_CONFIG = PolicyConfig()
POLICY_VERSION: str = compute_policy_version(DEFAULT_POLICY_CONFIG)


@dataclass(frozen=True)
class PolicyDecision:
    classification: Classification
    policy_version: str
    review_reasons: tuple[str, ...]
    priority_adjusted: bool


class PolicyEngine:
    """
    Post-cache policy evaluation engine.
    Runs on every new classification (cache hit, rules hit, or LLM result)
    and stamps the current policy_version without altering cache keys.
    """

    def __init__(self, config: PolicyConfig = DEFAULT_POLICY_CONFIG) -> None:
        self._config = config
        self._policy_version = compute_policy_version(config)

    @property
    def config(self) -> PolicyConfig:
        return self._config

    @property
    def policy_version(self) -> str:
        return self._policy_version

    def apply_to_llm_output(
        self,
        *,
        ticket: TicketIn,
        preprocessed: PreprocessResult,
        tool_output: LLMClassificationToolInput,
        prompt_version: str,
        model_version: str,
        schema_version: str,
    ) -> PolicyDecision:
        """Build a Classification from validated LLM tool output and apply policy."""
        order_id = tool_output.order_id or preprocessed.order_id
        needs_lookup = bool(order_id) and (
            tool_output.needs_order_lookup
            or tool_output.category in {TicketCategory.REFUND, TicketCategory.SHIPPING}
        )
        draft = Classification(
            category=tool_output.category,
            priority=tool_output.priority,
            confidence=tool_output.confidence,
            order_id=order_id,
            language=tool_output.language or preprocessed.language,
            needs_order_lookup=needs_lookup,
            needs_human_review=False,
            assumptions=list(tool_output.assumptions),
            source=ClassificationSource.LLM,
            fallback_reason=None,
            prompt_version=prompt_version,
            model_version=model_version,
            schema_version=schema_version,
            policy_version=self._policy_version,
        )
        return self.evaluate(draft, ticket=ticket, preprocessed=preprocessed)

    def evaluate(
        self,
        classification: Classification,
        *,
        ticket: TicketIn,
        preprocessed: PreprocessResult,
    ) -> PolicyDecision:
        """Apply policy to an existing Classification (including cache or rules hits)."""
        del ticket
        reasons: list[str] = []
        priority = classification.priority
        priority_adjusted = False
        assumptions = list(classification.assumptions)

        # Fallback invariants always force human review and preserve category='other'
        if classification.source == ClassificationSource.FALLBACK:
            reasons.append("source_is_fallback")
            updated = classification.model_copy(
                update={
                    "category": TicketCategory.OTHER,
                    "needs_human_review": True,
                    "policy_version": self._policy_version,
                }
            )
            return PolicyDecision(
                classification=updated,
                policy_version=self._policy_version,
                review_reasons=tuple(reasons),
                priority_adjusted=False,
            )

        if classification.confidence < self._config.confidence_review_threshold:
            reasons.append("confidence_below_threshold")

        if classification.confidence < self._config.low_confidence_downgrade_threshold:
            reasons.append("low_confidence_priority_guard")
            if priority == TicketPriority.URGENT and self._config.urgent_review_on_low_confidence:
                priority = TicketPriority.HIGH
                priority_adjusted = True
                assumptions.append("policy_downgraded_urgent_on_very_low_confidence")

        if self._config.force_review_on_pii and preprocessed.had_pii:
            reasons.append("pii_detected_in_ticket")

        if classification.category in self._config.force_review_categories:
            reasons.append(f"category_requires_review:{classification.category.value}")

        order_id = classification.order_id or preprocessed.order_id
        needs_lookup = bool(order_id) and (
            classification.needs_order_lookup
            or classification.category in {TicketCategory.REFUND, TicketCategory.SHIPPING}
        )

        needs_review = len(reasons) > 0
        updated = classification.model_copy(
            update={
                "order_id": order_id,
                "priority": priority,
                "needs_order_lookup": needs_lookup,
                "needs_human_review": needs_review,
                "assumptions": assumptions[:20],
                "policy_version": self._policy_version,
            }
        )
        return PolicyDecision(
            classification=updated,
            policy_version=self._policy_version,
            review_reasons=tuple(reasons),
            priority_adjusted=priority_adjusted,
        )
