from __future__ import annotations

from ticket_classifier.policy import (
    DEFAULT_POLICY_CONFIG,
    POLICY_VERSION,
    PolicyConfig,
    PolicyEngine,
    compute_policy_version,
)
from ticket_classifier.preprocess.pipeline import PreprocessResult
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    FallbackReason,
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
    build_fallback_classification,
)


def _prep(*, had_pii: bool = False, order_id: str | None = None) -> PreprocessResult:
    return PreprocessResult(
        preprocessed_text="sample ticket body",
        order_id=order_id,
        order_ids=[order_id] if order_id else [],
        language="en",
        had_pii=had_pii,
        redaction_counts={"card": 1 if had_pii else 0, "email": 0, "ssn": 0, "phone": 0},
    )


def _sample_classification(
    *,
    source: ClassificationSource = ClassificationSource.CACHE,
    confidence: float = 0.92,
    policy_version: str = "pol-old-000000",
    needs_human_review: bool = False,
) -> Classification:
    return Classification(
        category=TicketCategory.BILLING,
        priority=TicketPriority.NORMAL,
        confidence=confidence,
        order_id=None,
        language="en",
        needs_order_lookup=False,
        needs_human_review=needs_human_review,
        assumptions=[],
        source=source,
        fallback_reason=None,
        prompt_version="v1.0.0",
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version=policy_version,
    )


class TestPolicyVersionAndPostCacheExecution:
    def test_policy_version_hash_is_deterministic_and_changes_on_threshold_tuning(self) -> None:
        assert compute_policy_version(DEFAULT_POLICY_CONFIG) == POLICY_VERSION

        tuned = PolicyConfig(confidence_review_threshold=0.80)
        assert compute_policy_version(tuned) != POLICY_VERSION

    def test_policy_runs_on_cache_hit_and_updates_policy_version_and_review_flag(self) -> None:
        engine = PolicyEngine(PolicyConfig(confidence_review_threshold=0.75))
        ticket = TicketIn(ticket_id="t-pol-1", body="Question about my statement.")
        cached_item = _sample_classification(
            source=ClassificationSource.CACHE,
            confidence=0.68,
            policy_version="pol-old-111111",
            needs_human_review=False,
        )

        decision = engine.evaluate(cached_item, ticket=ticket, preprocessed=_prep(had_pii=False))
        assert decision.classification.source == ClassificationSource.CACHE
        assert decision.classification.policy_version == engine.policy_version
        assert decision.classification.policy_version != "pol-old-111111"
        assert decision.classification.needs_human_review is True
        assert "confidence_below_threshold" in decision.review_reasons

    def test_policy_runs_on_fresh_llm_tool_output(self) -> None:
        engine = PolicyEngine(PolicyConfig(force_review_on_pii=True))
        ticket = TicketIn(ticket_id="t-pol-2", body="My card [REDACTED_CARD] was charged.")
        tool_out = LLMClassificationToolInput(
            category=TicketCategory.BILLING,
            priority=TicketPriority.URGENT,
            confidence=0.95,
            order_id=None,
            language="en",
            needs_order_lookup=False,
            assumptions=[],
        )

        decision = engine.apply_to_llm_output(
            ticket=ticket,
            preprocessed=_prep(had_pii=True),
            tool_output=tool_out,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
        )
        assert decision.classification.source == ClassificationSource.LLM
        assert decision.classification.policy_version == engine.policy_version
        assert decision.classification.needs_human_review is True
        assert "pii_detected_in_ticket" in decision.review_reasons

    def test_fallback_always_retains_other_category_and_human_review(self) -> None:
        engine = PolicyEngine(PolicyConfig(confidence_review_threshold=0.1))
        ticket = TicketIn(ticket_id="t-pol-3", body="Timeout fallback test")
        fb = build_fallback_classification(
            fallback_reason=FallbackReason.LLM_TIMEOUT,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-old-999999",
        )

        decision = engine.evaluate(fb, ticket=ticket, preprocessed=_prep())
        assert decision.classification.category == TicketCategory.OTHER
        assert decision.classification.needs_human_review is True
        assert decision.classification.policy_version == engine.policy_version
