# Evaluation Plan: AI Ticket Classifier v3.2

## 1. Dataset Splits & Leakage Boundaries

Evaluation uses three distinct JSONL datasets under `evals/`:

- **`evals/golden_set.jsonl` (Prompt Tuning):** Used iteratively while drafting or revising system documents, fewshots.jsonl, and meta.yaml parameters.

- **`evals/dev_set.jsonl` (Threshold & Policy Tuning):** Used to tune confidence cutoffs, human-review rules, and `policy_version` settings without over-fitting prompt wording to the golden set.

- **`evals/holdout_set.jsonl` (Frozen Final Verification Only):** Held strictly untouched during prompt iteration, rule additions, and threshold tuning. Its SHA-256 hash is recorded in `evals/thresholds.yaml` and verified in CI.

### Strict Non-Leakage Rules:

- Approved corrections from `audit_corrections.py` may be added to `golden_set.jsonl` or `dev_set.jsonl`—never into `holdout_set.jsonl`.

- Prompts and policy rules are never tuned against `holdout_set.jsonl` error slices; holdout runs serve solely as an unbiased release verification gate.

## 2. Evaluation Metrics

`evals/run_eval.py` computes and outputs (including via `--compare vA vB` and auto-generated reports under `docs/ml/reports/`):

- Overall category accuracy (and priority agreement / exact-match rate where labeled).
- Per-class precision, recall, and F1 across all six categories (refund, shipping, billing, technical, account, other), especially boundary pairs (refund vs. billing, shipping vs. refund, technical vs. account).
- Confusion matrix across categories.
- Policy & review metrics: Human review rate (`needs_human_review`), fallback rate (`source == "fallback"`), and schema/tool parse error rate (must be 0 on valid tool responses).
- Latency & cost: Per-stage/total latency percentiles (p50, p95, p99) and estimated token/API cost per 1,000 tickets.

## 3. Pass Thresholds & CI Gate

Thresholds and the frozen holdout hash live in `evals/thresholds.yaml`:

- **CI Holdout Integrity Check:** Fails CI immediately if `evals/holdout_set.jsonl` hash differs from the hash recorded in `evals/thresholds.yaml`.

- **Prompt Comparison Gate (`run_eval.py --compare vA vB`):** Wired into `.github/workflows/ci.yml` and required before promoting a candidate prompt version in Admin (`3_prompt_manager.py / 4_evals.py`). Fails the gate if candidate `vB` regresses below `vA` (or below minimum thresholds in `thresholds.yaml`) on overall accuracy, minimum per-class F1, or schema parse errors.

### Rules & Memory Gates:

- Deterministic rules (`rules.py`) must not lower eval accuracy on the eval suite.
- Memory (thread, customer, and correction few-shot retrieval) ships only if accuracy with memory exceeds accuracy without memory within the 50 ms memory budget and 1.8 s overall deadline.