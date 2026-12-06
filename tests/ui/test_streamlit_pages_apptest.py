from __future__ import annotations

from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ticket_classifier.apps.admin_monitoring_app import (
    build_monitoring_view_data,
    render_admin_monitoring_app,
)
from ticket_classifier.apps.admin_ops_app import AdminOpsController, render_admin_ops_app
from ticket_classifier.apps.admin_prompts_evals_app import (
    AsyncEvalJobManager,
    EvalMetricsReport,
    PromptGovernanceController,
    PromptRegistryState,
    render_admin_prompts_evals_app,
)
from ticket_classifier.apps.admin_review_app import (
    AdminReviewState,
    create_and_approve_correction,
    get_corrections_audit_trail,
    list_pending_review_classifications,
    render_admin_review_app,
)
from ticket_classifier.apps.user_app import (
    UserAppState,
    record_ticket_feedback,
    render_user_app,
    submit_ticket_once,
)
from ticket_classifier.client_sdk import (
    ClassifySubmissionRequest,
    ClassifyResultEnvelope,
    TicketClassifierAPIClient,
)
from ticket_classifier.correction_memory import CorrectionMemoryStore
from ticket_classifier.db.models import Base
from ticket_classifier.db.repository import PersistenceRepository
from ticket_classifier.memory_stores import CustomerMemoryStore, ThreadMemoryStore
from ticket_classifier.observability import ObservabilityCollector, RequestTelemetry
from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


class _RecordingStreamlitPage:
    """Deterministic Streamlit page harness recording titles, errors, metrics, and buttons."""

    def __init__(self) -> None:
        self.session_state: dict[str, Any] = {}
        self.titles: list[str] = []
        self.subheaders: list[str] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.infos: list[str] = []
        self.successes: list[str] = []
        self.metrics: list[tuple[str, Any]] = []
        self.button_labels: list[str] = []

    def title(self, body: str) -> None:
        self.titles.append(body)

    def caption(self, body: str) -> None:
        del body

    def subheader(self, body: str) -> None:
        self.subheaders.append(body)

    def markdown(self, body: str) -> None:
        del body

    def divider(self) -> None:
        return None

    def info(self, body: str) -> None:
        self.infos.append(body)

    def warning(self, body: str) -> None:
        self.warnings.append(body)

    def error(self, body: str) -> None:
        self.errors.append(body)

    def success(self, body: str) -> None:
        self.successes.append(body)

    def metric(self, label: str, value: Any, delta: Any = None) -> None:
        del delta
        self.metrics.append((label, value))

    def json(self, body: Any) -> None:
        del body

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str:
        del label, key
        return value

    def text_area(
        self, label: str, value: str = "", height: int = 120, key: str | None = None
    ) -> str:
        del label, height, key
        return value

    def selectbox(
        self,
        label: str,
        options: list[str] | list[int],
        index: int = 0,
        key: str | None = None,
    ) -> Any:
        del label, key
        return options[index]

    def button(self, label: str, key: str | None = None, disabled: bool = False) -> bool:
        del key, disabled
        self.button_labels.append(label)
        return False

    def columns(self, spec: int | list[int]) -> list[Any]:
        count = spec if isinstance(spec, int) else len(spec)
        return [self for _ in range(count)]

    def container(self) -> Any:
        return self

    def bar_chart(self, data: Any) -> None:
        del data

    def line_chart(self, data: Any) -> None:
        del data


def _try_apptest_smoke() -> bool:
    """Exercise Streamlit AppTest when streamlit testing runtime is installed."""
    try:
        from streamlit.testing.v1 import AppTest  # type: ignore[import-not-found]
    except Exception:
        return False

    at = AppTest.from_string("import streamlit as st\nst.title('Smoke Page')\n")
    at.run()
    assert len(at.title) == 1
    assert at.title[0].value == "Smoke Page"
    assert len(at.exception) == 0
    return True


