from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from ticket_classifier.llm.client import BaselineAnthropicClient
from ticket_classifier.schemas import TicketIn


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


def load_jsonl(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped:
                rows.append(json.loads(stripped))
    return rows


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def run_baseline(dataset_path: Path, report_out: Path, model: str) -> dict[str, object]:
    rows = load_jsonl(dataset_path)
    client = BaselineAnthropicClient(model=model)

    total = len(rows)
    category_correct = 0
    priority_correct = 0
    parse_errors = 0
    latencies_ms: list[float] = []
    records: list[dict[str, object]] = []

    for row in rows:
        ticket = TicketIn(
            ticket_id=str(row["ticket_id"]),
            subject=str(row.get("subject", "")),
            body=str(row["body"]),
            order_id=row.get("order_id") if isinstance(row.get("order_id"), str) else None,
        )
        res = client.classify_baseline(ticket)
        latencies_ms.append(res.latency_ms)

        if res.parsed is None:
            parse_errors += 1
            pred_cat = None
            pred_pri = None
        else:
            pred_cat = res.parsed.category.value
            pred_pri = res.parsed.priority.value
            if pred_cat == row["expected_category"]:
                category_correct += 1
            if pred_pri == row["expected_priority"]:
                priority_correct += 1

        records.append(
            {
                "id": row["id"],
                "expected_category": row["expected_category"],
                "predicted_category": pred_cat,
                "expected_priority": row["expected_priority"],
                "predicted_priority": pred_pri,
                "latency_ms": round(res.latency_ms, 2),
                "error": res.error,
            }
        )

    summary = {
        "run_type": "step3_baseline_unforced_json",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "dataset": str(dataset_path),
        "model": model,
        "total": total,
        "category_accuracy": round(category_correct / total, 4) if total else 0.0,
        "priority_accuracy": round(priority_correct / total, 4) if total else 0.0,
        "parse_errors": parse_errors,
        "p50_latency_ms": round(percentile(latencies_ms, 50), 2),
        "p95_latency_ms": round(percentile(latencies_ms, 95), 2),
        "results": records,
    }

    report_out.parent.mkdir(parents=True, exist_ok=True)
    report_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(
        f"Baseline recorded -> {report_out} | "
        f"cat_acc={summary['category_accuracy']:.2%} "
        f"pri_acc={summary['priority_accuracy']:.2%} "
        f"parse_errors={parse_errors} "
        f"p95={summary['p95_latency_ms']}ms"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Ticket Classifier evaluation runner")
    parser.add_argument("--thresholds", type=Path, default=Path("evals/thresholds.yaml"))
    parser.add_argument("--dataset", type=Path, default=Path("evals/golden_set.jsonl"))
    parser.add_argument(
        "--report-out",
        type=Path,
        default=Path("docs/ml/reports/baseline_v0.json"),
    )
    parser.add_argument("--model", type=str, default="claude-sonnet-4-5")
    parser.add_argument("--verify-holdout-hash", action="store_true")
    args = parser.parse_args()

    if args.verify_holdout_hash:
        verify_holdout_hash(args.thresholds)
        return

    run_baseline(args.dataset, args.report_out, args.model)


if __name__ == "__main__":
    main()
