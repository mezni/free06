from __future__ import annotations

import json
from dataclasses import dataclass

from ticket_classifier.apps.user_app import (
    UserAppState,
    compute_submission_fingerprint,
    record_ticket_feedback,
    submit_ticket_once,
)
from ticket_classifier.client_sdk import (
    ClassifySubmissionRequest,
    ClassifyResultEnvelope,
    TicketClassifierAPIClient,
)
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


@dataclass
class _FakeClassifyClient:
    calls: int = 0
    seen_keys: list[str | None] = None

    def __post_init__(self) -> None:
        if self.seen_keys is None:
            self.seen_keys = []

    def classify_ticket(self, req: ClassifySubmissionRequest) -> ClassifyResultEnvelope:
        self.calls += 1
        self.seen_keys.append(req.idempotency_key)
        cls = Classification(
            category=TicketCategory.SHIPPING,
            priority=TicketPriority.NORMAL,
            confidence=0.91,
            order_id=req.ticket.order_id,
            language="en",
            needs_order_lookup=bool(req.ticket.order_id),
            needs_human_review=False,
            assumptions=[],
            source=ClassificationSource.LLM,
            fallback_reason=None,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1:test",
        )
        return ClassifyResultEnvelope(
            classification=cls,
            replayed=self.calls > 1,
            idempotency_key=req.idempotency_key,
        )


class TestUserAppRerunGuardAndFeedback:
    def test_rerun_with_same_submission_does_not_duplicate_api_call(self) -> None:
        fake_client = _FakeClassifyClient()
        sdk_client = TicketClassifierAPIClient(base_url="http://localhost:8000")
        sdk_client.classify_ticket = fake_client.classify_ticket  # type: ignore[method-assign]

        state = UserAppState()
        ticket = TicketIn(
            ticket_id="t-user-1",
            subject="Delayed parcel",
            body="Where is my package?",
            order_id="ORD-500",
        )

        first = submit_ticket_once(
            client=sdk_client,
            state=state,
            tenant_id="tenant-a",
            customer_id="cust-1",
            ticket=ticket,
        )
        second_on_rerun = submit_ticket_once(
            client=sdk_client,
            state=state,
            tenant_id="tenant-a",
            customer_id="cust-1",
            ticket=ticket,
        )

        assert first is not None
        assert second_on_rerun is not None
        assert fake_client.calls == 1
        assert len(state.history) == 1
        assert state.history[0].ticket.ticket_id == "t-user-1"

    def test_distinct_ticket_submits_and_records_feedback_in_history(self) -> None:
        fake_client = _FakeClassifyClient()
        sdk_client = TicketClassifierAPIClient(base_url="http://localhost:8000")
        sdk_client.classify_ticket = fake_client.classify_ticket  # type: ignore[method-assign]

        state = UserAppState()
        t1 = TicketIn(ticket_id="t-10", body="First issue")
        t2 = TicketIn(ticket_id="t-11", body="Second issue")

        submit_ticket_once(
            client=sdk_client, state=state, tenant_id="tenant-a", customer_id=None, ticket=t1
        )
        submit_ticket_once(
            client=sdk_client, state=state, tenant_id="tenant-a", customer_id=None, ticket=t2
        )

        assert fake_client.calls == 2
        assert [item.ticket.ticket_id for item in state.history] == ["t-11", "t-10"]

        ok = record_ticket_feedback(
            state=state,
            ticket_id="t-11",
            helpful=False,
            comment="Should be billing",
        )
        assert ok is True
        assert state.history[0].feedback_submitted is True
        assert state.history[0].feedback_helpful is False
        assert state.history[0].feedback_comment == "Should be billing"
        assert compute_submission_fingerprint("tenant-a", t1) != compute_submission_fingerprint(
            "tenant-a", t2
        )
        assert json.loads(t1.model_dump_json())["ticket_id"] == "t-10"
