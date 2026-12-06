# AI Ticket Classifier v3.2

A multi-tenant support ticket classification system built with FastAPI, Anthropic Claude, and Streamlit interfaces. This system classifies incoming tickets into actionable queues, priority levels, and human-review flags within a 1.8-second hard deadline (p95 < 1.5s).

## Overview

The system separates thin presentation clients (a user Streamlit app and a multi-page admin Streamlit suite) from a single stateless FastAPI service that owns authentication, RBAC, tenant scoping, idempotency, classification orchestration, and persistence. A shared Python client SDK (`client_sdk.py`) is the only transport the UI layer uses.

### Key Features

- **Category Classification**: 6 categories (refund, shipping, billing, technical, account, other) with deterministic tie-breaking rules
- **Priority Levels**: urgent, high, normal, low with clear criteria
- **Latency Budget**: 1.8s hard deadline with per-stage budgets (gateway 30ms, preprocess 20ms, rules 10ms, memory 50ms cap, cache 10ms, LLM 1.2s, policy 10ms, DB 10ms)
- **Idempotency**: Strict (tenant_id, Idempotency-Key) binding with 24h window and permanent payload hash binding
- **Tenant Isolation**: Structural enforcement via tenant-scoped repository and cache/memory keys across DB, cache, memory, and admin endpoints
- **Separate UI Surfaces**: User app plus an admin suite (review queue, monitoring, ops/memory, prompts & evals) behind a dedicated admin gateway
- **Shared Client SDK**: Typed request/response envelopes, error taxonomy (auth, conflict, validation, timeout, server), and admin helpers
- **Shadow & Canary Rollout**: Deterministic ticket hashing, shadow comparisons, live promotion, and instant rollback without redeploy (`rollout.py`)
- **Memory Stores**: Tenant-scoped thread, customer, and approved-correction memory with bounded retrieval
- **Retention & Erasure**: Time-based retention jobs and end-to-end DSAR erasure across DB, cache, and memory with verification (`retention_erasure.py`)
- **PII Redaction**: Deterministic preprocessing (order ID protection, Luhn card check, PII redaction, language detection)
- **Forced Tool Use**: Anthropic SDK calls with Pydantic v2 schema validation
- **Observability**: Request telemetry, per-tenant metrics, cost/latency summaries (`observability.py`)

## Documentation Structure

This project includes the following documentation categories:

### Product Docs (`docs/product/`)
- **brief.md**: Goal, users & roles, success metrics & SLOs, scope & non-goals
- **label-guide.md**: Category taxonomy with definitions, signals, tie-breaking rules, and labeled examples
- **output-contract.md**: JSON output schema (14 fields), field constraints, replay vs. cache rules

