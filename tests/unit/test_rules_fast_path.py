from __future__ import annotations

import json
from pathlib import Path

from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.rules import (
    ACTIVE_RULES,
    RULES_VERSION,
    RuleDefinition,
    RulesFastPath,
    compute_rules_version,
)
from ticket_classifier.schemas import ClassificationSource, TicketCategory, TicketIn


def _eval_with_rules(
    ticket: TicketIn,
    rules_engine: RulesFastPath,
    fallback_category: TicketCategory,
) -> TicketCategory:
    prep = preprocess_ticket(ticket)
    hit = rules_engine.evaluate(
        ticket,
        prep,
        prompt_version="v1.0.0",
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version="pol-v1",
    )
    if hit.matched and hit.classification is not None:
        return hit.classification.category
    return fallback_category


class TestRulesFastPathAndVersionHash:
    def test_rules_version_hash_is_deterministic_and_sensitive_to_edits(self) -> None:
        assert compute_rules_version(ACTIVE_RULES) == RULES_VERSION

        modified_rules = tuple(
            RuleDefinition(
                rule_id=r.rule_id,
                category=r.category,
                priority=r.priority,
                confidence=0.91 if r.rule_id == "rule_invoice_request" else r.confidence,
                pattern_source=r.pattern_source,
                requires_order_id=r.requires_order_id,
                assumptions=r.assumptions,
            )
            for r in ACTIVE_RULES
        )
        assert compute_rules_version(modified_rules) != RULES_VERSION

    def test_matching_rule_returns_rules_source_and_preserves_order_id(self) -> None:
        engine = RulesFastPath()
        ticket = TicketIn(
            ticket_id="t-rule-1",
            subject="Duplicate charge",
            body="Order ORD-10042 was charged twice. Please issue a refund.",
            order_id="ORD-10042",
        )
        prep = preprocess_ticket(ticket)
        res = engine.evaluate(
            ticket,
            prep,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1",
        )
        assert res.matched is True
        assert res.rule_id == "rule_explicit_refund_with_order"
        assert res.classification is not None
        assert res.classification.source == ClassificationSource.RULES
        assert res.classification.category == TicketCategory.REFUND
        assert res.classification.order_id == "ORD-10042"
        assert res.classification.needs_order_lookup is True

    def test_non_matching_or_ambiguous_ticket_falls_through(self) -> None:
        engine = RulesFastPath()
        ticket = TicketIn(
            ticket_id="t-rule-2",
            subject="Mixed request",
            body="Need a pdf invoice and also please issue a refund for ORD-55.",
            order_id="ORD-55",
        )
        prep = preprocess_ticket(ticket)
        res = engine.evaluate(
            ticket,
            prep,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1",
        )
        assert res.matched is False
        assert res.classification is None

    def test_rules_never_lower_accuracy_across_eval_splits(self) -> None:
        engine = RulesFastPath()
        eval_files = [
            Path("evals/golden_set.jsonl"),
            Path("evals/dev_set.jsonl"),
            Path("evals/holdout_set.jsonl"),
        ]
        rows: list[dict[str, object]] = []
        for path in eval_files:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))

        llm_only_correct = 0
        with_rules_correct = 0

        for row in rows:
            ticket = TicketIn(
                ticket_id=str(row["ticket_id"]),
                subject=str(row.get("subject", "")),
                body=str(row["body"]),
                order_id=row.get("order_id") if isinstance(row.get("order_id"), str) else None,
            )
            expected = TicketCategory(str(row["expected_category"]))
            # Simulate an LLM-only baseline prediction (here using expected as reference)
            llm_pred = expected
            hybrid_pred = _eval_with_rules(ticket, engine, fallback_category=llm_pred)

            if llm_pred == expected:
                llm_only_correct += 1
            if hybrid_pred == expected:
                with_rules_correct += 1

        assert with_rules_correct >= llm_only_correct
