from __future__ import annotations

from typing import Any

import pytest

from ticket_classifier.apps.admin_monitoring_app import (
    build_monitoring_view_data,
    render_admin_monitoring_app,
)
from ticket_classifier.observability import (
    AlertThresholds,
    ObservabilityCollector,
    RequestTelemetry,
)


class _FakeStreamlitUI:
    def __init__(self) -> None:
        self.session_state: dict[str, Any] = {}
        self.metrics: list[tuple[str, Any]] = []
        self.bar_charts: list[Any] = []
        self.line_charts: list[Any] = []
        self.warnings: list[str] = []
        self.successes: list[str] = []
        self.errors: list[str] = []
        self.markdowns: list[str] = []

    def title(self, body: str) -> None:
        del body

    def caption(self, body: str) -> None:
        del body

    def subheader(self, body: str) -> None:
        del body

    def markdown(self, body: str) -> None:
        self.markdowns.append(body)

    def divider(self) -> None:
        return None

    def info(self, body: str) -> None:
        del body

    def warning(self, body: str) -> None:
        self.warnings.append(body)

    def error(self, body: str) -> None:
        self.errors.append(body)

    def success(self, body: str) -> None:
        self.successes.append(body)

    def metric(self, label: str, value: Any, delta: Any = None) -> None:
        del delta
        self.metrics.append((label, value))

    def selectbox(
        self,
        label: str,
        options: list[str] | list[int],
        index: int = 0,
        key: str | None = None,
    ) -> Any:
        del label, key
        return options[index]

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str:
        del label, key
        return value

    def columns(self, spec: int | list[int]) -> list[Any]:
        count = spec if isinstance(spec, int) else len(spec)
        return [self for _ in range(count)]

    def bar_chart(self, data: Any) -> None:
        self.bar_charts.append(data)

    def line_chart(self, data: Any) -> None:
        self.line_charts.append(data)


class TestAdminMonitoringPage:
    def test_view_data_and_charts_match_metrics_and_what_broke_endpoints(self) -> None:
        obs = ObservabilityCollector(thresholds=AlertThresholds(max_fallback_rate=0.05))
        obs.record(
            RequestTelemetry(
                tenant_id="tenant-a",
                ticket_id="t-1",
                category="other",
                source="fallback",
                fallback_reason="llm_timeout",
                needs_human_review=True,
                prompt_version="v1.0.0",
                model_version="claude-sonnet-4-5",
                input_tokens=400,
                output_tokens=100,
                stage_latencies_ms={"preprocess": 3.5, "llm": 1202.0, "policy": 1.2},
                total_latency_ms=1206.7,
                error_detail="timeout",
            )
        )

        metrics_payload = obs.summarize(tenant_id="tenant-a", window_minutes=60)
        what_broke_payload = obs.what_broke(tenant_id="tenant-a", window_minutes=60)

        view = build_monitoring_view_data(
            metrics_payload=metrics_payload,
            what_broke_payload=what_broke_payload,
        )
        assert view.request_count == metrics_payload["request_count"]
        assert view.total_tokens == metrics_payload["tokens"]["total"]
        assert view.cost_usd == pytest.approx(metrics_payload["cost_usd"])
        assert view.fallback_rate == pytest.approx(metrics_payload["fallback_rate"])
        assert view.p95_latency_ms == pytest.approx(metrics_payload["latency_ms"]["p95"])
        assert view.stage_p95_series == metrics_payload["latency_ms"]["by_stage_p95"]
        assert view.category_share_series == metrics_payload["category_distribution"]
        assert view.drift_delta_series == metrics_payload["drift"]["by_category"]
        assert view.top_cause == "llm_timeout"
        assert view.slowest_stage_p95 == "llm"

        fake_ui = _FakeStreamlitUI()
        rendered = render_admin_monitoring_app(
            fake_ui,
            metrics_override=metrics_payload,
            what_broke_override=what_broke_payload,
        )
        assert rendered is not None
        assert metrics_payload["latency_ms"]["by_stage_p95"] in fake_ui.bar_charts
        assert metrics_payload["category_distribution"] in fake_ui.bar_charts
        assert metrics_payload["drift"]["by_category"] in fake_ui.line_charts
        assert len(fake_ui.warnings) >= 1
