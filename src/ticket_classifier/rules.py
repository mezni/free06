from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from ticket_classifier.preprocess.pipeline import PreprocessResult
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    TicketCategory,
    TicketIn,
    TicketPriority,
)

# Bump semantic label whenever rule definitions change; hash is computed from active ruleset.
RULESET_NAME = "fast_path_rules_v1"

_CRITICAL_OUTAGE_RE = re.compile(
    r"\b(?:all users|site[- ]?wide|production outage|502 bad gateway|503 service unavailable|checkout (?:is )?down)\b",
    re.IGNORECASE,
)
_REFUND_EXPLICIT_RE = re.compile(
    r"\b(?:issue a refund|refund my (?:order|card|payment)|charged twice|duplicate charge|want my money back)\b",
    re.IGNORECASE,
)
_INVOICE_REQUEST_RE = re.compile(
    r"\b(?:pdf invoice|tax invoice|download (?:my )?invoice|need (?:an? )?invoice)\b",
    re.IGNORECASE,
)
_PASSWORD_RESET_RE = re.compile(
    r"\b(?:password reset|reset my password|locked out of (?:my )?account|forgot (?:my )?password)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RuleDefinition:
    rule_id: str
    category: TicketCategory
    priority: TicketPriority
    confidence: float
    pattern_source: str
    requires_order_id: bool = False
    assumptions: tuple[str, ...] = ()


# Ordered highest-precision first; rules intentionally stay conservative so ambiguous or
# multi-intent tickets fall through to memory/cache/LLM rather than risking accuracy drops.
ACTIVE_RULES: tuple[RuleDefinition, ...] = (
    RuleDefinition(
        rule_id="rule_urgent_outage",
        category=TicketCategory.TECHNICAL,
        priority=TicketPriority.URGENT,
        confidence=0.97,
        pattern_source=_CRITICAL_OUTAGE_RE.pattern,
        requires_order_id=False,
        assumptions=("matched_rule:rule_urgent_outage",),
    ),
    RuleDefinition(
        rule_id="rule_explicit_refund_with_order",
        category=TicketCategory.REFUND,
        priority=TicketPriority.NORMAL,
        confidence=0.95,
        pattern_source=_REFUND_EXPLICIT_RE.pattern,
        requires_order_id=True,
        assumptions=("matched_rule:rule_explicit_refund_with_order",),
    ),
    RuleDefinition(
        rule_id="rule_invoice_request",
        category=TicketCategory.BILLING,
        priority=TicketPriority.NORMAL,
        confidence=0.94,
        pattern_source=_INVOICE_REQUEST_RE.pattern,
        requires_order_id=False,
        assumptions=("matched_rule:rule_invoice_request",),
    ),
    RuleDefinition(
        rule_id="rule_password_reset",
        category=TicketCategory.ACCOUNT,
        priority=TicketPriority.NORMAL,
        confidence=0.94,
        pattern_source=_PASSWORD_RESET_RE.pattern,
        requires_order_id=False,
        assumptions=("matched_rule:rule_password_reset",),
    ),
)

_COMPILED_RULES: tuple[tuple[RuleDefinition, re.Pattern[str]], ...] = tuple(
    (rule, re.compile(rule.pattern_source, re.IGNORECASE)) for rule in ACTIVE_RULES
)


def compute_rules_version(rules: tuple[RuleDefinition, ...] = ACTIVE_RULES) -> str:
    """Deterministic version string combining ruleset name and short SHA-256 of rule definitions."""
    canonical = json.dumps(
        [
            {
                "rule_id": r.rule_id,
                "category": r.category.value,
                "priority": r.priority.value,
                "confidence": r.confidence,
                "pattern_source": r.pattern_source,
                "requires_order_id": r.requires_order_id,
                "assumptions": list(r.assumptions),
            }
            for r in rules
        ],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    short_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"{RULESET_NAME}:{short_hash}"


RULES_VERSION: str = compute_rules_version(ACTIVE_RULES)


@dataclass(frozen=True)
class RuleMatchResult:
    matched: bool
    rule_id: str | None
    rules_version: str
    classification: Classification | None = None


class RulesFastPath:
    """Deterministic fast path evaluated right after preprocessing (skips memory/cache/LLM)."""

    def __init__(
        self,
        rules: tuple[RuleDefinition, ...] = ACTIVE_RULES,
        rules_version: str | None = None,
    ) -> None:
        self._rules = rules
        self._compiled = [(r, re.compile(r.pattern_source, re.IGNORECASE)) for r in rules]
        self._rules_version = rules_version or compute_rules_version(rules)

    @property
    def rules_version(self) -> str:
        return self._rules_version

    def evaluate(
        self,
        ticket: TicketIn,
        preprocessed: PreprocessResult,
        *,
        prompt_version: str,
        model_version: str,
        schema_version: str,
        policy_version: str,
    ) -> RuleMatchResult:
        del ticket
        text = preprocessed.preprocessed_text

        for rule, regex in self._compiled:
            if rule.requires_order_id and not preprocessed.order_id:
                continue
            if regex.search(text):
                # Do not fast-path if ticket mixes multiple conflicting domain cues
                if self._has_ambiguous_cross_domain_cues(text, rule.category):
                    continue

                classification = Classification(
                    category=rule.category,
                    priority=rule.priority,
                    confidence=rule.confidence,
                    order_id=preprocessed.order_id,
                    language=preprocessed.language,
                    needs_order_lookup=bool(preprocessed.order_id)
                    and rule.category in {TicketCategory.REFUND, TicketCategory.SHIPPING},
                    needs_human_review=False,
                    assumptions=list(rule.assumptions),
                    source=ClassificationSource.RULES,
                    fallback_reason=None,
                    prompt_version=prompt_version,
                    model_version=model_version,
                    schema_version=schema_version,
                    policy_version=policy_version,
                )
                return RuleMatchResult(
                    matched=True,
                    rule_id=rule.rule_id,
                    rules_version=self._rules_version,
                    classification=classification,
                )

        return RuleMatchResult(
            matched=False,
            rule_id=None,
            rules_version=self._rules_version,
            classification=None,
        )

    @staticmethod
    def _has_ambiguous_cross_domain_cues(text: str, matched_category: TicketCategory) -> bool:
        """Guard against false fast-paths when multiple distinct domain intents appear."""
        signals = {
            TicketCategory.REFUND: bool(_REFUND_EXPLICIT_RE.search(text)),
            TicketCategory.BILLING: bool(_INVOICE_REQUEST_RE.search(text)),
            TicketCategory.TECHNICAL: bool(_CRITICAL_OUTAGE_RE.search(text)),
            TicketCategory.ACCOUNT: bool(_PASSWORD_RESET_RE.search(text)),
        }
        active_categories = {cat for cat, hit in signals.items() if hit}
        return len(active_categories - {matched_category}) > 0
