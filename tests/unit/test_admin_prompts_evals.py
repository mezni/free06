from __future__ import annotations

from ticket_classifier.apps.admin_prompts_evals_app import (
    AsyncEvalJobManager,
    EvalGatePolicy,
    EvalMetricsReport,
    PromptGovernanceController,
    PromptPromotionBlockedError,
    PromptRegistryState,
)


class TestPromptManagerEvalsGateAndRollback:
    def test_blocks_promotion_when_eval_gate_fails_and_allows_when_passed(self) -> None:
        scores_by_version: dict[str, EvalMetricsReport] = {
            "v1.0.0": EvalMetricsReport(
                accuracy=0.92, fallback_rate=0.01, parse_error_rate=0.0, sample_count=50
            ),
            "v1.1.0-bad": EvalMetricsReport(
                accuracy=0.78, fallback_rate=0.02, parse_error_rate=0.0, sample_count=50
            ),
            "v1.2.0-good": EvalMetricsReport(
                accuracy=0.94, fallback_rate=0.01, parse_error_rate=0.0, sample_count=50
            ),
        }

        eval_mgr = AsyncEvalJobManager(
            evaluator_fn=lambda ver, _split: scores_by_version[ver],
            gate_policy=EvalGatePolicy(
                min_accuracy=0.85,
                max_fallback_rate=0.05,
                max_accuracy_drop_vs_baseline=0.02,
            ),
        )
        eval_mgr.set_baseline_metrics("v1.0.0", scores_by_version["v1.0.0"])

        registry = PromptRegistryState(
            active_version="v1.0.0",
            rollback_version="v1.0.0",
            available_versions=["v1.0.0", "v1.1.0-bad", "v1.2.0-good"],
        )
        controller = PromptGovernanceController(registry=registry, eval_manager=eval_mgr)

        # Bad candidate fails gate in async job -> promotion is blocked
        bad_job = eval_mgr.submit_job(
            tenant_id="tenant-a",
            candidate_version="v1.1.0-bad",
            baseline_version="v1.0.0",
            run_in_background=True,
        )
        finished_bad = eval_mgr.wait_for_job(bad_job.job_id, timeout_s=2.0)
        assert finished_bad is not None
        assert finished_bad.gate_result is not None
        assert finished_bad.gate_result.passed is False

        try:
            controller.promote_version(
                tenant_id="tenant-a",
                candidate_version="v1.1.0-bad",
                actor_id="admin-1",
            )
            raised = False
        except PromptPromotionBlockedError:
            raised = True
        assert raised is True
        assert controller.active_version == "v1.0.0"

        # Good candidate passes gate in async job -> promotion succeeds
        good_job = eval_mgr.submit_job(
            tenant_id="tenant-a",
            candidate_version="v1.2.0-good",
            baseline_version="v1.0.0",
            run_in_background=True,
        )
        finished_good = eval_mgr.wait_for_job(good_job.job_id, timeout_s=2.0)
        assert finished_good is not None
        assert finished_good.gate_result is not None
        assert finished_good.gate_result.passed is True

        controller.promote_version(
            tenant_id="tenant-a",
            candidate_version="v1.2.0-good",
            actor_id="admin-1",
        )
        assert controller.active_version == "v1.2.0-good"
        assert controller.rollback_version == "v1.0.0"

        # Rollback restores v1.0.0
        controller.rollback(tenant_id="tenant-a", actor_id="admin-1")
        assert controller.active_version == "v1.0.0"
