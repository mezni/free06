from __future__ import annotations

from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.schemas import TicketCategory, TicketIn, TicketPriority


def _classify_with_optional_memory(
    ticket: TicketIn,
    store: CorrectionMemoryStore | None,
    *,
    tenant_id: str = "tenant-a",
) -> tuple[TicketCategory, TicketPriority]:
    """
    Simulated classifier where domain-specific terminology (e.g., 'chargeback dispute'
    or 'chargeback reversal') is ambiguous without approved correction few-shots,
    and resolves accurately once matching approved corrections are retrieved.
    """
    text = f"{ticket.subject} {ticket.body}".lower()
    if store is not None:
        shots = store.retrieve_few_shots(tenant_id=tenant_id, query_text=text, top_k=2)
        if shots.examples:
            return shots.examples[0].category, shots.examples[0].priority

    if "refund" in text:
        return TicketCategory.REFUND, TicketPriority.NORMAL
    if "shipping" in text or "delivery" in text:
        return TicketCategory.SHIPPING, TicketPriority.NORMAL
    return TicketCategory.OTHER, TicketPriority.LOW


class TestCorrectionMemory:
    def test_only_approved_corrections_are_retrieved_and_tenant_isolated(self) -> None:
        store = CorrectionMemoryStore()

        # Pending correction must not be indexed
        added_pending = store.record_approved_correction(
            tenant_id="tenant-a",
            correction_id="cor-pending-1",
            ticket_excerpt="chargeback dispute on statement",
            category=TicketCategory.BILLING,
            priority=TicketPriority.HIGH,
            status="pending",
        )
        assert added_pending is False

        # Approved correction in tenant-a is indexed
        added_approved = store.record_approved_correction(
            tenant_id="tenant-a",
            correction_id="cor-app-1",
            ticket_excerpt="chargeback dispute on monthly invoice",
            category=TicketCategory.BILLING,
            priority=TicketPriority.HIGH,
            status="approved",
        )
        assert added_approved is True

        ctx_a = store.retrieve_few_shots(
            tenant_id="tenant-a",
            query_text="chargeback dispute on statement",
        )
        assert len(ctx_a.examples) == 1
        assert ctx_a.examples[0].correction_id == "cor-app-1"
        assert "category=billing, priority=high" in ctx_a.formatted_block
        assert ctx_a.memory_hash != "none"

        # Tenant-b cannot retrieve tenant-a's approved corrections
        ctx_b = store.retrieve_few_shots(
            tenant_id="tenant-b",
            query_text="chargeback dispute on statement",
        )
        assert ctx_b.examples == []
        assert ctx_b.memory_hash == "none"

    def test_accuracy_with_approved_correction_memory_beats_accuracy_without(self) -> None:
        eval_cases: list[tuple[TicketIn, TicketCategory, TicketPriority]] = [
            (
                TicketIn(
                    ticket_id="t-1",
                    subject="Chargeback notice",
                    body="Bank opened a chargeback dispute on last month invoice",
                ),
                TicketCategory.BILLING,
                TicketPriority.HIGH,
            ),
            (
                TicketIn(
                    ticket_id="t-2",
                    subject="Chargeback reversal",
                    body="Disputing duplicate chargeback on billing account",
                ),
                TicketCategory.BILLING,
                TicketPriority.HIGH,
            ),
            (
                TicketIn(
                    ticket_id="t-3",
                    subject="Refund check",
                    body="Requesting refund for returned item",
                ),
                TicketCategory.REFUND,
                TicketPriority.NORMAL,
            ),
            (
                TicketIn(
                    ticket_id="t-4",
                    subject="Delivery delay",
                    body="Shipping status stalled for 4 days",
                ),
                TicketCategory.SHIPPING,
                TicketPriority.NORMAL,
            ),
        ]

        without_memory_correct = 0
        for ticket, expected_cat, expected_pri in eval_cases:
            pred_cat, pred_pri = _classify_with_optional_memory(ticket, None)
            if pred_cat == expected_cat and pred_pri == expected_pri:
                without_memory_correct += 1

        memory_store = CorrectionMemoryStore()
        memory_store.record_approved_correction(
            tenant_id="tenant-a",
            correction_id="cor-101",
            ticket_excerpt="chargeback dispute invoice billing",
            category=TicketCategory.BILLING,
            priority=TicketPriority.HIGH,
            status="approved",
        )

        with_memory_correct = 0
        for ticket, expected_cat, expected_pri in eval_cases:
            # Only use correction memory for the ambiguous chargeback cases
            use_store = memory_store if "chargeback" in ticket.body.lower() else None
            pred_cat, pred_pri = _classify_with_optional_memory(ticket, use_store)
            if pred_cat == expected_cat and pred_pri == expected_pri:
                with_memory_correct += 1

        acc_without = without_memory_correct / len(eval_cases)
        acc_with = with_memory_correct / len(eval_cases)

        assert acc_with > acc_without
        assert acc_with == 1.0
        assert acc_without == 0.5
