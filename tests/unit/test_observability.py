from __future__ import annotations

import pytest

from ticket_classifier.observability import (
    AlertThresholds,
    ObservabilityCollector,
    RequestTelemetry,
    estimate_cost_usd,
)


class TestObservabilityMetricsAndWhatBroke:
    def test_tokens_cost_and_stage_latency_aggregation(self) -> None:
        obs = ObservabilityCollector()
        cost = estimate_cost_usd(model="claude-sonnet-4-5", input_tokens=1000, output_tokens=500)
        assert cost == pytest.approx(0.0105)

        obs.record(
            RequestTelemetry(
                tenant_id="tenant-a",
                ticket_id="t-1",
                category="billing",
                source="llm",
                fallback_reason=None,
                needs_human_review=False,
                prompt_version="v1.0.0",
                model_version="claude-sonnet-4-5",
                input_tokens=1000,
                output_tokens=500,
                stage_latencies_ms={"preprocess": 4.0, "llm": 420.0, "policy": 2.0},
                total_latency_ms=426.0,
            )
        )
        summary = obs.summarize(tenant_id="tenant-a", window_minutes=60)
        assert summary["request_count"] == 1
        assert summary["tokens"]["total"] == 1500
        assert summary["cost_usd"] == pytest.approx(0.0105)
        assert summary["latency_ms"]["by_stage_p95"]["llm"] == 420.0

    def test_what_broke_identifies_top_fallback_reason_and_slowest_stage(self) -> None:
        obs = ObservabilityCollector(thresholds=AlertThresholds(max_fallback_rate=0.05))
        for idx in range(3):
            obs.record(
                RequestTelemetry(
                    tenant_id="tenant-a",
                    ticket_id=f"t-err-{idx}",
                    category="other",
                    source="fallback",
                    fallback_reason="llm_timeout",
                    needs_human_review=True,
                    prompt_version="v1.1.0-canary",
                    model_version="claude-sonnet-4-5",
                    stage_latencies_ms={"preprocess": 5.0, "llm": 1205.0, "policy": 1.5},
                    total_latency_ms=1211.5,
                    error_detail="APITimeoutError: 1200ms deadline exceeded",
                )
            )

        diag = obs.what_broke(tenant_id="tenant-a", window_minutes=60)
        assert diag["status"] == "degraded"
        assert diag["top_cause"] == "llm_timeout"
        assert diag["slowest_stage_p95"] == "llm"
        assert diag["fallback_reasons"]["llm_timeout"] == 3
        assert diag["failing_prompt_versions"]["v1.1.0-canary"] == 3
        assert any("HIGH_FALLBACK_RATE" in alert for alert in diag["alerts"])
