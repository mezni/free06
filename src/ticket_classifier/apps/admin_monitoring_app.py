from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Protocol

from ticket_classifier.client_sdk import APIAuthError, APIClientError, TicketClassifierAPIClient


class MonitoringStreamlitLike(Protocol):
    """Subset of Streamlit UI methods required by the Admin Monitoring page."""

    @property
    def session_state(self) -> dict[str, Any]: ...

    def title(self, body: str) -> None: ...

    def caption(self, body: str) -> None: ...

    def subheader(self, body: str) -> None: ...

    def markdown(self, body: str) -> None: ...

    def divider(self) -> None: ...

    def info(self, body: str) -> None: ...

    def warning(self, body: str) -> None: ...

    def error(self, body: str) -> None: ...

    def success(self, body: str) -> None: ...

    def metric(self, label: str, value: Any, delta: Any = None) -> None: ...

    def selectbox(
        self,
        label: str,
        options: list[str] | list[int],
        index: int = 0,
        key: str | None = None,
    ) -> Any: ...

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str: ...

    def columns(self, spec: int | list[int]) -> list[Any]: ...

    def bar_chart(self, data: Any) -> None: ...

    def line_chart(self, data: Any) -> None: ...


@dataclass(frozen=True)
class MonitoringViewData:
    """Normalized chart series and diagnostic fields derived directly from API payloads."""

    request_count: int
    total_tokens: int
    cost_usd: float
    fallback_rate: float
    human_review_rate: float
    p50_latency_ms: float
    p95_latency_ms: float
    stage_p95_series: dict[str, float]
    category_share_series: dict[str, float]
    drift_delta_series: dict[str, float]
    alerts: list[str]
    status: str
    top_cause: str
    slowest_stage_p95: str | None
    fallback_reasons: dict[str, int]
    recent_failures: list[dict[str, Any]]


def build_monitoring_view_data(
    *,
    metrics_payload: dict[str, Any],
    what_broke_payload: dict[str, Any],
) -> MonitoringViewData:
    """
    Transform /admin/metrics and /admin/what-broke payloads into chart-ready
    series so UI charts stay strictly aligned with backend telemetry.
    """
    tokens_obj = metrics_payload.get("tokens")
    tokens_dict = tokens_obj if isinstance(tokens_obj, dict) else {}
    total_tokens = int(
        tokens_dict.get(
            "total", int(tokens_dict.get("input", 0)) + int(tokens_dict.get("output", 0))
        )
    )

    latency_obj = metrics_payload.get("latency_ms")
    latency_dict = latency_obj if isinstance(latency_obj, dict) else {}
    raw_stage_p95 = latency_dict.get("by_stage_p95")
    stage_p95_series: dict[str, float] = (
        {str(k): float(v) for k, v in sorted(raw_stage_p95.items())}
        if isinstance(raw_stage_p95, dict)
        else {}
    )

    raw_cat_dist = metrics_payload.get("category_distribution")
    category_share_series: dict[str, float] = (
        {str(k): float(v) for k, v in sorted(raw_cat_dist.items())}
        if isinstance(raw_cat_dist, dict)
        else {}
    )

    drift_obj = metrics_payload.get("drift")
    drift_dict = drift_obj if isinstance(drift_obj, dict) else {}
    raw_drift_by_cat = drift_dict.get("by_category")
    drift_delta_series: dict[str, float] = (
        {str(k): float(v) for k, v in sorted(raw_drift_by_cat.items())}
        if isinstance(raw_drift_by_cat, dict)
        else {}
    )

    raw_alerts = metrics_payload.get("alerts")
    alerts = [str(a) for a in raw_alerts] if isinstance(raw_alerts, list) else []

    raw_reasons = what_broke_payload.get("fallback_reasons")
    fallback_reasons = (
        {str(k): int(v) for k, v in raw_reasons.items()} if isinstance(raw_reasons, dict) else {}
    )
    raw_recent = what_broke_payload.get("recent_failures")
    recent_failures = (
        [dict(item) for item in raw_recent if isinstance(item, dict)]
        if isinstance(raw_recent, list)
        else []
    )

    return MonitoringViewData(
        request_count=int(metrics_payload.get("request_count", 0)),
        total_tokens=total_tokens,
        cost_usd=float(metrics_payload.get("cost_usd", 0.0)),
        fallback_rate=float(metrics_payload.get("fallback_rate", 0.0)),
        human_review_rate=float(metrics_payload.get("human_review_rate", 0.0)),
        p50_latency_ms=float(latency_dict.get("p50", 0.0)),
        p95_latency_ms=float(latency_dict.get("p95", 0.0)),
        stage_p95_series=stage_p95_series,
        category_share_series=category_share_series,
        drift_delta_series=drift_delta_series,
        alerts=alerts,
        status=str(what_broke_payload.get("status", "healthy")),
        top_cause=str(what_broke_payload.get("top_cause", "none")),
        slowest_stage_p95=(
            str(what_broke_payload["slowest_stage_p95"])
            if what_broke_payload.get("slowest_stage_p95") is not None
            else None
        ),
        fallback_reasons=fallback_reasons,
        recent_failures=recent_failures,
    )


