# ADR-0004: Enforce a 50 ms Fail-Open Budget on Memory and Hash the Rendered Prompt Block

**Status:** Accepted

**Context:** Thread context, customer history, and embedding-based correction retrieval can suffer tail-latency spikes or store outages. Furthermore, parallelizing memory and cache lookups would allow stale cache hits when memory context changes, while hashing raw memory scores or timestamps would cause unnecessary cache misses.

**Decision:** Execute memory lookup sequentially before cache lookup with a strict 50 ms timeout. If memory times out, errors, or returns no records, fail open and proceed without memory context. Render retrieved items into a deterministic, token-budgeted delimited block (sorted by ID, excluding timestamps and similarity scores) and compute `memory_hash` from that exact rendered block—defaulting to `"none"` whenever memory is empty, skipped, or errored.

**Consequences:**

- **Positive:** Memory outages never breach the 1.8 s request deadline or trigger fallbacks; empty, timed-out, and errored memory lookups share the exact same `"none"` cache key; prompt cache hit rates remain stable despite floating-point retrieval score jitter.

- **Negative:** Memory lookup adds up to 50 ms to the critical path on non-rule requests and cannot run concurrently with Redis cache lookup.