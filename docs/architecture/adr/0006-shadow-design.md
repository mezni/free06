# ADR-0006: Isolate Shadow Evaluations via Bounded Async Queueing and Dedicated Storage

**Status:** Accepted

**Context:** Evaluating candidate prompts on production traffic reveals real-world disagreement rates before canary rollout, but synchronous execution or unbounded background tasks would threaten the 1.8 s SLA, exhaust worker memory under traffic spikes, or pollute production caches and review queues.

**Decision:** Trigger shadow evaluation asynchronously after the primary response is selected, gated by `shadow.sample_rate`. Enqueue jobs onto a bounded in-memory queue drained by a fixed worker pool; when the queue is full, immediately drop the task and increment `shadow_dropped`. Workers execute the shadow prompt against the primary's preprocessed text and rendered memory block with an independent 5 s timeout and write exclusively to `shadow_results` (never touching results, idempotency, Redis cache, or the human review queue), tagging metrics with `variant=shadow`.

**Consequences:**

- **Positive:** Zero latency impact on served requests, bounded memory footprint under load spikes, exact apples-to-apples comparison on identical preprocessed inputs, and complete isolation from customer-facing state.

- **Negative:** Under sustained overload, shadow coverage degrades gracefully via drops rather than backpressure (tracked via `shadow_dropped` alerts).