class TestPerPageStreamlitAppTestSuite:
    def test_apptest_runtime_smoke_if_available(self) -> None:
        _try_apptest_smoke()

    def test_page_1_user_app_renders_and_handles_submission_and_feedback(self) -> None:
        page = _RecordingStreamlitPage()
        sdk = TicketClassifierAPIClient(base_url="http://api.local:8000")

        def _fake_classify(req: ClassifySubmissionRequest) -> ClassifyResultEnvelope:
            return ClassifyResultEnvelope(
                classification=Classification(
                    category=TicketCategory.BILLING,
                    priority=TicketPriority.NORMAL,
                    confidence=0.93,
                    order_id=req.ticket.order_id,
                    language="en",
                    needs_order_lookup=False,
                    needs_human_review=False,
                    assumptions=[],
                    source=ClassificationSource.LLM,
                    fallback_reason=None,
                    prompt_version="v1.0.0",
                    model_version="claude-sonnet-4-5",
                    schema_version="3.2.0",
                    policy_version="pol-v1:1234",
                ),
                replayed=False,
                idempotency_key=req.idempotency_key,
            )

        sdk.classify_ticket = _fake_classify  # type: ignore[method-assign]
        render_user_app(page, client=sdk)

        assert page.titles == ["Support Ticket Classifier"]
        assert "Submit Ticket" in page.subheaders
        assert "Classification Result" in page.subheaders
        assert "My Tickets" in page.subheaders
        assert "Submit Ticket" in page.button_labels
        assert page.errors == []

        state: UserAppState = page.session_state["user_app_state"]
        item = submit_ticket_once(
            client=sdk,
            state=state,
            tenant_id="tenant-a",
            customer_id="c-1",
            ticket=TicketIn(ticket_id="t-ui-1", subject="Invoice", body="Need invoice"),
        )
        assert item is not None
        assert record_ticket_feedback(state=state, ticket_id="t-ui-1", helpful=True) is True

    def test_page_2_admin_review_and_corrections_renders_and_approves(self) -> None:
        engine = create_engine("sqlite:///:memory:", future=True)
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, expire_on_commit=False)

        with factory() as session:
            repo = PersistenceRepository(session)
            t = TicketIn(ticket_id="t-rev-ui", body="Unclear charge")
            prep = preprocess_ticket(t)
            _, cls_rec = repo.record_classification(
                tenant_id="tenant-a",
                ticket=t,
                preprocessed=prep,
                classification=Classification(
                    category=TicketCategory.OTHER,
                    priority=TicketPriority.NORMAL,
                    confidence=0.4,
                    order_id=None,
                    language="en",
                    needs_order_lookup=False,
                    needs_human_review=True,
                    assumptions=[],
                    source=ClassificationSource.LLM,
                    fallback_reason=None,
                    prompt_version="v1.0.0",
                    model_version="claude-sonnet-4-5",
                    schema_version="3.2.0",
                    policy_version="pol-v1:1234",
                ),
            )

            page = _RecordingStreamlitPage()
            page.session_state["admin_review_state"] = AdminReviewState(
                selected_tenant_id="tenant-a"
            )
            render_admin_review_app(page, repo=repo)

            assert page.titles == ["Admin Console — Review Queue & Corrections"]
            assert "Human Review Queue" in page.subheaders
            assert "Corrections & Audit Log" in page.subheaders
            assert page.errors == []

            flagged = list_pending_review_classifications(repo, tenant_id="tenant-a")
            assert len(flagged) == 1

            approved = create_and_approve_correction(
                repo=repo,
                tenant_id="tenant-a",
                classification_id=cls_rec.id,
                corrected_category=TicketCategory.BILLING,
                corrected_priority=TicketPriority.HIGH,
                reviewer_id="rev-1",
                approver_id="adm-1",
            )
            assert approved.status == "approved"
            assert any(
                e.event_type == "correction.approved"
                for e in get_corrections_audit_trail(repo, tenant_id="tenant-a")
            )

    def test_page_3_admin_monitoring_renders_metrics_and_what_broke(self) -> None:
        obs = ObservabilityCollector()
        obs.record(
            RequestTelemetry(
                tenant_id="tenant-a",
                ticket_id="t-mon-1",
                category="billing",
                source="llm",
                fallback_reason=None,
                needs_human_review=False,
                prompt_version="v1.0.0",
                model_version="claude-sonnet-4-5",
                input_tokens=200,
                output_tokens=50,
                stage_latencies_ms={"preprocess": 2.0, "llm": 180.0, "policy": 1.0},
                total_latency_ms=183.0,
            )
        )
        metrics_payload = obs.summarize(tenant_id="tenant-a", window_minutes=60)
        what_broke_payload = obs.what_broke(tenant_id="tenant-a", window_minutes=60)
        view = build_monitoring_view_data(
            metrics_payload=metrics_payload,
            what_broke_payload=what_broke_payload,
        )
        assert view.request_count == 1

        page = _RecordingStreamlitPage()
        render_admin_monitoring_app(
            page,
            metrics_override=metrics_payload,
            what_broke_override=what_broke_payload,
        )
        assert page.titles == ["Admin Console — Monitoring & Diagnostics"]
        assert "Stage Latency p95 (ms)" in page.subheaders
        assert "What Broke? Diagnostics" in page.subheaders
        assert page.errors == []

    def test_page_4_admin_prompts_and_evals_renders_controls(self) -> None:
        eval_mgr = AsyncEvalJobManager(
            evaluator_fn=lambda _v, _s: EvalMetricsReport(
                accuracy=0.92, fallback_rate=0.01, parse_error_rate=0.0, sample_count=20
            )
        )
        ctrl = PromptGovernanceController(
            registry=PromptRegistryState(
                active_version="v1.0.0",
                rollback_version="v1.0.0",
                available_versions=["v1.0.0", "v1.1.0"],
            ),
            eval_manager=eval_mgr,
        )
        page = _RecordingStreamlitPage()
        render_admin_prompts_evals_app(page, controller=ctrl, eval_manager=eval_mgr)
        assert page.titles == ["Admin Console — Prompt Manager & Evals"]
        assert "Run Async Eval Job" in page.subheaders
        assert "Promotion & Rollback" in page.subheaders
        assert page.errors == []

    def test_page_5_admin_ops_memory_config_users_renders_and_audits(self) -> None:
        engine = create_engine("sqlite:///:memory:", future=True)
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine, expire_on_commit=False)

        with factory() as session:
            repo = PersistenceRepository(session)
            t_store = ThreadMemoryStore()
            c_store = CustomerMemoryStore()
            cor_store = CorrectionMemoryStore()
            ctrl = AdminOpsController(
                repo=repo,
                thread_store=t_store,
                customer_store=c_store,
                correction_store=cor_store,
            )
            page = _RecordingStreamlitPage()
            render_admin_ops_app(page, controller=ctrl)
            assert page.titles == ["Admin Console — Memory, Retention, Config & Users"]
            assert "Memory & Delete-on-Request" in page.subheaders
            assert "Retention & Runtime Config" in page.subheaders
            assert "Users & RBAC Roles" in page.subheaders
            assert page.errors == []
