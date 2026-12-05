# Admin Guide: AI Ticket Classifier v3.2

## 1. Prompt Management, Evals & Canary / Rollback (`3_prompt_manager.py`, `4_evals.py`)

**Running Evals**: Launch evaluation jobs from Evals (`4_evals.py`), which run asynchronously via API job polling against `golden_set.jsonl` or `dev_set.jsonl` (with `--compare vA vB` support). `holdout_set.jsonl` remains frozen and hash-checked in CI.

**Promoting a Prompt**: In Prompt Manager (`3_prompt_manager.py`), inspect the artifact/config diff (`system.md`, `fewshots.jsonl`, `meta.yaml` model/params/`tool_schema_hash`), eval comparison metrics, and shadow agreement/disagreement/drop rates. Promotion is blocked if the eval gate fails, requires explicit confirmation, and logs to audit and `prompts/CHANGELOG.md`.

**Canary & Rollback**: Canary traffic is split deterministically by `ticket_id` hash and auto-reverts if fallback or disagreement rates breach thresholds. To roll back immediately, revert the active version in Prompt Manager / `prompts/registry.yaml` and confirm GET /ready and POST /classify reflect the restored `prompt_version`.

## 2. Monitoring, Memory / Retention & User Config (`5_monitoring.py`, `6_memory_retention.py`, `7_config_users.py`)

**Monitoring** (`5_monitoring.py`): Track per-stage p50/p95/p99 latencies against the 1.8 s deadline (< 1.5 s p95 SLO), `deadline_exceeded`, `memory_skipped`, fallback/review/drift rates, `shadow_dropped`, and cost per 1,000 tickets (variant=primary vs. variant=shadow).

**Memory & Delete-on-Request** (`6_memory_retention.py`): Inspect memory/retention status and run customer Delete-on-Request for `(tenant_id, customer_id)`. Deletion removes matching records across PostgreSQL (`tickets`, `results`, `idempotency`, `idempotency_attempts`, `shadow_results`, `corrections`), memory stores, and Redis per-customer cache index keys, writing a non-PII completion entry to audit.

**Config & Users** (`7_config_users.py`): Adjust tenant policy thresholds, retention settings, or user/reviewer/admin role assignments; all changes are enforced server-side by RBAC and recorded in the audit log.