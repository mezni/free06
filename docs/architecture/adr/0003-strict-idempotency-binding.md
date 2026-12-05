# ADR-0003: Permanently Bind Idempotency Keys to First Request Payload and Isolate Replays from Policy

**Status:** Accepted

**Context:** Retrying clients (network timeouts, Streamlit form double-submits, batch workers) send duplicate POST /classify requests. Conversely, buggy clients may accidentally reuse an Idempotency-Key with an edited ticket body, or operators may update policy thresholds between an original request and a client retry.

**Decision:** Scope keys by `(tenant_id, Idempotency-Key)` for 24 hours and bind each key permanently to the `request_hash` of the initial request across all states (`in_progress`, `completed`, `failed_retryable`, `failed_terminal`). Any payload mismatch returns `422 idempotency_key_payload_mismatch`. Replays of completed keys return the exact stored post-policy JSON with `Idempotent-Replayed: true` without importing or executing the pipeline or policy layer. Fallbacks store `failed_retryable` (up to `attempts < 3`, CAS-guarded) and are never marked completed.

**Consequences:**

- **Positive:** Guarantees strict HTTP replay semantics, prevents silent data corruption when payloads change, and allows transient LLM failures (`failed_retryable`) to recover cleanly on client retry.

- **Negative:** Clients editing a submitted ticket must generate a fresh Idempotency-Key (enforced in Streamlit via `st.form` key rotation).