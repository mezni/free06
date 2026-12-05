# Idempotency: AI Ticket Classifier v3.2

## 1. Core Invariants

**Tenant & Key Scope:** Idempotency keys are scoped strictly to `(tenant_id, idempotency_key)`. Keys older than 24 hours are treated as new requests.

**Permanent Payload Binding:** Every key is bound to `request_hash` (SHA-256 of canonicalized request payload) from its first request across all states (`in_progress`, `completed`, `failed_retryable`, `failed_terminal`). Reusing a key with a different payload always returns 422 `idempotency_key_payload_mismatch`.

**Replay Isolation:** Replaying a completed request returns the stored post-policy response with HTTP header `Idempotent-Replayed: true`. It never imports or executes the classification pipeline or policy layer.

**No Completed Status for Fallbacks:** Any `source="fallback"` outcome (llm_timeout, llm_error, invalid_output, or deadline exceeded) is never cached and never stored as completed; it records `failed_retryable` (subject to retry limit `attempts < 3`).

**Attempt Auditability:** Every execution attempt is recorded in `idempotency_attempts`.

---

## 2. State Machine Diagram

```text
                           first request
                           (none) ─────────────────────────► in_progress (lease 30 s)
                                        │      │       │
                              success ─────┘      │       └── lease expired
                                     ▼                │               │
                               completed              │ retryable     │
                                                    │ fallback      │
                                                    ▼               ▼
                                              failed_retryable ◄───┘
                                                     │      │
                                            same payload, CAS │      │ attempts >= 3
                                             attempts + 1          ▼      ▼
                                               in_progress  failed_terminal

   Any status + different payload: unchanged, 422.
   in_progress + concurrent same payload: unchanged, 409 + Retry-After.
```

---

## 3. State Transition & HTTP Response Table

| Current State | Payload Match | Condition / Concurrency | Action & Next State | HTTP Status & Headers / Body |
|---|---|---|---|---|
| `(none)` or age > 24h | N/A (new) | — | Insert record (`attempts=1`, `lease_expires_at=now+30s`); Run pipeline -> `in_progress` | 200 on success (or fallback body on retryable failure) |
| Any non-null state | Mismatch (`request_hash` differs) | Any state | State unchanged; do not run pipeline | 422 (code: "idempotency_key_payload_mismatch") |
| `in_progress` | Match | Lease active (`lease_expires_at > now`) | State unchanged; do not run pipeline | 409 with `Retry-After` header |
| `in_progress` | Match | Lease expired (`lease_expires_at <= now`) | Transition to `failed_retryable` (or CAS directly to `in_progress` with `attempts + 1` if `attempts < 3`; else `failed_terminal`) | 200 on retry success, 409 if another worker wins CAS, or terminal fallback |
| `completed` | Match | Stored final response exists | State unchanged; no pipeline, no policy | 200 with stored JSON + `Idempotent-Replayed: true` |
| `failed_retryable` | Match | `attempts < 3`, atomic CAS (`status == failed_retryable`) succeeds | Set `status = in_progress`, `attempts = attempts + 1`, new 30 s lease; run pipeline | 200 with new result (or fallback if retry fails) |
| `failed_retryable` | Match | Concurrent worker wins CAS | State unchanged | 409 with `Retry-After` header |
| `failed_retryable` or `failed_terminal` | Match | `attempts >= 3` | Ensure `status = failed_terminal`; no pipeline | 200 returning last stored fallback response |