def render_admin_monitoring_app(
    st: MonitoringStreamlitLike,
    *,
    api_client: TicketClassifierAPIClient | None = None,
    metrics_override: dict[str, Any] | None = None,
    what_broke_override: dict[str, Any] | None = None,
) -> MonitoringViewData | None:
    """Render the Admin Monitoring page from /admin/metrics and /admin/what-broke."""
    st.title("Admin Console — Monitoring & Diagnostics")
    st.caption("Stage latency, token/cost metrics, drift rates, alerts, and 'What Broke?' query.")

    default_tenant = os.getenv("DEFAULT_TENANT_ID", "tenant-default")
    tenant_id = (
        st.text_input("Tenant ID", value=default_tenant, key="mon_tenant_id").strip()
        or default_tenant
    )
    window_minutes = int(
        st.selectbox(
            "Window (minutes)",
            options=[15, 60, 240, 1440],
            index=1,
            key="mon_window_minutes",
        )
    )

    if metrics_override is not None and what_broke_override is not None:
        metrics_payload = metrics_override
        what_broke_payload = what_broke_override
    else:
        client = api_client or TicketClassifierAPIClient(
            base_url=os.getenv("TICKET_API_URL", "http://localhost:8000"),
            bearer_token=os.getenv("ADMIN_BEARER_TOKEN"),
            default_tenant_id=tenant_id,
        )
        try:
            metrics_payload = client.get_admin_metrics(
                tenant_id=tenant_id,
                window_minutes=window_minutes,
            )
            what_broke_payload = client.get_what_broke(
                tenant_id=tenant_id,
                window_minutes=window_minutes,
            )
        except APIAuthError as exc:
            st.error(f"Authorization failed ({exc.status_code}): {exc.message}")
            return None
        except APIClientError as exc:
            st.error(f"Failed to load monitoring data: {exc.message}")
            return None

    view = build_monitoring_view_data(
        metrics_payload=metrics_payload,
        what_broke_payload=what_broke_payload,
    )

    kpi_cols = st.columns(5)
    kpi_cols[0].metric("Requests", view.request_count)
    kpi_cols[1].metric("Total Tokens", view.total_tokens)
    kpi_cols[2].metric("Cost (USD)", f"${view.cost_usd:.4f}")
    kpi_cols[3].metric("Fallback Rate", f"{view.fallback_rate:.2%}")
    kpi_cols[4].metric("p95 Latency (ms)", f"{view.p95_latency_ms:.1f}")

    st.divider()
    st.subheader("Stage Latency p95 (ms)")
    if view.stage_p95_series:
        st.bar_chart(view.stage_p95_series)
    else:
        st.info("No stage latency series available for the selected window.")

    st.subheader("Category Distribution & Drift Delta")
    if view.category_share_series:
        st.bar_chart(view.category_share_series)
    if view.drift_delta_series:
        st.line_chart(view.drift_delta_series)

    st.divider()
    st.subheader("What Broke? Diagnostics")
    if view.alerts:
        for alert in view.alerts:
            st.warning(alert)
    elif view.status == "healthy":
        st.success("System status: healthy — no active alerts or fallback spikes.")

    st.markdown(
        f"**Status:** `{view.status}` | **Top Cause:** `{view.top_cause}` | "
        f"**Slowest Stage (p95):** `{view.slowest_stage_p95 or 'none'}` | "
        f"**Human Review Rate:** `{view.human_review_rate:.2%}`"
    )
    if view.fallback_reasons:
        st.bar_chart(view.fallback_reasons)

    return view


def main() -> None:
    import streamlit as st  # type: ignore[import-not-found]

    render_admin_monitoring_app(st)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
