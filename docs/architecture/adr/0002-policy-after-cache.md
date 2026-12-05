# ADR-0002: Run the Policy Layer After Cache Lookup and Exclude policy_version from Cache Keys

**Status:** Accepted

**Context:** Classification accuracy depends on model/prompt outputs (category, priority, confidence), whereas routing thresholds (needs_human_review cutoffs, category-specific review overrides) change frequently during threshold tuning on dev_set.jsonl or operational incidents.

**Decision:** Exclude `policy_version` from the composite cache key. Every non-replayed request that hits the cache (`source="cache"`) retrieves the raw model classification and executes `policy.py` live before returning and persisting the result, stamping the current `policy_version`.

**Consequences:**

- **Positive:** Operators can adjust confidence thresholds or review rules immediately without flushing Redis or paying for redundant LLM calls, while preserving full `policy_version` provenance on every ticket result.

- **Negative:** Adds ~1–10 ms of synchronous policy evaluation on cache hits; cached payloads must store pre-policy model fields (confidence, raw category, etc.) rather than only post-policy booleans.