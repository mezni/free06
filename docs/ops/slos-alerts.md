# SLOs & Alerts: AI Ticket Classifier v3.2

## 1. Service Level Objectives (SLOs)

| Metric / Dimension | Target / Budget | Notes |
|---|---|---|
| **End-to-end latency (p95)** | < 1.5 s | Across POST /classify |
| **Hard request deadline** | 1.8 s | Any request exceeding 1.8 s aborts to fail-safe fallback |
| **Worst-case non-LLM path** | ~140 ms | Rules hit skips memory and cache; non-LLM stages sum to 140 ms budget |
| **Stage budgets** | Gateway/validate 30 ms, Preprocess 20 ms, Rules 10 ms, Memory 50 ms (fail-open), Cache 10 ms, LLM 1.2 s, Policy 10 ms, Sync DB 10 ms | Instrumented with variant label (primary vs. shadow) |
| **Fallback rate** | < 1% steady state (0% ideal) | source=fallback forces category="other", needs_human_review=true |
| **Human review rate** | Within tenant/policy band | Tracked for sudden upward or downward drift |
| **Shadow drop rate** | Bounded (shadow_dropped monitored) | Drops occur when bounded shadow queue is full; never delays primary |

## 2. Alert Definitions & Routing

All metrics carry stage/variant labels (variant=primary or variant=shadow, tenant_id, prompt_version, policy_version, source, fallback_reason):

| Alert | Trigger Condition | Severity & Paging |
|---|---|---|
| **Readiness** | Failed GET /ready for > 1 min | Page (On-Call Eng) |
| **Check** | Isolate slow stage (llm vs. memory vs. DB lock contention) | |
| **Latency SLO** | POST /classify p95 >= 1.5 s or deadline_exceeded rate spikes for > 5 min | Page (On-Call Eng) |
| **Isolate** | Slow stage (llm vs. memory vs. DB lock contention) | |
| **Fallback Rate Spike** | source == "fallback" rate exceeds threshold for > 5 min | Page (On-Call Eng) |
| **Split** | Split by fallback_reason (llm_timeout, llm_error, invalid_output) and prompt_version | |
| **Canary Auto-Revert** | Canary fallback or disagreement rate crosses threshold and auto-reverts | Ticket / Alert (Eng + ML) |
| **Review Rate Drift** | needs_human_review rate shifts significantly outside baseline/policy band | Ticket / Alert (ML + Ops) |
| **Shadow Queue Drops** | shadow_dropped counter rises above threshold during active shadow sampling | Ticket / Alert (Eng) |
| **Check** | Check shadow worker concurrency, 5 s shadow timeout, or shadow.sample_rate | |
| **Cost Creep** | Spend per 1,000 tickets or daily token/LLM cost exceeds budget threshold | Ticket / Alert (Eng + FinOps/ML) |
| **Check** | Check cache hit rate, rules hit rate, prompt/model version (meta.yaml), and retry/shadow volume | |