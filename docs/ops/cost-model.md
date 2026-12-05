# Cost Model: AI Ticket Classifier v3.2

## 1. Cost Drivers & Formula per 1,000 Tickets

Total classification cost per 1,000 tickets is driven by how many requests reach the LLM versus resolving on deterministic or cached paths:

$$\text{Cost}_{1000} = 1000 \times \Big( r_{\text{rules}} \cdot c_{\text{rules}} + r_{\text{cache}} \cdot c_{\text{cache}} + r_{\text{llm}} \cdot c_{\text{llm}} + r_{\text{shadow}} \cdot c_{\text{shadow}} + r_{\text{retry}} \cdot c_{\text{llm}} \Big)$$

Where:

- **$r_{\text{rules}}$**: Share of requests handled by the rules fast path (rules.py) — skips memory, cache, and LLM (~0 LLM token cost).

- **$r_{\text{cache}}$**: Share of remaining requests hitting the composite cache (cache.py) — skips LLM token generation, still runs policy (10 ms budget).

- **$r_{\text{llm}}$**: Share of requests invoking the primary LLM (llm/client.py with forced tool use, 1.2 s timeout). Dominated by input tokens (system prompt + few-shots + preprocessed ticket + delimited memory block) and output tokens (structured tool JSON).

- **$r_{\text{shadow}}$**: shadow.sample_rate × primary LLM/evaluated share (subject to bounded queue drops shadow_dropped and 5 s worker timeout).

- **$r_{\text{retry}}$**: Retry rate on failed_retryable (attempts < 3 when remaining deadline permits).

## 2. How Key Knobs Move Unit Cost

- **Higher Cache Hit Rate**: Reduces $r_{\text{llm}}$ directly. Note that changing model, temperature, fewshots.jsonl, tool_schema_hash, rules_version, schema_version, or memory_hash changes the composite cache key and temporarily lowers hit rate; changing policy_version does not bust the cache.

- **Rules Fast Path Share**: High-precision rules for clear, repetitive tickets cut both latency (~140 ms worst-case non-LLM) and LLM spend, provided rules never lower eval accuracy.

- **Memory & Few-Shots**: Adding thread/customer context or top-k (3–5) correction few-shots increases input tokens per LLM call and can alter memory_hash cache keys; only ship memory when eval accuracy improves within latency and cost budgets.

- **Shadow Sampling (shadow.sample_rate)**: Scales background LLM spend linearly with sampled traffic—keep sample_rate conservative in production and lower it to 0 during provider incidents or budget creep.