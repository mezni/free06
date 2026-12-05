# Architecture Overview: AI Ticket Classifier v3.2

## 1. System Topology

The system separates thin presentation clients from a single stateless FastAPI service that owns authentication, RBAC, tenant scoping, idempotency, classification orchestration, and persistence.

```text
   User app (Streamlit)              Admin app (Streamlit)
        │ OIDC login                       │ SSO + admin role
        ▼                                  ▼
   ┌──────────────────────────────────────────────────┐
   │       API gateway / reverse proxy                │
   │   TLS, rate limit, network rules for /admin      │
   └───────────────────┬───────────────────────┬──────┘
                     ▼                        ▼
   ┌─────────────────────┐  ┌────────────────────────┐
   │   Public API        │  │   Admin API            │
   │ POST /classify      │  │ /admin/review-queue    │
   │ GET  /tickets       │  │ /admin/corrections     │
   │ POST /feedback      │  │ /admin/prompts         │
   │ GET  /health        │  │ /admin/evals (jobs)    │
   │ GET  /ready         │  │ /admin/metrics         │
   └────────┬────────────┘  │ /admin/memory          │
            │                └──────────┬──────────┘
            └─────────────────────────────┘
                              RBAC + tenant scope on every request
                              ▼
                   Classification pipeline (2b)
```

### Probes

- **GET /health**: Checks process liveness only.
- **GET /ready**: Verifies Postgres connectivity, Redis connectivity, a valid prompt registry, and presence of the LLM API key without making a live LLM request.

### Tenant Isolation

Every database query and store interface routes through a shared tenant-scoped helper (`tenancy.py`). No store method can execute without an explicit `tenant_id`.

---

## 2. Request & Classification Pipeline

### Idempotency Gate (`api/idempotency.py`)

Keys are scoped by `(tenant_id, Idempotency-Key)` and bound permanently (24-hour window) to the SHA-256 `request_hash` of the first request.

| Status | Payload Match | Behavior |
|---|---|---|
| `completed` | Matched | Returns stored post-policy response with `Idempotent-Replayed: true` (skips pipeline and policy). |
| Any status | Mismatched | `422 idempotency_key_payload_mismatch`. |
| `in_progress` | Matched | `409` with `Retry-After`. |
| `failed_retryable` | Matched | Atomic compare-and-set (CAS) to `in_progress`, increments `attempts`, and re-runs pipeline (or transitions to `failed_terminal` if `attempts >= 3`). |

### Validation & Preprocessing (`preprocess/`)

Validates input bounds, cleans text, extracts and protects order IDs with placeholder tokens, redacts PII (Luhn-checked card numbers, phones, emails), restores order IDs, and detects language.

### Rules Fast Path (`rules.py`)

Evaluates deterministic rules (`rules_version`). On match, skips memory and cache and proceeds directly to the policy layer with `source="rules"`.

### Memory Lookup (`memory/`)

Enforces a **50 ms hard cap** and fails open. Retrieves tenant-scoped thread context, customer history, and top-k (3–5) approved correction few-shots. Renders a deterministic prompt block (sorted by ID, truncated deterministically, timestamps and similarity scores excluded) and computes `memory_hash` (`"none"` if empty, skipped, or errored).

### Cache Lookup (`cache.py`)

Queries Redis (or in-memory backend in dev) using a composite key over preprocessed text, `prompt_hash`, `rules_version`, `schema_version`, `tenant_id`, and `memory_hash`. `policy_version` is excluded from the key.

### Prompt Resolution & LLM (`prompts/`, `llm/`)

Resolves active or deterministic canary prompt (hashed by `ticket_id`) and invokes Anthropic SDK with forced `tool_choice` derived from the Pydantic v2 schema (`CLASSIFY_TOOL`), subject to a **1.2 s timeout** (retried only if remaining request deadline allows). Validates output strictly against Pydantic schemas; timeouts, errors, or invalid outputs produce a fail-safe fallback (`category="other"`, `needs_human_review=true`, `fallback_reason` set).

### Policy Layer (`policy.py`)

Executes on every new classification—including rules, cache, LLM, and fallback—applying confidence thresholds and review rules and stamping `policy_version`.

### Sync Persistence & Async Side Effects

Synchronously writes tickets and results and finalizes the idempotency record (`completed` for non-fallback results; `failed_retryable` for fallbacks, which are never cached). Off the request path, asynchronously writes audit logs, metrics, cache entries + per-customer cache index, and sampled shadow evaluations.

---

## 3. Latency Budget

The pipeline tracks a monotonic deadline of **1.8 s** (p95 < 1.5 s target) across every stage:

| Stage | Budget | Failure / Timeout Behavior |
|---|---|---|
| Gateway + validate | 30 ms | Reject invalid payloads (422) |
| Preprocess | 20 ms | Abort to fallback if deadline exceeded |
| Rules fast path | 10 ms | Skip memory/cache on hit; continue on miss |
| Memory lookup | 50 ms (hard cap) | Fail open (memory_hash = "none") |
| Cache lookup | 10 ms | Fail open as cache miss |
| LLM call | 1.2 s timeout | Retry only if remaining budget allows; else fallback |
| Policy layer | 10 ms | Always runs on new classifications |
| Persistence (sync) | 10 ms | Ticket + result + idempotency update; rest async |
| **Total hard deadline** | **1.8 s** | Fallback with `category="other"`, `needs_human_review=true` |

**Worst-case non-LLM overhead** is approximately **140 ms**.

---

## 4. Auxiliary Flows

### Shadow & Canary (`shadow.py`, `prompts/router.py`)

Shadow traffic is sampled post-response into a bounded async queue (dropping and incrementing `shadow_dropped` when full), runs on the exact preprocessed text and memory block with a **5 s timeout**, and writes exclusively to `shadow_results` with `variant=shadow`. Canary traffic is served live via deterministic `ticket_id` hashing and auto-reverts to active if fallback or disagreement thresholds breach.

### Feedback & Correction Loop

User "looks wrong" flags and admin queue edits enter pending corrections. Approved corrections feed few-shot retrieval memory and non-holdout eval candidates.

### Delete-on-Request (`memory/retention.py`)

Purges `(tenant_id, customer_id)` data across Postgres tables (`tickets`, `results`, `idempotency`, `idempotency_attempts`, `shadow_results`), memory stores, and Redis per-customer cache index keys, recording a tamper-evident audit log entry.