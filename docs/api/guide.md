# API Guide: AI Ticket Classifier v3.2

## 1. OpenAPI Reference vs. Behavioral Contract

- **Auto-generated schema (openapi.json)**: Generated from the FastAPI application (`src/ticket_classifier/main.py`) and Pydantic v2 models (`schemas.py`). Do not hand-edit generated OpenAPI schemas.

- **Behavioral rules in this guide**: Covers idempotency headers, state transitions (409 / 422 / replay), replay vs. cache semantics, RBAC/tenant enforcement, and health/readiness endpoints.

## 2. Endpoints Overview

### Public / User Endpoints (`api/public.py`)

- **POST /classify**: Validates ticket input, enforces `(tenant_id, Idempotency-Key)` idempotency, runs the classification pipeline (< 1.5 s p95, 1.8 s hard deadline), persists ticket + result synchronously, and triggers async side effects.

- **GET /tickets & GET /tickets/{ticket_id}**: Retrieves tickets and classifications scoped to `tenant_id` (and caller ownership for role=user).

- **POST /feedback**: Submits a "looks wrong" flag or correction proposal into the pending corrections queue for a ticket within the caller's tenant scope.

### Health Endpoints (`api/health.py`)

- **GET /health**: Liveness check only.

- **GET /ready**: Readiness check verifying PostgreSQL, Redis, a valid `prompts/registry.yaml`, and presence of the Anthropic API key (no live LLM calls).

### Admin Endpoints (`api/admin.py`)

- `/admin/review-queue` (including explicit raw-text reveal with audit logging)
- `/admin/corrections` (approve/reject)
- `/admin/prompts` (diff, eval comparison, shadow agreement, promote/rollback)
- `/admin/evals` (async jobs)
- `/admin/metrics`
- `/admin/memory` (inspect and customer delete-on-request)
- `/admin/config`
- `/admin/users`

## 3. Idempotency Headers, Error Codes & Replay Rules

Every `POST /classify` call requires an `Idempotency-Key` header (scoped per `tenant_id` over a 24-hour window; keys older than 24 h are treated as new):

| Scenario | Behavior |
|---|---|
| **First request** | Inserted as `in_progress` with `request_hash` (SHA-256 of canonical payload) and a 30 s lease (`attempts = 1`). |
| **Completed replay** (200 OK) | Same `(tenant_id, Idempotency-Key)` and same `request_hash` on a completed record returns the stored post-policy JSON with response header `Idempotent-Replayed: true`. It never invokes the pipeline or policy layer. |
| **Payload mismatch** (422 Unprocessable Entity) | Any status (`in_progress`, `completed`, `failed_retryable`, `failed_terminal`) with a different `request_hash` leaves state untouched and returns 422 with error code `idempotency_key_payload_mismatch`. To submit edited content, generate a new `Idempotency-Key`. |
| **Concurrent in-flight request** (409 Conflict) | Same `(tenant_id, Idempotency-Key)` and same `request_hash` while `in_progress` (lease active) returns 409 with a `Retry-After` header. |
| **Retryable failure** (`failed_retryable`) | When an attempt ends in `source="fallback"` (or its 30 s lease expires), it moves to `failed_retryable` (never cached and never completed). A subsequent matching request with `attempts < 3` uses atomic compare-and-set (CAS) to transition to `in_progress` (`attempts + 1`) and re-runs the pipeline; a losing concurrent retry gets 409 with `Retry-After`. Once `attempts >= 3`, state becomes `failed_terminal` and replays return the last stored fallback response. |

## 4. Replay vs. Cache Hit Semantics

| Scenario | Behavior |
|---|---|
| **Idempotent HTTP replay** (`Idempotent-Replayed: true`) | Short-circuits before the pipeline; does not re-run policy even if `policy_version` or thresholds changed. |
| **Cache hit on a new request** (`source: "cache"`) | Runs preprocessing, misses rules, evaluates 50 ms memory (memory_hash), hits Redis/in-memory cache (keyed on preprocessed text, prompt_hash, rules_version, schema_version, `tenant_id`, and `memory_hash`—excluding `policy_version`), and always runs the policy layer to compute `needs_human_review` and stamp `policy_version`. |