### Architecture Docs (`docs/architecture/`)
- **overview.md**: System topology, pipeline stages, latency budget, auxiliary flows
- **data-model.md**: Entity-relationship diagram, 8 table definitions, Redis cache structure, retention summary
- **idempotency.md**: Core invariants, state machine diagram, state transition & HTTP response table
- **adr/**: 6 Architecture Decision Records covering forced tool use, policy-after-cache, strict idempotency binding, memory fail-open, separate apps, and shadow design

### Security Docs (`docs/security/`)
- **threat-model.md**: 7 assets, 4 trust boundaries, 7 threats (T-01 through T-07) with mitigations and verification references
- **pii-policy.md**: Deterministic redaction sequence (clean → protect order IDs → redact PII → restore order IDs + detect language), storage exposure matrix

### ML Evaluation Docs (`docs/ml/`)
- **eval-plan.md**: 3 dataset splits (golden/dev/holdout), strict non-leakage rules, metrics, pass thresholds & CI gate, rules & memory gates
- **dataset-datasheet.md**: Provenance & collection, labeling process & adjudication, class balance & known gaps, anonymization & privacy hygiene
- **prompt-guide.md**: Directory layout & single source of truth, prompt_hash & cache key coupling, semantic versioning, promotion/canary/auto-revert/rollback

### Operations Docs (`docs/ops/`)
- **runbook.md**: Triage entry points (& health probes), symptom-to-action playbooks (fallback spikes, LLM outage, Redis down, PostgreSQL contention, deadline_exceeded)
- **slos-alerts.md**: SLOs (latency p95 < 1.5s, hard deadline 1.8s, stage budgets, fallback rate < 1%, human review rate, shadow drop rate), 9 alert definitions with trigger conditions
- **deployment.md**: Docker compose topology (5 services), environment variables, startup & migration checklist
- **release-rollback.md**: Prompt & policy release procedure, canary rollout, auto-revert guardrail, fast rollback procedure
- **cost-model.md**: Cost formula per 1,000 tickets, how key knobs move unit cost (cache hit rate, rules fast path, memory/few-shots, shadow sampling)

### API Guide (`docs/api/`)
- **guide.md**: OpenAPI vs. behavioral distinction, endpoint overview (public/user, health, admin), idempotency headers/error codes/replay rules table, replay vs. cache hit semantics table

### User/Operator Guides (`docs/guides/`)
- **user-guide.md**: Signing in via OIDC, submitting tickets (auto-generated Idempotency-Key), reading result cards (category, priority, order_id, needs_order_lookup, human review badge, provenance metadata), flagging wrong results
- **reviewer-guide.md**: Working the review queue via admin SSO, privacy defaults (redacted text), correcting tickets & auditing corrections (approve/reject based on label-guide boundary rules)
- **admin-guide.md**: Prompt management, evals & canary/rollback, monitoring (per-stage latencies, drift rates), memory/delete-on-request, config & users (RBAC-enforced adjustments)

## Architecture Highlights

### Classification Pipeline

1. **Idempotency Gate** - Keys scoped by (tenant_id, Idempotency-Key), 24h binding to first request_hash
2. **Validation & Preprocessing** - Text cleaning, order ID protection, PII redaction (Luhn card validation), language detection
3. **Rules Fast Path** - Deterministic rules (rules_version), skips memory and cache on match
4. **Memory Lookup** - 50ms hard cap, fail-open, deterministic prompt block rendering, memory_hash computation
5. **Cache Lookup** - Redis composite key (excludes policy_version), per-customer index for delete-on-request
6. **Prompt Resolution & LLM** - Forced tool_choice, Pydantic v2 schema validation, 1.2s timeout, fail-safe fallback
7. **Policy Layer** - Runs on every new classification, confidence thresholds, review rules, policy_version stamping
8. **Sync Persistence & Async Side Effects** - Ticket/result/write, audit logs, metrics, cache entries, shadow evaluations

### Latency Budget (per-stage)

| Stage | Budget | Behavior |
|---|---|---|
| Gateway + validate | 30 ms | Reject invalid payloads (422) |
| Preprocess | 20 ms | Abort to fallback if deadline exceeded |
| Rules fast path | 10 ms | Skip memory/cache on hit; continue on miss |
| Memory lookup | 50 ms (hard cap) | Fail open (memory_hash = "none") |
| Cache lookup | 10 ms | Fail open as cache miss |
| LLM call | 1.2 s timeout | Retry only if remaining budget allows; else fallback |
| Policy layer | 10 ms | Always runs on new classifications |
| Persistence (sync) | 10 ms | Ticket + result + idempotency update; rest async |
| **Total hard deadline** | **1.8 s** | Fallback with category="other", needs_human_review=true |
| **Worst-case non-LLM overhead** | **~140 ms** | Rules hit skips memory and cache entirely |

### Trust Boundaries

- **End User / Browser → Reverse Proxy / API Gateway**: Untrusted external input; TLS, rate limiting, OIDC/SSO token validation, network-level access restrictions on /admin routes
- **Streamlit Clients → FastAPI Backend**: Treated as untrusted thin presentation layers; FastAPI re-validates JWT/OIDC claims, RBAC roles, tenant_id, and Idempotency-Key on every request
- **Classification Pipeline → Anthropic LLM API**: External third-party subprocessor; only preprocessed, PII-redacted text crosses boundary; tool outputs validated strictly against Pydantic v2 schemas
- **Tenant Boundary (tenant_id)**: Logical multi-tenant boundary enforced by tenant-scoped repository queries and tenant-prefixed cache/memory keys across DB, cache, memory, and admin endpoints

### Idempotency State Machine

```text
(first request, none) ──────► in_progress (lease 30s)
   │                      │      │       │
 success ─────────────────┘      │       └── lease expired
    ▼                │               │
completed                    │ retryable │
                              │ fallback  │
                              ▼         ▼
                        failed_retryable ◄───┘
                               │      │
                       same payload, CAS │      │ attempts >= 3
                        attempts + 1          ▼      ▼
                          in_progress  failed_terminal

Any status + different payload: unchanged, 422.
in_progress + concurrent same payload: unchanged, 409 + Retry-After.
```

### Category Taxonomy & Tie-Breaking Rules

| Category | Definition | Typical Signals | Boundary Rule |
|---|---|---|---|
| **refund** | Reverse charge, return for money back | "refund", "money back", "charged twice" | Refund vs. Billing: Money back → refund; Ask for invoice/cycle change → billing |
| **shipping** | Delivery status, transit, tracking | "tracking", "arrived late", "lost package" | Shipping vs. Refund: Late/lost/damaged → shipping; Demand money back → refund |
| **billing** | Invoices, receipts, tax, plan pricing | "invoice", "receipt", "why was I billed", "update card" | Billing vs. Account: Charges/invoices → billing; Login/access/profile → account |
| **technical** | Product/service bugs, errors, outages | "500 error", "crashes", "bug", "not loading" | Technical vs. Account: System error during use → technical; Credentials/access blocked → account |
| **account** | Identity, authentication, login/MFA | "locked out", "reset password", "2FA", "change email" | Account vs. Billing: Login/access/profile → account; Invoice/charge → billing |
| **other** | General inquiries, feedback, spam, ambiguous | "just saying hi", "feature idea", vague notes | Fail-safe: No primary category fits → other; source=fallback always forces category="other", needs_human_review=true |

### Priority Levels

| Priority | Definition | Criteria |
|---|---|---|
| **urgent** | Severe operational/financial impact | Production outage/data loss, security compromise, high-value payment error with immediate deadline |
| **high** | Major friction, time-sensitive | Core feature broken with workaround, overdue/failed shipment needed soon, disputed charge needing prompt resolution |
| **normal** | Standard support request with SLA | Routine refund/return, standard shipping status check, invoice copy, normal account/profile update |
| **low** | Non-urgent inquiry, cosmetic issue | General questions, minor UI/cosmetic bug, future/non-urgent request |

## Security Highlights

### Threats & Mitigations

| Threat | Mitigation |
|---|---|
| T-01: Prompt Injection | Ticket text and memory as delimited data blocks; enforce tool_choice with Pydantic v2 schema; deterministic policy after LLM output |
| T-02: Cross-Tenant Leakage | Route all store operations through tenant-scoped repository methods; embed tenant_id in Redis/cache keys; reject store methods lacking tenant argument |
| T-03: Memory Poisoning | Feedback enters pending queue only; promotion to approved memory requires admin audit; tenant-scoped, token-budgeted retrieval with 50ms fail-open |
| T-04: Admin Privilege Takeover | Separate admin_app container behind SSO + network ACLs; server-side RBAC on every /admin/* route; log all admin mutations |
| T-05: PII Exposure | Deterministic preprocessing before LLM/cache/logging; structured JSON logger strips raw fields; masked by default in Admin UI |
| T-06: Idempotency Replay Abuse | Bind (tenant_id, idempotency_key) permanently to first request_hash; 422 on mismatch; 30s lease + CAS on failed_retryable |
| T-07: Shadow Resource Exhaustion | Bounded async queue; drop immediately (shadow_dropped + 1) when full; 5s shadow worker timeout; isolated writes to shadow_results |

### PII Redaction Sequence

1. **Clean** - Normalize whitespace, control characters, Unicode encoding
2. **Extract & Protect Order IDs** - Match patterns (ORD-\d+), replace with placeholder tokens [ORDER_ID_1]
3. **Redact PII** - Payment cards (Luhn-valid 13-19 digits → [REDACTED_CARD]), emails (RFC-style → [REDACTED_EMAIL]), phone numbers (international/NA → [REDACTED_PHONE])
4. **Restore Order IDs + Detect Language** - Restore protected tokens; detect language

All raw unredacted text is never sent to the LLM provider, never used in Redis cache keys, and never emitted to application logs.

## ML Evaluation Highlights

### Dataset Splits

- **golden_set.jsonl**: Prompt tuning (iterative drafting/revision)
- **dev_set.jsonl**: Threshold & policy tuning (without over-fitting to golden)
- **holdout_set.jsonl**: Frozen final verification only (SHA-256 hash verified in CI)

### Non-Leakage Rules

- Approved corrections may enter golden_set.jsonl or dev_set.jsonl—never holdout_set.jsonl
- Prompts/policy rules never tuned against holdout_set.jsonl error slices
- holdout hash locked in thresholds.yaml; CI fails if hash differs

### Prompt Versioning (vX.Y.Z)

- **Patch** (v1.0.x): Wording clarifications, formatting fixes, fewshots tweaks
- **Minor** (v1.x.0): Material instruction updates, boundary-rule refinements, meta.yaml parameter changes
- **Major** (vx.0.0): Breaking alignment changes with schema_version or major taxonomy shifts

### Canary & Auto-Revert

- Traffic routed deterministically by ticket_id hash
- Auto-revert if canary fallback rate or disagreement rate crosses threshold
- Rollback via one-line registry/config change

## Operations Highlights

### SLOs & Alerts

- **Endpoint latency (p95)**: < 1.5s
- **Hard deadline**: 1.8s (any request exceeding aborts to fail-safe fallback)
- **Worst-case non-LLM path**: ~140ms
- **Fallback rate**: < 1% steady state (0% ideal)
- **Human review rate**: Within tenant/policy band
- **Shadow drop rate**: Bounded (monitored), never delays primary

### 9 Alert Types

1. Readiness (GET /ready fails > 1 min)
2. Latency SLO (POST /classify p95 >= 1.5s or deadline_exceeded spikes > 5 min)
3. Fallback Rate Spike (source=="fallback" rate exceeds threshold > 5 min, split by fallback_reason and prompt_version)
4. Canary Auto-Revert (fallback or disagreement rate crosses threshold)
5. Review Rate Drift (needs_human_review rate shifts outside baseline/policy band)
6. Shadow Queue Drops (shadow_dropped counter rises above threshold)
7. Cost Creep (spend per 1,000 tickets or daily token/LLM cost exceeds budget)
8. [and 9 more covering DB, Redis, prompts, shadow, cost]

### Deployment

- **5 services**: postgres, api, user-ui, admin-ui, admin-gateway (nginx reverse proxy with an isolated admin network)
- **Docker targets**: `api`, `user-ui`, `admin-ui` multi-stage targets in the root `Dockerfile`
- **Environment variables**: `DATABASE_URL`, `TICKET_API_URL`, `ANTHROPIC_API_KEY`, `OIDC_SIGNING_SECRET`, `OIDC_EXPECTED_ISSUER`/`OIDC_EXPECTED_AUDIENCE` (optional), `TOTAL_DEADLINE_MS=1800`, `LLM_TIMEOUT_MS=1200`, `MEMORY_TIMEOUT_MS=50`, `ADMIN_BIND_IP`, `ADMIN_SSO_REQUIRED`
- **Cache**: in-memory composite cache by default; `CACHE_BACKEND`/`REDIS_URL` select a Redis-backed deployment
- **Alembic migrations**: `alembic/versions/` for PostgreSQL schema evolution

### Release & Rollback

- **Eval gate**: `--compare vA vB` against golden/dev sets before promotion
- **Canary rollout**: Deterministic ticket_id hashing, auto-revert on threshold breach
- **Fast rollback**: One-line revert in prompts/registry.yaml or via the admin prompts & evals UI
- **Policy rollback**: Excluded from the composite cache key; new/cached requests immediately pick up rolled-back thresholds

### Cost Model per 1,000 Tickets

$$\text{Cost}_{1000} = 1000 \times \Big( r_{\text{rules}} \cdot c_{\text{rules}} + r_{\text{cache}} \cdot c_{\text{cache}} + r_{\text{llm}} \cdot c_{\text{llm}} + r_{\text{shadow}} \cdot c_{\text{shadow}} + r_{\text{retry}} \cdot c_{\text{llm}} \Big)$$

- **Higher cache hit rate**: Reduces $r_{\text{llm}}$ directly
- **Rules fast path share**: High-precision rules cut latency (~140ms worst-case) and LLM spend
- **Memory & few-shots**: Increases input tokens per LLM call; only ship when eval accuracy improves within latency/cost budgets
- **Shadow sampling (shadow.sample_rate)**: Scales background LLM spend linearly; lower to 0 during provider incidents or budget creep

## Getting Started

1. **Install dependencies**: `make sync` (runs `uv sync --group dev`), or `pip install -e ".[dev]"`
2. **Configure environment**: `cp .env.example .env` and fill in secrets (`ANTHROPIC_API_KEY`, `POSTGRES_PASSWORD`, `OIDC_SIGNING_SECRET`, etc.)
3. **Run database migrations**: `uv run alembic upgrade head` against your `DATABASE_URL`
4. **Start services**: `make up` (runs `docker compose up -d --build`)
5. **Verify health**: `curl http://localhost:8000/health` and `curl http://localhost:8000/ready` (both should return 200)
6. **Access apps**: user UI at http://localhost:8501; admin UI through the nginx gateway at http://localhost:8502 (bound to `ADMIN_BIND_IP`, default `127.0.0.1`)

### Running Tests & Checks

```bash
make test           # uv run pytest (unit, integration, security, ui)
make lint           # ruff check + format check
make eval-holdout   # verify holdout hash and run eval scaffold
make check          # lint + test + eval-holdout
```

Test suites live under `tests/unit/`, `tests/integration/`, `tests/security/`, and `tests/ui/`.
Use `make down` to stop the stack and `make logs` to tail service logs.

## Project Structure

```text
ticket-classifier/
├── docs/
│   ├── product/                 # brief, label guide, output contract
│   ├── architecture/            # overview, data model, idempotency, adr/0001-0006
│   ├── security/                # threat model, PII policy
│   ├── ml/                      # eval plan, dataset datasheet, prompt guide, reports/
│   ├── ops/                     # runbook, SLOs/alerts, deployment, release/rollback, cost
│   ├── api/guide.md             # API behavior & idempotency guide
│   └── guides/                  # user, reviewer, admin guides
├── src/ticket_classifier/
│   ├── api/
│   │   ├── app.py               # FastAPI entry point, create_app(), routes
│   │   ├── admin_routes.py      # Admin routes (RBAC, policy, tenant scoping)
│   │   └── idempotency.py       # Idempotency manager & store
│   ├── apps/                    # Streamlit presentation layer
│   │   ├── user_app.py          # Ticket submission & feedback
│   │   ├── admin_review_app.py  # Review queue & corrections audit
│   │   ├── admin_monitoring_app.py
│   │   ├── admin_ops_app.py     # Memory/delete-on-request operations
│   │   └── admin_prompts_evals_app.py
│   ├── db/
│   │   ├── models.py            # SQLAlchemy ORM models
│   │   └── repository.py        # Tenant-scoped persistence repository
│   ├── preprocess/              # cleaning, order IDs, PII redaction, language
│   ├── llm/                     # Anthropic client & forced-tool schema
│   ├── prompts/                 # Prompt registry manager & models
│   ├── auth.py                  # OIDC/HS256 verification, RBAC, tenant scoping
│   ├── schemas.py               # Pydantic v2 models (SCHEMA_VERSION = "3.2.0")
│   ├── client_sdk.py            # Shared typed API client for the UIs
│   ├── rules.py                 # Deterministic rules fast path
│   ├── memory.py                # Memory lookup with 50ms fail-open cap
│   ├── memory_stores.py         # Thread / customer memory stores
│   ├── correction_memory.py     # Approved-correction memory
│   ├── cache.py                 # Composite cache service & backends
│   ├── policy.py                # Policy layer (thresholds, review rules)
│   ├── resilience.py            # Stage budgets, fallbacks
│   ├── rollout.py               # Shadow/canary rollout controller
│   ├── retention_erasure.py     # Retention jobs & DSAR erasure verification
│   ├── observability.py         # Telemetry, metrics, cost summaries
│   └── security.py              # Security helpers
├── tests/
│   ├── unit/                    # Module-level tests
│   ├── integration/             # API, persistence, retention flows
│   ├── security/                # RBAC and adversarial regression suites
│   └── ui/                      # Streamlit page harness/AppTest smoke tests
├── alembic/versions/            # PostgreSQL migrations
├── deploy/admin-nginx.conf      # Admin gateway reverse proxy config
├── evals/                       # golden/dev/holdout sets, thresholds, runner
├── prompts/                     # registry.yaml + classify/vX.Y.Z prompts
├── Dockerfile                   # Multi-stage api / user-ui / admin-ui targets
├── docker-compose.yml           # postgres, api, user-ui, admin-ui, admin-gateway
├── Makefile                     # sync, lint, test, eval, up/down/logs
└── pyproject.toml
```