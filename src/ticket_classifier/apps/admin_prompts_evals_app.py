from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Callable, Protocol


class EvalJobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class EvalGatePolicy:
    """Thresholds required for a candidate prompt version to pass promotion gating."""

    min_accuracy: float = 0.85
    max_fallback_rate: float = 0.05
    max_accuracy_drop_vs_baseline: float = 0.02


@dataclass(frozen=True)
class EvalMetricsReport:
    accuracy: float
    fallback_rate: float
    parse_error_rate: float = 0.0
    sample_count: int = 0


@dataclass(frozen=True)
class EvalGateResult:
    passed: bool
    reasons: list[str]
    candidate_metrics: EvalMetricsReport
    baseline_metrics: EvalMetricsReport | None = None


@dataclass
class EvalJobRecord:
    job_id: str
    tenant_id: str
    candidate_version: str
    baseline_version: str
    dataset_split: str
    status: EvalJobStatus = EvalJobStatus.QUEUED
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    metrics: EvalMetricsReport | None = None
    gate_result: EvalGateResult | None = None
    error_message: str | None = None


def evaluate_candidate_against_gate(
    *,
    candidate_metrics: EvalMetricsReport,
    baseline_metrics: EvalMetricsReport | None,
    policy: EvalGatePolicy = EvalGatePolicy(),
) -> EvalGateResult:
    """Evaluate whether a candidate prompt satisfies quality and non-regression gates."""
    reasons: list[str] = []

    if candidate_metrics.accuracy < policy.min_accuracy:
        reasons.append(
            f"accuracy {candidate_metrics.accuracy:.4f} < min_accuracy {policy.min_accuracy:.4f}"
        )
    if candidate_metrics.fallback_rate > policy.max_fallback_rate:
        reasons.append(
            f"fallback_rate {candidate_metrics.fallback_rate:.4f} > max_fallback_rate {policy.max_fallback_rate:.4f}"
        )
    if candidate_metrics.parse_error_rate > 0.0:
        reasons.append(f"parse_error_rate {candidate_metrics.parse_error_rate:.4f} > 0.0000")

    if baseline_metrics is not None:
        drop = baseline_metrics.accuracy - candidate_metrics.accuracy
        if drop > policy.max_accuracy_drop_vs_baseline:
            reasons.append(
                f"accuracy drop {drop:.4f} > max allowed {policy.max_accuracy_drop_vs_baseline:.4f}"
            )

    return EvalGateResult(
        passed=len(reasons) == 0,
        reasons=reasons,
        candidate_metrics=candidate_metrics,
        baseline_metrics=baseline_metrics,
    )


