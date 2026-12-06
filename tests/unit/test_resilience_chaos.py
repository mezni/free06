from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ticket_classifier.llm.client import AnthropicToolClient
from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.resilience import (
    DeadlineBudget,
    StageBudgets,
    build_fallback_with_provenance,
)
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    FallbackReason,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


class _FailingAnthropicMessages:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def create(self, **kwargs: object) -> object:
        del kwargs
        raise self._exc


def _build_chaos_app(exc_to_raise: Exception) -> FastAPI:
    app = FastAPI()

    @app.post("/classify", response_model=Classification)
    async def classify_endpoint(ticket: TicketIn) -> Classification:
        budget = DeadlineBudget(StageBudgets(total_deadline_ms=1800.0, llm_cap_ms=1200.0))
        prep = preprocess_ticket(ticket)

        client = AnthropicToolClient(
            api_key="sk-ant-test-key",
            model="claude-sonnet-4-5",
            timeout_s=1.2,
        )
        # Inject failing SDK messages endpoint to simulate an LLM outage
        client._client.messages = _FailingAnthropicMessages(exc_to_raise)  # type: ignore[attr-defined]

        llm_res = await asyncio.to_thread(
            client.classify,
            ticket,
            preprocessed_text=prep.preprocessed_text,
            timeout_override_s=budget.llm_timeout_s(),
        )
        reason = llm_res.fallback_reason or FallbackReason.LLM_ERROR
        return build_fallback_with_provenance(
            fallback_reason=reason,
            prompt_version="v1.0.0",
            model_version=client.model,
            schema_version="3.2.0",
            policy_version="pol-v1",
            ticket=ticket,
            detected_language=prep.language,
            order_id=prep.order_id,
            extra_assumptions=[f"budget_elapsed_ms:{budget.elapsed_ms():.1f}"],
        )

    return app


class TestDeadlineAndFallbackProvenance:
    def test_deadline_caps_memory_at_50ms_and_llm_at_1200ms_within_1800ms_total(self) -> None:
        budget = DeadlineBudget(
            StageBudgets(total_deadline_ms=1800.0, memory_cap_ms=50.0, llm_cap_ms=1200.0)
        )
        assert budget.memory_timeout_s() == pytest.approx(0.050, abs=0.005)
        assert budget.llm_timeout_s() == pytest.approx(1.200, abs=0.01)

    def test_fallback_carries_full_provenance_and_safe_defaults(self) -> None:
        ticket = TicketIn(ticket_id="t-fb-1", body="Need help right now", order_id="ORD-77")
        fb = build_fallback_with_provenance(
            fallback_reason=FallbackReason.LLM_TIMEOUT,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1",
            ticket=ticket,
            detected_language="en",
            order_id="ORD-77",
        )
        assert fb.source == ClassificationSource.FALLBACK
        assert fb.fallback_reason == FallbackReason.LLM_TIMEOUT
        assert fb.category == TicketCategory.OTHER
        assert fb.priority == TicketPriority.LOW
        assert fb.confidence == 0.0
        assert fb.needs_human_review is True
        assert fb.order_id == "ORD-77"
        assert fb.prompt_version == "v1.0.0"
        assert fb.model_version == "claude-sonnet-4-5"
        assert fb.schema_version == "3.2.0"
        assert fb.policy_version == "pol-v1"


class TestLLMDownChaos:
    def test_llm_down_returns_200_with_fallback_reason(self) -> None:
        app = _build_chaos_app(ConnectionError("upstream anthropic unreachable"))
        client = TestClient(app)

        resp = client.post(
            "/classify",
            json={
                "ticket_id": "t-chaos-1",
                "subject": "Billing question",
                "body": "Why did my plan renew today?",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "fallback"
        assert body["fallback_reason"] == "llm_error"
        assert body["category"] == "other"
        assert body["needs_human_review"] is True
        assert body["prompt_version"] == "v1.0.0"
        assert body["model_version"] == "claude-sonnet-4-5"
        assert body["schema_version"] == "3.2.0"
        assert body["policy_version"] == "pol-v1"
