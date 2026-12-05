# Product Brief: Ticket Classifier

## 1. Goal

Classify incoming multi-tenant support tickets into an actionable queue, priority level, and human-review flag within a 1.8 s hard deadline (p95 < 1.5 s, end-to-end target < 2.0 s), backed by two isolated Streamlit interfaces:

**User App**: Submit tickets, track status/classifications, submit batch uploads, and flag incorrect results.

**Admin App**: Review low-confidence/flagged tickets, audit user/reviewer corrections, manage versioned prompts/canary/shadow settings, inspect eval jobs and metrics, and execute retention/deletion requests.

---

## 2. Users & Roles

- **End User / Submitter** (role: user): Creates and views tickets within their own `tenant_id` (and customer scope), submits feedback ("looks wrong").

- **Reviewer / Ops Admin** (role: reviewer / role: admin): Works the human review queue, approves or rejects candidate corrections into correction memory or eval candidates, views monitoring metrics.

- **ML / Platform Admin** (role: admin): Manages prompt registry (active, canary, shadow, rollback), triggers async eval jobs, configures thresholds/retention/delete-on-request, views audit logs.

---

## 3. Success Metrics & SLOs

| Metric | Target / SLO | Measurement & Notes |
|---|---|---|
| **End-to-end latency (p95)** | < 1.5 s | Measured across `POST /classify` (excluding client network variance) |
| **Hard request deadline** | 1.8 s | |
| **Per-stage budget** | gateway/validate 30 ms, preprocess 20 ms, rules 10 ms, memory 50 ms (fail-open), cache 10 ms, LLM 1.2 s (retry only if budget permits), policy 10 ms, sync DB persist 10 ms | |
| **Worst-case non-LLM path** | ~140 ms | Rules hit skips memory and cache entirely |
| **Classification accuracy** | Tracked on golden, dev, and frozen holdout | Eval gate blocks prompt/threshold regressions; memory ships only if accuracy with memory beats accuracy without it within budget |
| **Human review rate** | Bounded per policy & tenant | Driven by confidence threshold + category=other + policy rules; monitored for drift |
| **Fallback rate** | Near 0% in steady state | Source: fallback is never cached or stored as completed idempotent response |
| **Shadow drop rate** | Bounded (shadow_dropped tracked) | Async queue is bounded and sampled; drops never delay primary responses |

---

## 4. Scope & Non-Goals

### In scope

- Deterministic preprocessing (order ID protection, Luhn card check, PII redaction, language detection)
- Rules fast path
- Tenant-scoped memory (thread, customer, approved corrections)
- Composite cache with per-customer invalidation/TTL
- Forced tool-use LLM classification
- Post-policy evaluation on every new/cache-hit classification
- Idempotent writes
- Shadow/canary evaluation
- Delete-on-request

### Out of scope (v3.2)

- Autonomous ticket resolution/reply sending
- External billing/OMS write mutations
- Cross-tenant analytics or shared caches
- Client-side trust for RBAC/tenant/idempotency
- Running policy on idempotent HTTP replays