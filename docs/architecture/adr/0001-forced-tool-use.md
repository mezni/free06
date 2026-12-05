# ADR-0001: Use Forced Tool Use with Pydantic-Generated Schemas for LLM Classification

**Status:** Accepted

**Context:** Unconstrained text or prompt-based JSON generation introduces parsing failures, markdown fencing drift, hallucinated enum values, and schema mismatch bugs that degrade latency and reliability under a 1.8 s budget.

**Decision:** Configure all Anthropic SDK classification calls with forced `tool_choice` targeting a single classification tool (`CLASSIFY_TOOL`) whose JSON Schema is generated directly from the Pydantic v2 output contract (`schemas.py`). Hash the generated tool schema into `meta.yaml` (`tool_schema_hash`) and `PromptVersion.prompt_hash`, and validate the returned tool input payload through Pydantic v2 before passing to the policy layer. Any tool-call failure or validation error transitions immediately to `source="fallback"` (`fallback_reason="invalid_output"`).

**Consequences:**

- **Positive:** Eliminates free-text parsing ambiguity, guarantees enum/type alignment between code and prompt contract, and automatically invalidates cache keys when schema fields change.

- **Negative:** Requires keeping the Pydantic schema flat and Anthropic tool-schema compatible; schema changes trigger cache misses across active prompts (intended).