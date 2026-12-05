# Release & Rollback: AI Ticket Classifier v3.2

## 1. Prompt & Policy Release Procedure

### Offline Evaluation & Gate

Run `uv run python evals/run_eval.py --compare <active_version> <candidate_version>` against `golden_set.jsonl` and `dev_set.jsonl` (while keeping `holdout_set.jsonl` frozen and verified by hash in CI). Promotion is blocked if the eval gate fails.

### Review & Confirm in Admin (3_prompt_manager.py)

Inspect the prompt/config diff, eval comparison metrics, and shadow agreement/disagreement data. Require explicit operator confirmation before mutating state; every change writes an entry to audit and `prompts/CHANGELOG.md`.

### Canary Rollout

Route a controlled slice of traffic to canary using deterministic ticket_id hashing (`prompts/router.py`). Each response reports the actual prompt_version served.

### Auto-Revert Guardrail

If canary fallback rate or disagreement rate against primary crosses the configured threshold, the router automatically reverts traffic back to active and logs the revert event.

### Full Promotion

Once canary metrics and latency (p95 < 1.5 s, hard deadline 1.8 s) hold without regressions, promote the candidate to active.

## 2. Rollback Procedure (One-Line / Fast Recovery)

### Fast Rollback

Revert the active version in `prompts/registry.yaml` (or trigger rollback in `3_prompt_manager.py` / `POST /admin/prompts/rollback`) to the last known-good version in one line/action, set canary traffic to 0 if needed, and verify GET /ready and POST /classify responses report the restored prompt_version.

### Policy Rollback

Revert `policy_version` configuration if human-review drift or threshold regressions appear; because `policy_version` is excluded from the Redis cache key, new/cached requests immediately pick up the rolled-back policy thresholds while idempotent replays keep their recorded historical response.