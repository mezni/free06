from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from ticket_classifier.llm.client import AnthropicToolClient, LLMClassificationResponse
from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH
from ticket_classifier.prompts.manager import PromptManager
from ticket_classifier.prompts.models import PromptVersion
from ticket_classifier.schemas import (
    FallbackReason,
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


class EvalGateError(RuntimeError):
    """Raised when a prompt version or candidate comparison fails evals/thresholds.yaml."""


@dataclass(frozen=True)
class MockToolClient:
    """Deterministic offline client for CI/local harness testing without live LLM calls."""

    model: str = "mock-claude-sonnet"
    tool_schema_hash: str = TOOL_SCHEMA_HASH

    def classify(
        self,
        ticket: TicketIn,
        *,
        system_prompt: str = "",
        preprocessed_text: str | None = None,
        memory_block: str | None = None,
        timeout_override_s: float | None = None,
    ) -> LLMClassificationResponse:
        del system_prompt, preprocessed_text, memory_block, timeout_override_s
        text = f"{ticket.subject} {ticket.body}".lower()
        if "refund" in text or "charged twice" in text:
            cat = TicketCategory.REFUND
        elif "shipping" in text or "tracking" in text or "package" in text or "shipment" in text:
            cat = TicketCategory.SHIPPING
        elif "invoice" in text or "billing" in text or "card on file" in text:
            cat = TicketCategory.BILLING
        elif "502" in text or "api" in text or "timeout" in text or "chart" in text:
            cat = TicketCategory.TECHNICAL
        elif "password" in text or "log in" in text or "mfa" in text or "email address" in text:
            cat = TicketCategory.ACCOUNT
        else:
            cat = TicketCategory.OTHER

        parsed = LLMClassificationToolInput(
            category=cat,
            priority=TicketPriority.NORMAL,
            confidence=0.9,
            order_id=ticket.order_id,
            language="en",
            needs_order_lookup=bool(ticket.order_id),
            assumptions=["mock_eval_client"],
        )
        return LLMClassificationResponse(
            parsed=parsed,
            latency_ms=2.5,
            model=self.model,
            tool_schema_hash=self.tool_schema_hash,
            fallback_reason=None,
            input_tokens=50,
            output_tokens=30,
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_holdout_hash(thresholds_path: Path) -> None:
    cfg = yaml.safe_load(thresholds_path.read_text(encoding="utf-8"))
    holdout_path = Path(cfg["dataset_splits"]["holdout"])
    expected = cfg["holdout_integrity"]["expected_sha256"]
    actual = sha256_file(holdout_path)
    if expected == "REPLACE_WITH_FROZEN_HOLDOUT_SHA256":
        print(f"WARN: holdout hash placeholder active. Current holdout sha256: {actual}")
        return
    if actual != expected:
        raise SystemExit(
            f"FAIL: holdout_set.jsonl hash mismatch! expected={expected} actual={actual}"
        )
    print(f"OK: holdout_set.jsonl hash verified ({actual[:12]}...)")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                rows.append(json.loads(stripped))
    return rows


def load_dataset_rows(dataset_paths: list[Path]) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    for path in dataset_paths:
        combined.extend(load_jsonl(path))
    return combined


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def compute_confusion_and_f1(
    pairs: list[tuple[str, str]],
) -> tuple[dict[str, dict[str, int]], dict[str, float]]:
    labels = [c.value for c in TicketCategory]
    matrix: dict[str, dict[str, int]] = {actual: {pred: 0 for pred in labels} for actual in labels}
    for actual, pred in pairs:
        if actual in matrix and pred in matrix[actual]:
            matrix[actual][pred] += 1

    per_class_f1: dict[str, float] = {}
    for label in labels:
        tp = matrix[label][label]
        fp = sum(matrix[other][label] for other in labels if other != label)
        fn = sum(matrix[label][other] for other in labels if other != label)
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        per_class_f1[label] = round(f1, 4)

    return matrix, per_class_f1


def evaluate_version(
    *,
    prompt_ver: PromptVersion,
    rendered_system_prompt: str,
    rows: list[dict[str, Any]],
    client: AnthropicToolClient | MockToolClient,
) -> dict[str, Any]:
    total = len(rows)
    category_correct = 0
    priority_correct = 0
    schema_parse_errors = 0
    fallback_count = 0
    latencies_ms: list[float] = []
    pairs: list[tuple[str, str]] = []
    records: list[dict[str, Any]] = []

    for row in rows:
        ticket = TicketIn(
            ticket_id=str(row["ticket_id"]),
            subject=str(row.get("subject", "")),
            body=str(row["body"]),
            order_id=row.get("order_id") if isinstance(row.get("order_id"), str) else None,
        )
        res = client.classify(ticket, system_prompt=rendered_system_prompt)
        latencies_ms.append(res.latency_ms)

        expected_cat = str(row["expected_category"])
        expected_pri = str(row["expected_priority"])

        if res.fallback_reason is not None:
            fallback_count += 1
            if res.fallback_reason == FallbackReason.INVALID_OUTPUT:
                schema_parse_errors += 1

        if res.parsed is None:
            pred_cat = TicketCategory.OTHER.value
            pred_pri = None
        else:
            pred_cat = res.parsed.category.value
            pred_pri = res.parsed.priority.value
            if pred_cat == expected_cat:
                category_correct += 1
            if pred_pri == expected_pri:
                priority_correct += 1

        pairs.append((expected_cat, pred_cat))
        records.append(
            {
                "id": row.get("id", row["ticket_id"]),
                "expected_category": expected_cat,
                "predicted_category": pred_cat,
                "expected_priority": expected_pri,
                "predicted_priority": pred_pri,
                "fallback_reason": res.fallback_reason.value if res.fallback_reason else None,
                "latency_ms": round(res.latency_ms, 2),
                "error_detail": res.error_detail,
            }
        )

    confusion_matrix, per_class_f1 = compute_confusion_and_f1(pairs)
    overall_accuracy = round(category_correct / total, 4) if total else 0.0
    priority_accuracy = round(priority_correct / total, 4) if total else 0.0
    fallback_rate = round(fallback_count / total, 4) if total else 0.0

    return {
        "prompt_version": prompt_ver.version,
        "prompt_hash": prompt_ver.prompt_hash,
        "model": prompt_ver.model,
        "temperature": prompt_ver.temperature,
        "total": total,
        "overall_accuracy": overall_accuracy,
        "priority_accuracy": priority_accuracy,
        "per_class_f1": per_class_f1,
        "confusion_matrix": confusion_matrix,
        "schema_parse_errors": schema_parse_errors,
        "fallback_count": fallback_count,
        "fallback_rate": fallback_rate,
        "p50_latency_ms": round(percentile(latencies_ms, 50), 2),
        "p95_latency_ms": round(percentile(latencies_ms, 95), 2),
        "results": records,
    }


def check_thresholds(
    *,
    report: dict[str, Any],
    thresholds_cfg: dict[str, Any],
    baseline_report: dict[str, Any] | None = None,
) -> list[str]:
    gate = thresholds_cfg.get("eval_gate", {})
    violations: list[str] = []

    min_acc = float(gate.get("min_overall_accuracy", 0.0))
    if report["overall_accuracy"] < min_acc:
        violations.append(
            f"overall_accuracy {report['overall_accuracy']:.4f} < min_overall_accuracy {min_acc:.4f}"
        )

    max_drop = float(gate.get("max_accuracy_drop_vs_active", 1.0))
    if baseline_report is not None:
        drop = float(baseline_report["overall_accuracy"]) - float(report["overall_accuracy"])
        if drop > max_drop:
            violations.append(
                f"accuracy_drop {drop:.4f} > max_accuracy_drop_vs_active {max_drop:.4f} "
                f"(base={baseline_report['overall_accuracy']:.4f}, cand={report['overall_accuracy']:.4f})"
            )

    min_f1 = float(gate.get("min_per_class_f1", 0.0))
    for label, f1_val in report["per_class_f1"].items():
        if float(f1_val) < min_f1:
            violations.append(f"per_class_f1[{label}]={f1_val:.4f} < min_per_class_f1 {min_f1:.4f}")

    max_parse_errors = int(gate.get("max_schema_parse_errors", 0))
    if int(report["schema_parse_errors"]) > max_parse_errors:
        violations.append(
            f"schema_parse_errors={report['schema_parse_errors']} > max_schema_parse_errors {max_parse_errors}"
        )

    max_fallback = float(gate.get("max_fallback_rate", 1.0))
    if float(report["fallback_rate"]) > max_fallback:
        violations.append(
            f"fallback_rate={report['fallback_rate']:.4f} > max_fallback_rate {max_fallback:.4f}"
        )

    return violations


def run_comparison(
    *,
    registry_path: Path,
    thresholds_path: Path,
    version_a: str,
    version_b: str,
    dataset_paths: list[Path],
    report_out: Path | None,
    use_mock: bool,
    strict_tool_hash: bool,
) -> dict[str, Any]:
    thresholds_cfg = yaml.safe_load(thresholds_path.read_text(encoding="utf-8"))
    rows = load_dataset_rows(dataset_paths)
    manager = PromptManager(registry_path, strict_tool_hash=strict_tool_hash)

    pv_a = manager.get_version(version_a)
    pv_b = manager.get_version(version_b)
    sys_a = manager.render_system_prompt(pv_a)
    sys_b = manager.render_system_prompt(pv_b)

    client_a: AnthropicToolClient | MockToolClient = (
        MockToolClient(model=pv_a.model, tool_schema_hash=pv_a.tool_schema_hash)
        if use_mock
        else AnthropicToolClient(
            model=pv_a.model,
            max_tokens=pv_a.max_tokens,
            temperature=pv_a.temperature,
        )
    )
    client_b: AnthropicToolClient | MockToolClient = (
        MockToolClient(model=pv_b.model, tool_schema_hash=pv_b.tool_schema_hash)
        if use_mock
        else AnthropicToolClient(
            model=pv_b.model,
            max_tokens=pv_b.max_tokens,
            temperature=pv_b.temperature,
        )
    )

    report_a = evaluate_version(
        prompt_ver=pv_a,
        rendered_system_prompt=sys_a,
        rows=rows,
        client=client_a,
    )
    report_b = evaluate_version(
        prompt_ver=pv_b,
        rendered_system_prompt=sys_b,
        rows=rows,
        client=client_b,
    )

    f1_deltas = {
        label: round(
            float(report_b["per_class_f1"][label]) - float(report_a["per_class_f1"][label]),
            4,
        )
        for label in [c.value for c in TicketCategory]
    }

    violations_a = check_thresholds(report=report_a, thresholds_cfg=thresholds_cfg)
    violations_b = check_thresholds(
        report=report_b,
        thresholds_cfg=thresholds_cfg,
        baseline_report=report_a,
    )

    comparison: dict[str, Any] = {
        "run_type": "step6_prompt_comparison",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "datasets": [str(p) for p in dataset_paths],
        "version_a": version_a,
        "version_b": version_b,
        "deltas": {
            "overall_accuracy": round(
                float(report_b["overall_accuracy"]) - float(report_a["overall_accuracy"]),
                4,
            ),
            "priority_accuracy": round(
                float(report_b["priority_accuracy"]) - float(report_a["priority_accuracy"]),
                4,
            ),
            "per_class_f1": f1_deltas,
            "p95_latency_ms": round(
                float(report_b["p95_latency_ms"]) - float(report_a["p95_latency_ms"]),
                2,
            ),
        },
        "gate_passed": len(violations_b) == 0,
        "violations_version_a": violations_a,
        "violations_version_b": violations_b,
        "reports": {
            version_a: report_a,
            version_b: report_b,
        },
    }

    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(json.dumps(comparison, indent=2) + "\n", encoding="utf-8")

    print(
        f"Compare {version_a} vs {version_b} | "
        f"acc: {report_a['overall_accuracy']:.2%} -> {report_b['overall_accuracy']:.2%} "
        f"(delta={comparison['deltas']['overall_accuracy']:+.4f}) | "
        f"p95: {report_a['p95_latency_ms']}ms -> {report_b['p95_latency_ms']}ms | "
        f"gate_passed={comparison['gate_passed']}"
    )

    if violations_b:
        raise EvalGateError(f"Candidate '{version_b}' failed eval gate: " + "; ".join(violations_b))

    return comparison


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Ticket Classifier evaluation harness")
    parser.add_argument("--thresholds", type=Path, default=Path("evals/thresholds.yaml"))
    parser.add_argument("--registry", type=Path, default=Path("prompts/registry.yaml"))
    parser.add_argument(
        "--dataset",
        type=Path,
        nargs="+",
        default=[Path("evals/golden_set.jsonl"), Path("evals/dev_set.jsonl")],
    )
    parser.add_argument("--version", type=str, default=None, help="Evaluate single prompt version")
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("VA", "VB"),
        default=None,
        help="Compare two prompt versions VA and VB and enforce eval_gate",
    )
    parser.add_argument("--report-out", type=Path, default=None)
    parser.add_argument("--mock", action="store_true", help="Use deterministic offline mock client")
    parser.add_argument("--no-strict-tool-hash", action="store_true")
    parser.add_argument("--verify-holdout-hash", action="store_true")
    args = parser.parse_args()

    if args.verify_holdout_hash:
        verify_holdout_hash(args.thresholds)
        return

    strict_hash = not args.no_strict_tool_hash

    if args.compare:
        try:
            run_comparison(
                registry_path=args.registry,
                thresholds_path=args.thresholds,
                version_a=args.compare[0],
                version_b=args.compare[1],
                dataset_paths=args.dataset,
                report_out=args.report_out,
                use_mock=args.mock,
                strict_tool_hash=strict_hash,
            )
        except EvalGateError as exc:
            raise SystemExit(f"FAIL: {exc}") from exc
        return

    thresholds_cfg = yaml.safe_load(args.thresholds.read_text(encoding="utf-8"))
    manager = PromptManager(args.registry, strict_tool_hash=strict_hash)
    target_version = args.version or manager.registry.active
    pv = manager.get_version(target_version)
    rendered_sys = manager.render_system_prompt(pv)
    rows = load_dataset_rows(args.dataset)
    client: AnthropicToolClient | MockToolClient = (
        MockToolClient(model=pv.model, tool_schema_hash=pv.tool_schema_hash)
        if args.mock
        else AnthropicToolClient(
            model=pv.model,
            max_tokens=pv.max_tokens,
            temperature=pv.temperature,
        )
    )
    report = evaluate_version(
        prompt_ver=pv,
        rendered_system_prompt=rendered_sys,
        rows=rows,
        client=client,
    )
    violations = check_thresholds(report=report, thresholds_cfg=thresholds_cfg)
    payload = {
        "run_type": "step6_single_version_eval",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "datasets": [str(p) for p in args.dataset],
        "violations": violations,
        "report": report,
    }
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(
        f"Eval {target_version} | acc={report['overall_accuracy']:.2%} "
        f"pri_acc={report['priority_accuracy']:.2%} "
        f"parse_errors={report['schema_parse_errors']} "
        f"p95={report['p95_latency_ms']}ms violations={len(violations)}"
    )


if __name__ == "__main__":
    main()
