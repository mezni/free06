from __future__ import annotations

import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any


@dataclass(frozen=True)
class ModelPricing:
    """USD cost per 1,000 tokens (input and output)."""

    input_per_1k: float
    output_per_1k: float


DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    "claude-sonnet-4-5": ModelPricing(input_per_1k=0.003, output_per_1k=0.015),
    "claude-haiku-4-5": ModelPricing(input_per_1k=0.0008, output_per_1k=0.004),
    "mock-claude-sonnet": ModelPricing(input_per_1k=0.0, output_per_1k=0.0),
}


def estimate_cost_usd(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    pricing_table: dict[str, ModelPricing] | None = None,
) -> float:
    """Compute deterministic USD cost from token counts and model pricing."""
    table = pricing_table if pricing_table is not None else DEFAULT_MODEL_PRICING
    pricing = table.get(model) or ModelPricing(input_per_1k=0.003, output_per_1k=0.015)
    in_cost = (max(0, int(input_tokens)) / 1000.0) * pricing.input_per_1k
    out_cost = (max(0, int(output_tokens)) / 1000.0) * pricing.output_per_1k
    return round(in_cost + out_cost, 8)


@dataclass
class RequestTelemetry:
    """Structured telemetry record for a single /classify execution."""

    tenant_id: str
    ticket_id: str
    category: str
    source: str
    fallback_reason: str | None
    needs_human_review: bool
    prompt_version: str
    model_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    stage_latencies_ms: dict[str, float] = field(default_factory=dict)
    total_latency_ms: float = 0.0
    error_detail: str | None = None
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class StageTimer:
    """Context manager recording elapsed milliseconds into a stage latency map."""

    def __init__(self, target_map: dict[str, float], stage_name: str) -> None:
        self._target_map = target_map
        self._stage_name = stage_name
        self._start = 0.0

    def __enter__(self) -> StageTimer:
        self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        del exc_type, exc_val, exc_tb
        elapsed_ms = max(0.0, (time.perf_counter() - self._start) * 1000.0)
        self._target_map[self._stage_name] = round(elapsed_ms, 3)


@dataclass(frozen=True)
class AlertThresholds:
    max_fallback_rate: float = 0.05
    max_human_review_rate: float = 0.35
    max_category_drift_delta: float = 0.20
    max_p95_total_latency_ms: float = 1800.0