class AsyncEvalJobManager:
    """Manages asynchronous evaluation jobs and gate outcomes per tenant/prompt version."""

    def __init__(
        self,
        evaluator_fn: Callable[[str, str], EvalMetricsReport],
        *,
        gate_policy: EvalGatePolicy = EvalGatePolicy(),
    ) -> None:
        self._evaluator_fn = evaluator_fn
        self._gate_policy = gate_policy
        self._lock = threading.Lock()
        self._jobs: dict[str, EvalJobRecord] = {}
        self._baseline_by_version: dict[str, EvalMetricsReport] = {}

    def set_baseline_metrics(self, version: str, metrics: EvalMetricsReport) -> None:
        with self._lock:
            self._baseline_by_version[version] = metrics

    def get_baseline_metrics(self, version: str) -> EvalMetricsReport | None:
        with self._lock:
            return self._baseline_by_version.get(version)

    def submit_job(
        self,
        *,
        tenant_id: str,
        candidate_version: str,
        baseline_version: str,
        dataset_split: str = "dev",
        run_in_background: bool = True,
    ) -> EvalJobRecord:
        job_id = f"eval_{uuid.uuid4().hex[:12]}"
        job = EvalJobRecord(
            job_id=job_id,
            tenant_id=tenant_id,
            candidate_version=candidate_version,
            baseline_version=baseline_version,
            dataset_split=dataset_split,
            status=EvalJobStatus.QUEUED,
        )
        with self._lock:
            self._jobs[job_id] = job

        if run_in_background:
            thread = threading.Thread(
                target=self._execute_job,
                args=(job_id,),
                daemon=True,
            )
            thread.start()
        else:
            self._execute_job(job_id)

        return self.get_job(job_id)  # type: ignore[return-value]

    def _execute_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.status = EvalJobStatus.RUNNING
            candidate_ver = job.candidate_version
            baseline_ver = job.baseline_version
            split = job.dataset_split

        try:
            metrics = self._evaluator_fn(candidate_ver, split)
            with self._lock:
                baseline = self._baseline_by_version.get(baseline_ver)
            gate = evaluate_candidate_against_gate(
                candidate_metrics=metrics,
                baseline_metrics=baseline,
                policy=self._gate_policy,
            )
            with self._lock:
                job = self._jobs[job_id]
                job.metrics = metrics
                job.gate_result = gate
                job.status = EvalJobStatus.COMPLETED
                job.completed_at = datetime.now(UTC)
                if gate.passed:
                    self._baseline_by_version[candidate_ver] = metrics
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job.status = EvalJobStatus.FAILED
                job.error_message = str(exc)
                job.completed_at = datetime.now(UTC)

    def get_job(self, job_id: str) -> EvalJobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def latest_job_for_version(
        self,
        *,
        tenant_id: str,
        candidate_version: str,
    ) -> EvalJobRecord | None:
        with self._lock:
            matching = [
                j
                for j in self._jobs.values()
                if j.tenant_id == tenant_id and j.candidate_version == candidate_version
            ]
        if not matching:
            return None
        matching.sort(key=lambda j: j.created_at, reverse=True)
        return matching[0]

    def list_jobs(self, *, tenant_id: str | None = None) -> list[EvalJobRecord]:
        with self._lock:
            items = list(self._jobs.values())
        if tenant_id is not None:
            items = [j for j in items if j.tenant_id == tenant_id]
        items.sort(key=lambda j: j.created_at, reverse=True)
        return items

    def wait_for_job(self, job_id: str, *, timeout_s: float = 2.0) -> EvalJobRecord | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            job = self.get_job(job_id)
            if job is None:
                return None
            if job.status in (EvalJobStatus.COMPLETED, EvalJobStatus.FAILED):
                return job
            time.sleep(0.01)
        return self.get_job(job_id)


@dataclass
class PromptRegistryState:
    """In-memory / persistent registry controller for active and rollback prompt versions."""

    active_version: str
    rollback_version: str
    available_versions: list[str]
    history: list[dict[str, Any]] = field(default_factory=list)


class PromptPromotionBlockedError(RuntimeError):
    """Raised when attempting to promote a prompt version that has not passed the eval gate."""


