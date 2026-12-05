# Runbook: AI Ticket Classifier v3.2

## 1. Triage Entry Points & Health Probes

- **GET /health**: Liveness probe only. If failing, restart the api container.
- **GET /ready**: Readiness probe checking PostgreSQL connectivity, Redis connectivity, valid prompts/registry.yaml, and presence of the Anthropic API key (no live LLM call). A /ready failure removes the instance from load-balancer rotation.

**Golden rule**: Never log raw ticket bodies or PII during incident investigation; use ticket_id, tenant_id, request_id, and redacted text only.

## 2. Symptom-to-Action Playbooks

### Fallback Rate Spike (source == "fallback")

**Symptoms**: Rising fallback_rate (llm_timeout, llm_error, or invalid_output), elevated needs_human_review=true, and higher deadline_exceeded counts. Note that fallbacks are never cached and never stored as completed idempotent results (failed_retryable up to attempts < 3).

**Actions**:
- Inspect breakdown by fallback_reason (llm_timeout, llm_error, invalid_output) and prompt_version (active vs. canary).
- If invalid_output spikes right after a prompt or schema change, roll back active prompt or revert canary immediately (see release-rollback.md).
- If llm_timeout or llm_error spikes, check Anthropic API status/rate limits and verify deadline propagation so retries only run when remaining budget (1.8 s total, 1.2 s LLM cap) allows.

### LLM Provider Outage or Degraded Latency

**Symptoms**: Sustained llm_error or llm_timeout > 1.2 s; /ready stays 200 (since /ready only checks key presence), while POST /classify returns 200 with source="fallback", category="other", needs_human_review=true.

**Actions**:
- Confirm rules fast path (rules.py) and cache (cache.py) continue serving eligible requests within the ~140 ms non-LLM worst-case budget.
- Temporarily increase shadow.sample_rate to 0 so background shadow workers do not compete for network sockets or rate limits.
- Notify reviewers/admins that needs_human_review queue volume will rise during the outage; once the provider recovers, clients can retry failed_retryable keys (attempts < 3).

### Redis Down or Unreachable

**Symptoms**: /ready fails Redis check; cache lookups miss/error; per-customer cache index writes fail.

**Actions**:
- Check redis container health and network connectivity from api.
- Verify cache lookup fails open to LLM/rules without crashing /classify, and check memory_hash behavior ("none" when memory/cache lookups degrade).
- Note that delete-on-request relies on the Redis per-customer index plus short TTL—once Redis recovers, verify index consistency and run a targeted retention sweep if needed.

### PostgreSQL Slow or High Lock / Lease Contention

**Symptoms**: Sync persistence (10 ms target) or idempotency state checks slow down; 409 (Retry-After) spikes on in_progress keys or in_progress leases (30 s) expire into failed_retryable.

**Actions**:
- Inspect active queries, connection pool saturation, and locks on idempotency, idempotency_attempts, tickets, and results.
- Verify tenancy.py queries hit indexes on (tenant_id, ...) and no long-running eval or retention batch job is starving OLTP connections.
- Pause or throttle non-urgent async batch/retention jobs (jobs.py, retention.py) until commit latency normalizes.

### deadline_exceeded Rising

**Symptoms**: Requests hitting the 1.8 s hard deadline and forcing fallback.

**Actions**:
- Check per-stage latency histograms (p50, p95, p99) for gateway/validate (30 ms), preprocess (20 ms), rules (10 ms), memory (50 ms hard cap), cache (10 ms), LLM (1.2 s), policy (10 ms), and sync DB (10 ms).
- Verify memory retrieval is strictly capped at 50 ms with fail-open (memory_hash = "none"), and LLM timeout + retry budget never exceeds remaining 1.8 s budget.