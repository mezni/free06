# Output Contract

## 1. JSON Output Schema

Every classification response returned by `POST /classify` (and stored as a ticket result) conforms to this contract:

```json
{
  "category": "refund | shipping | billing | technical | account | other",
  "priority": "low | normal | high | urgent",
  "confidence": 0.0,
  "order_id": "string | null",
  "language": "en",
  "needs_order_lookup": false,
  "needs_human_review": false,
  "assumptions": [],
  "source": "cache | rules | llm | fallback",
  "fallback_reason": "llm_timeout | llm_error | invalid_output | null",
  "prompt_version": "...",
  "model_version": "...",
  "schema_version": "...",
  "policy_version": "..."
}
```

## 2. Field Constraints & Semantics

| Field | Constraints | Semantics |
|---|---|---|
| **category** | Enum in `{"refund", "shipping", "billing", "technical", "account", "other"}`. Must be `"other"` when `source == "fallback"`. | The primary classification of the ticket. |
| **priority** | Enum in `{"low", "normal", "high", "urgent"}`. | The urgency level for the ticket. |
| **confidence** | Float in `[0.0, 1.0]`. Deterministic/rule classifications set an explicit configured confidence; fallbacks use `0.0` (or configured fallback confidence below review threshold). | The model's confidence in the classification, or a deterministic confidence for rule-based paths. |
| **order_id** | Extracted/restored order identifier string or `null` if none present. | The order identifier associated with the ticket, if relevant. |
| **language** | ISO-style language code (e.g., `"en"`) produced by preprocessing language detection. | The detected language of the ticket text. |
| **needs_order_lookup** | Boolean indicating whether downstream/agent workflows should look up `order_id`. `true` when a valid `order_id` is present and relevant to order/refund/shipping context, per policy/extraction. | Controls whether the downstream system should fetch order details. |
| **needs_human_review** | Boolean set by the policy layer on every new classification (including cache hits and rules hits). Always `true` when `source == "fallback"`. | Whether the ticket requires human review. |
| **assumptions** | Array of short strings (`list[str]`, default `[]`). Documenting ambiguities or inferred values. | List of assumptions made during classification. |
| **source** | Enum in `{"cache", "rules", "llm", "fallback"}`: <br>• `cache`: Served from cache on a new request (memory/cache lookup step) and then evaluated by the policy layer. <br>• `rules`: Matched deterministic fast-path rules (skips memory and cache, still runs policy). <br>• `llm`: Produced by the LLM via forced tool use and passed strict schema validation before policy. <br>• `fallback`: Produced when LLM times out, errors, or fails schema validation (or overall deadline is exceeded). Never cached and never recorded as a completed idempotent status. | The source of the classification. |
| **fallback_reason** | Enum in `{"llm_timeout", "llm_error", "invalid_output", null}`. Must be non-null when `source == "fallback"`, and `null` otherwise. | The reason the classification fell back to the fallback path. |
| **prompt_version** | Version identifier of the prompt used (or rules/fallback marker when source is rules or fallback). | The prompt version used for this classification. |
| **model_version** | Model identifier from `meta.yaml` (or non-LLM/fallback identifier when source is rules or fallback). | The model version used for this classification. |
| **schema_version** | Version of this output contract; bumps on breaking schema/enum/type changes. | The version of the output contract schema. |
| **policy_version** | Hash/version of the active policy configuration; stamped after the policy layer runs on every new classification (including cache hits). | The policy configuration version applied to this classification. |

## 3. Replay vs. Cache Rule

| Scenario | Behavior |
|---|---|
| **Idempotent HTTP replay** (`Idempotent-Replayed: true`): | Returns the stored final response from a prior completed request with the same `(tenant_id, Idempotency-Key)` and `request_hash`. Does not run the pipeline or re-run policy. |
| **Cache hit on a new request** (`source: "cache"`): | Skips the LLM call and always runs the policy layer to produce the current `needs_human_review` decision and `policy_version`. |