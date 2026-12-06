from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from evals.run_eval import EvalGateError, compute_confusion_and_f1, run_comparison
from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH


def _write_prompt_registry(
    root: Path,
    *,
    versions: list[str],
    candidate_system: str = "Classify support tickets accurately.",
) -> tuple[Path, Path]:
    prompts_dir = root / "prompts"
    for idx, ver in enumerate(versions):
        v_dir = prompts_dir / "classify" / ver
        v_dir.mkdir(parents=True, exist_ok=True)
        (v_dir / "meta.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": ver,
                    "model": "claude-sonnet-4-5",
                    "temperature": 0.0,
                    "max_tokens": 384,
                    "tool_schema_hash": TOOL_SCHEMA_HASH,
                }
            ),
            encoding="utf-8",
        )
        sys_text = "Classify support tickets accurately." if idx == 0 else candidate_system
        (v_dir / "system.md").write_text(sys_text, encoding="utf-8")
        (v_dir / "fewshots.jsonl").write_text("", encoding="utf-8")

    registry_path = prompts_dir / "registry.yaml"
    registry_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "1.0",
                "prompt_family": "classify",
                "active": versions[0],
                "rollback": versions[0],
            }
        ),
        encoding="utf-8",
    )

    thresholds_path = root / "thresholds.yaml"
    thresholds_path.write_text(
        yaml.safe_dump(
            {
                "dataset_splits": {
                    "golden": "golden.jsonl",
                    "dev": "dev.jsonl",
                    "holdout": "holdout.jsonl",
                },
                "holdout_integrity": {
                    "algorithm": "sha256",
                    "expected_sha256": "REPLACE_WITH_FROZEN_HOLDOUT_SHA256",
                },
                "eval_gate": {
                    "min_overall_accuracy": 0.80,
                    "max_accuracy_drop_vs_active": 0.01,
                    "min_per_class_f1": 0.50,
                    "max_schema_parse_errors": 0,
                    "max_fallback_rate": 0.02,
                },
            }
        ),
        encoding="utf-8",
    )
    return registry_path, thresholds_path


def _write_sample_dataset(path: Path) -> None:
    rows = [
        {
            "id": "1",
            "ticket_id": "t1",
            "subject": "Refund request",
            "body": "Please refund my order.",
            "order_id": "ORD-1",
            "expected_category": "refund",
            "expected_priority": "normal",
        },
        {
            "id": "2",
            "ticket_id": "t2",
            "subject": "Shipping delay",
            "body": "My shipping package tracking stalled.",
            "order_id": "ORD-2",
            "expected_category": "shipping",
            "expected_priority": "normal",
        },
        {
            "id": "3",
            "ticket_id": "t3",
            "subject": "Invoice",
            "body": "Need my monthly invoice PDF.",
            "order_id": None,
            "expected_category": "billing",
            "expected_priority": "normal",
        },
        {
            "id": "4",
            "ticket_id": "t4",
            "subject": "API 502",
            "body": "API returns 502 error.",
            "order_id": None,
            "expected_category": "technical",
            "expected_priority": "normal",
        },
        {
            "id": "5",
            "ticket_id": "t5",
            "subject": "Login issue",
            "body": "Cannot log in after password reset.",
            "order_id": None,
            "expected_category": "account",
            "expected_priority": "normal",
        },
        {
            "id": "6",
            "ticket_id": "t6",
            "subject": "Hello",
            "body": "Just saying thanks.",
            "order_id": None,
            "expected_category": "other",
            "expected_priority": "normal",
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestEvalHarnessCompare:
    def test_confusion_matrix_and_f1_perfect_match(self) -> None:
        pairs = [
            ("refund", "refund"),
            ("shipping", "shipping"),
            ("billing", "billing"),
            ("technical", "technical"),
            ("account", "account"),
            ("other", "other"),
        ]
        matrix, f1 = compute_confusion_and_f1(pairs)
        assert matrix["refund"]["refund"] == 1
        assert all(score == 1.0 for score in f1.values())

    def test_compare_two_versions_writes_report_and_passes_gate(self, tmp_path: Path) -> None:
        registry_path, thresholds_path = _write_prompt_registry(
            tmp_path,
            versions=["v1.0.0", "v1.1.0"],
        )
        dataset_path = tmp_path / "golden.jsonl"
        _write_sample_dataset(dataset_path)
        report_out = tmp_path / "compare_report.json"

        result = run_comparison(
            registry_path=registry_path,
            thresholds_path=thresholds_path,
            version_a="v1.0.0",
            version_b="v1.1.0",
            dataset_paths=[dataset_path],
            report_out=report_out,
            use_mock=True,
            strict_tool_hash=True,
        )
        assert result["gate_passed"] is True
        assert report_out.is_file()
        saved = json.loads(report_out.read_text(encoding="utf-8"))
        assert saved["deltas"]["overall_accuracy"] == pytest.approx(0.0)

    def test_compare_fails_gate_when_per_class_f1_below_threshold(self, tmp_path: Path) -> None:
        registry_path, thresholds_path = _write_prompt_registry(
            tmp_path,
            versions=["v1.0.0", "v1.2.0"],
        )
        # Tighten min_per_class_f1 to 0.99 so 1/1 = 1.0 passes but any mismatch fails
        cfg = yaml.safe_load(thresholds_path.read_text(encoding="utf-8"))
        cfg["eval_gate"]["min_per_class_f1"] = 0.99
        thresholds_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

        dataset_path = tmp_path / "golden.jsonl"
        # Two rows for 'refund' where mock predicts only 1 -> F1 = 2*1 / (2+1) = 0.6667 < 0.99
        rows = [
            {
                "id": "1",
                "ticket_id": "t1",
                "subject": "Refund 1",
                "body": "Please refund order 1",
                "order_id": None,
                "expected_category": "refund",
                "expected_priority": "normal",
            },
            {
                "id": "2",
                "ticket_id": "t2",
                "subject": "Money back",
                "body": "Give me my money back now",
                "order_id": None,
                "expected_category": "refund",
                "expected_priority": "normal",
            },
        ]
        dataset_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        with pytest.raises(EvalGateError, match="per_class_f1"):
            run_comparison(
                registry_path=registry_path,
                thresholds_path=thresholds_path,
                version_a="v1.0.0",
                version_b="v1.2.0",
                dataset_paths=[dataset_path],
                report_out=None,
                use_mock=True,
                strict_tool_hash=True,
            )