class ObservabilityCollector:
    """
    Thread-safe telemetry store for stage latencies, tokens, cost, fallback/review/drift
    rates, alerts, and the 'what broke?' diagnostic query.
    """

    def __init__(
        self,
        *,
        max_events: int = 5000,
        baseline_category_share: dict[str, float] | None = None,
        thresholds: AlertThresholds = AlertThresholds(),
        pricing_table: dict[str, ModelPricing] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._events: deque[RequestTelemetry] = deque(maxlen=max_events)
        self._thresholds = thresholds
        self._pricing_table = pricing_table or DEFAULT_MODEL_PRICING
        self._baseline_share = baseline_category_share or {
            "refund": 0.16,
            "shipping": 0.22,
            "billing": 0.20,
            "technical": 0.18,
            "account": 0.14,
            "other": 0.10,
        }

    def record(self, event: RequestTelemetry) -> RequestTelemetry:
        computed_cost = (
            event.cost_usd
            if event.cost_usd > 0.0 or (event.input_tokens == 0 and event.output_tokens == 0)
            else estimate_cost_usd(
                model=event.model_version,
                input_tokens=event.input_tokens,
                output_tokens=event.output_tokens,
                pricing_table=self._pricing_table,
            )
        )
        total_ms = (
            event.total_latency_ms
            if event.total_latency_ms > 0.0
            else round(sum(event.stage_latencies_ms.values()), 3)
        )
        normalized = RequestTelemetry(
            tenant_id=event.tenant_id,
            ticket_id=event.ticket_id,
            category=event.category,
            source=event.source,
            fallback_reason=event.fallback_reason,
            needs_human_review=event.needs_human_review,
            prompt_version=event.prompt_version,
            model_version=event.model_version,
            input_tokens=event.input_tokens,
            output_tokens=event.output_tokens,
            cost_usd=computed_cost,
            stage_latencies_ms=dict(event.stage_latencies_ms),
            total_latency_ms=total_ms,
            error_detail=event.error_detail,
            recorded_at=event.recorded_at,
        )
        with self._lock:
            self._events.append(normalized)
        return normalized

    def _window_events(
        self,
        *,
        tenant_id: str | None = None,
        window_minutes: int = 60,
    ) -> list[RequestTelemetry]:
        cutoff = datetime.now(UTC) - timedelta(minutes=max(1, window_minutes))
        with self._lock:
            snapshot = list(self._events)
        return [
            ev
            for ev in snapshot
            if ev.recorded_at >= cutoff and (tenant_id is None or ev.tenant_id == tenant_id)
        ]

    @staticmethod
    def _percentile(values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
        return round(ordered[idx], 2)

    def summarize(
        self,
        *,
        tenant_id: str | None = None,
        window_minutes: int = 60,
    ) -> dict[str, Any]:
        events = self._window_events(tenant_id=tenant_id, window_minutes=window_minutes)
        total = len(events)

        if total == 0:
            return {
                "tenant_id": tenant_id,
                "window_minutes": window_minutes,
                "request_count": 0,
                "tokens": {"input": 0, "output": 0, "total": 0},
                "cost_usd": 0.0,
                "fallback_rate": 0.0,
                "human_review_rate": 0.0,
                "latency_ms": {"p50": 0.0, "p95": 0.0, "by_stage_p95": {}},
                "category_distribution": {},
                "drift": {"max_abs_delta": 0.0, "by_category": {}},
                "alerts": [],
            }

        input_tokens = sum(e.input_tokens for e in events)
        output_tokens = sum(e.output_tokens for e in events)
        total_cost = round(sum(e.cost_usd for e in events), 6)

        fallbacks = sum(
            1 for e in events if e.source == "fallback" or e.fallback_reason is not None
        )
        reviews = sum(1 for e in events if e.needs_human_review)

        totals_ms = [e.total_latency_ms for e in events]
        all_stages: set[str] = set()
        for e in events:
            all_stages.update(e.stage_latencies_ms.keys())

        stage_p95: dict[str, float] = {}
        for stage in sorted(all_stages):
            stage_vals = [
                e.stage_latencies_ms[stage] for e in events if stage in e.stage_latencies_ms
            ]
            stage_p95[stage] = self._percentile(stage_vals, 95)

        cat_counts = Counter(e.category for e in events)
        cat_share = {cat: round(count / total, 4) for cat, count in sorted(cat_counts.items())}
        drift_by_cat = {
            cat: round(cat_share.get(cat, 0.0) - self._baseline_share.get(cat, 0.0), 4)
            for cat in sorted(set(cat_share) | set(self._baseline_share))
        }
        max_drift = max((abs(v) for v in drift_by_cat.values()), default=0.0)

        fallback_rate = round(fallbacks / total, 4)
        review_rate = round(reviews / total, 4)
        p95_total = self._percentile(totals_ms, 95)

        alerts: list[str] = []
        if fallback_rate > self._thresholds.max_fallback_rate:
            alerts.append(
                f"HIGH_FALLBACK_RATE: {fallback_rate:.2%} > {self._thresholds.max_fallback_rate:.2%}"
            )
        if review_rate > self._thresholds.max_human_review_rate:
            alerts.append(
                f"HIGH_REVIEW_RATE: {review_rate:.2%} > {self._thresholds.max_human_review_rate:.2%}"
            )
        if max_drift > self._thresholds.max_category_drift_delta:
            alerts.append(
                f"CATEGORY_DRIFT: max_delta={max_drift:.2%} > {self._thresholds.max_category_drift_delta:.2%}"
            )
        if p95_total > self._thresholds.max_p95_total_latency_ms:
            alerts.append(
                f"LATENCY_BUDGET_BREACH: p95={p95_total}ms > {self._thresholds.max_p95_total_latency_ms}ms"
            )

        return {
            "tenant_id": tenant_id,
            "window_minutes": window_minutes,
            "request_count": total,
            "tokens": {
                "input": input_tokens,
                "output": output_tokens,
                "total": input_tokens + output_tokens,
            },
            "cost_usd": total_cost,
            "fallback_rate": fallback_rate,
            "human_review_rate": review_rate,
            "latency_ms": {
                "p50": self._percentile(totals_ms, 50),
                "p95": p95_total,
                "by_stage_p95": stage_p95,
            },
            "category_distribution": cat_share,
            "drift": {
                "max_abs_delta": round(max_drift, 4),
                "by_category": drift_by_cat,
            },
            "alerts": alerts,
        }

    def what_broke(
        self,
        *,
        tenant_id: str | None = None,
        window_minutes: int = 60,
    ) -> dict[str, Any]:
        """
        Single diagnostic query answering 'what broke?' by ranking fallback reasons,
        slowest pipeline stages, highest error/fallback prompt versions, and active alerts.
        """
        events = self._window_events(tenant_id=tenant_id, window_minutes=window_minutes)
        summary = self.summarize(tenant_id=tenant_id, window_minutes=window_minutes)

        fallback_reasons = Counter(
            e.fallback_reason or "unknown_fallback"
            for e in events
            if e.source == "fallback" or e.fallback_reason is not None
        )
        prompt_failures = Counter(
            e.prompt_version
            for e in events
            if e.source == "fallback" or e.fallback_reason is not None
        )
        stage_p95: dict[str, float] = summary["latency_ms"]["by_stage_p95"]
        slowest_stage = max(stage_p95.items(), key=lambda pair: pair[1])[0] if stage_p95 else None

        top_cause = "none"
        if fallback_reasons:
            top_cause = fallback_reasons.most_common(1)[0][0]
        elif summary["alerts"]:
            top_cause = summary["alerts"][0]

        recent_errors = [
            {
                "ticket_id": e.ticket_id,
                "tenant_id": e.tenant_id,
                "fallback_reason": e.fallback_reason,
                "prompt_version": e.prompt_version,
                "total_latency_ms": e.total_latency_ms,
                "error_detail": e.error_detail,
            }
            for e in reversed(events)
            if e.source == "fallback" or e.fallback_reason is not None or e.error_detail
        ][:10]

        return {
            "tenant_id": tenant_id,
            "window_minutes": window_minutes,
            "status": "degraded" if (fallback_reasons or summary["alerts"]) else "healthy",
            "top_cause": top_cause,
            "slowest_stage_p95": slowest_stage,
            "fallback_reasons": dict(fallback_reasons.most_common()),
            "failing_prompt_versions": dict(prompt_failures.most_common()),
            "alerts": summary["alerts"],
            "recent_failures": recent_errors,
        }