class PromptGovernanceController:
    """Controls prompt promotion (gated on passing eval job) and instant rollback."""

    def __init__(
        self,
        *,
        registry: PromptRegistryState,
        eval_manager: AsyncEvalJobManager,
    ) -> None:
        self._registry = registry
        self._eval_manager = eval_manager

    @property
    def active_version(self) -> str:
        return self._registry.active_version

    @property
    def rollback_version(self) -> str:
        return self._registry.rollback_version

    def promote_version(
        self,
        *,
        tenant_id: str,
        candidate_version: str,
        actor_id: str,
        job_id: str | None = None,
    ) -> PromptRegistryState:
        if candidate_version not in self._registry.available_versions:
            raise ValueError(f"Unknown prompt version '{candidate_version}'.")

        job = (
            self._eval_manager.get_job(job_id)
            if job_id is not None
            else self._eval_manager.latest_job_for_version(
                tenant_id=tenant_id,
                candidate_version=candidate_version,
            )
        )
        if job is None or job.status != EvalJobStatus.COMPLETED or job.gate_result is None:
            raise PromptPromotionBlockedError(
                f"Promotion blocked for '{candidate_version}': no completed eval job found."
            )
        if not job.gate_result.passed:
            reasons_str = "; ".join(job.gate_result.reasons)
            raise PromptPromotionBlockedError(
                f"Promotion blocked for '{candidate_version}': eval gate failed ({reasons_str})."
            )

        previous_active = self._registry.active_version
        self._registry.rollback_version = previous_active
        self._registry.active_version = candidate_version
        self._registry.history.append(
            {
                "action": "promote",
                "tenant_id": tenant_id,
                "from_version": previous_active,
                "to_version": candidate_version,
                "job_id": job.job_id,
                "actor_id": actor_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return self._registry

    def rollback(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        target_version: str | None = None,
    ) -> PromptRegistryState:
        restore_to = target_version or self._registry.rollback_version
        if not restore_to or restore_to not in self._registry.available_versions:
            raise ValueError(f"Invalid rollback target '{restore_to}'.")

        current_active = self._registry.active_version
        self._registry.active_version = restore_to
        self._registry.rollback_version = current_active
        self._registry.history.append(
            {
                "action": "rollback",
                "tenant_id": tenant_id,
                "from_version": current_active,
                "to_version": restore_to,
                "actor_id": actor_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        return self._registry


class PromptsEvalsStreamlitLike(Protocol):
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

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str: ...

    def selectbox(
        self,
        label: str,
        options: list[str],
        index: int = 0,
        key: str | None = None,
    ) -> str: ...

    def button(self, label: str, key: str | None = None, disabled: bool = False) -> bool: ...


def render_admin_prompts_evals_app(
    st: PromptsEvalsStreamlitLike,
    *,
    controller: PromptGovernanceController,
    eval_manager: AsyncEvalJobManager,
    actor_id: str = "admin-prompt-ops",
) -> None:
    """Render Admin Prompt Manager, Async Eval Jobs, Gate Promotion, and Rollback."""
    st.title("Admin Console — Prompt Manager & Evals")
    st.caption(
        "Run async eval jobs, enforce quality/regression gates, promote prompts, or roll back."
    )

    tenant_id = (
        st.text_input("Tenant ID", value="tenant-default", key="pe_tenant_id").strip()
        or "tenant-default"
    )
    st.markdown(
        f"**Active Version:** `{controller.active_version}` | "
        f"**Rollback Version:** `{controller.rollback_version}`"
    )

    st.divider()
    st.subheader("Run Async Eval Job")
    candidates = controller._registry.available_versions
    candidate_ver = st.selectbox(
        "Candidate Prompt Version",
        options=candidates,
        index=len(candidates) - 1 if candidates else 0,
        key="pe_candidate_ver",
    )
    split = st.selectbox(
        "Dataset Split",
        options=["dev", "golden", "holdout"],
        index=0,
        key="pe_split",
    )

    if st.button("Start Eval Job", key="btn_start_eval_job"):
        job = eval_manager.submit_job(
            tenant_id=tenant_id,
            candidate_version=candidate_ver,
            baseline_version=controller.active_version,
            dataset_split=split,
            run_in_background=True,
        )
        st.info(f"Started eval job `{job.job_id}` for `{candidate_ver}`.")

    st.divider()
    st.subheader("Promotion & Rollback")
    if st.button("Promote Candidate (Gate Enforced)", key="btn_promote_candidate"):
        try:
            updated = controller.promote_version(
                tenant_id=tenant_id,
                candidate_version=candidate_ver,
                actor_id=actor_id,
            )
            st.success(f"Promoted prompt `{updated.active_version}` to active.")
        except PromptPromotionBlockedError as exc:
            st.error(str(exc))

    if st.button("Rollback to Previous Version", key="btn_rollback_prompt"):
        try:
            updated = controller.rollback(tenant_id=tenant_id, actor_id=actor_id)
            st.warning(f"Rolled back active prompt to `{updated.active_version}`.")
        except ValueError as exc:
            st.error(str(exc))

    st.divider()
    st.subheader("Recent Eval Jobs")
    jobs = eval_manager.list_jobs(tenant_id=tenant_id)
    if not jobs:
        st.info("No eval jobs run yet.")
    else:
        for job in jobs:
            gate_status = (
                "PASSED"
                if job.gate_result and job.gate_result.passed
                else ("FAILED" if job.gate_result else "PENDING")
            )
            acc_str = f"{job.metrics.accuracy:.2%}" if job.metrics else "n/a"
            st.markdown(
                f"* **`{job.job_id}`** — version `{job.candidate_version}` (`{job.dataset_split}`): "
                f"status `{job.status.value}`, accuracy `{acc_str}`, gate `{gate_status}`"
            )
