from __future__ import annotations

from ticket_classifier.rollout import ShadowCanaryRolloutController
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


def _fake_runner(ticket: TicketIn, version: str) -> Classification:
    cat = TicketCategory.BILLING if version != "v2.0.0-shadow" else TicketCategory.REFUND
    return Classification(
        category=cat,
        priority=TicketPriority.NORMAL,
        confidence=0.9,
        order_id=ticket.order_id,
        language="en",
        needs_order_lookup=False,
        needs_human_review=False,
        assumptions=[],
        source=ClassificationSource.LLM,
        fallback_reason=None,
        prompt_version=version,
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version="pol-v1:1234",
    )


class TestShadowAndCanaryRollout:
    def test_shadow_mode_records_comparison_without_changing_primary_response(self) -> None:
        ctrl = ShadowCanaryRolloutController(
            active_version="v1.0.0",
            shadow_version="v2.0.0-shadow",
            shadow_enabled=True,
        )
        ticket = TicketIn(ticket_id="t-sh-1", body="Invoice question")
        res = ctrl.execute(tenant_id="tenant-a", ticket=ticket, runner=_fake_runner)

        assert res.served_version == "v1.0.0"
        assert res.is_canary is False
        assert res.classification.category == TicketCategory.BILLING
        assert res.shadow_record is not None
        assert res.shadow_record.agreed is False
        assert res.shadow_record.shadow_category == "refund"
        assert ctrl.shadow_summary()["agreement_rate"] == 0.0

    def test_canary_weight_promotion_and_rollback_without_deploy(self) -> None:
        ctrl = ShadowCanaryRolloutController(active_version="v1.0.0")
        ctrl.configure_canary(canary_version="v1.1.0-canary", canary_weight=0.5, actor_id="ops-1")

        seen_versions: set[str] = set()
        for idx in range(40):
            t = TicketIn(ticket_id=f"t-can-{idx}", body="Check status")
            r = ctrl.execute(tenant_id="tenant-a", ticket=t, runner=_fake_runner)
            seen_versions.add(r.served_version)

        assert "v1.0.0" in seen_versions
        assert "v1.1.0-canary" in seen_versions

        # Promote canary to active without a deploy
        promoted = ctrl.promote_canary_or_version(actor_id="ops-1")
        assert promoted.active_version == "v1.1.0-canary"
        assert promoted.previous_version == "v1.0.0"
        assert promoted.canary_version is None
        assert promoted.canary_weight == 0.0

        # Roll back to previous version without a deploy
        rolled_back = ctrl.rollback_without_deploy(actor_id="ops-1")
        assert rolled_back.active_version == "v1.0.0"
        assert rolled_back.previous_version == "v1.1.0-canary"
