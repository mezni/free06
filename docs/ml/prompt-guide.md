# Prompt Guide: AI Ticket Classifier v3.2

## 1. Directory Layout & Single Source of Truth

Each prompt version lives under `prompts/classify/vX.Y.Z/` alongside the global registry and changelog:

- **`prompts/registry.yaml`**: Declares active, canary (with routing weight/hash config and auto-revert thresholds), shadow (with sample_rate), and rollback target.

- **`prompts/CHANGELOG.md`**: Chronological record of every prompt version change and the evaluation comparison that justified it.

- **`prompts/classify/vX.Y.Z/system.md`**: System instructions enforcing data-only treatment of ticket text and memory blocks, plus label taxonomy/priority rules.

- **`prompts/classify/vX.Y.Z/fewshots.jsonl`**: Static/versioned few-shot examples bundled with this prompt version.

- **`prompts/classify/vX.Y.Z/meta.yaml`**: Single source of truth for model, temperature, max_tokens, and tool_schema_hash (generated from the Pydantic v2 classification tool schema).

## 2. prompt_hash & Cache Key Coupling

`PromptVersion.prompt_hash` is computed deterministically from the prompt artifacts and configuration parameters—including:

- `system.md` contents
- `fewshots.jsonl` contents
- `meta.yaml` model name and generation parameters (temperature, max_tokens, etc.)
- `tool_schema_hash`

Because `prompt_hash` feeds the Redis/in-memory cache key, changing the model, temperature, few-shots, or tool schema automatically changes `prompt_hash` and the cache key, preventing stale or mismatched responses from being served.

## 3. Semantic Versioning (vX.Y.Z)

- **Patch (v1.0.x):** Minor wording clarifications, formatting fixes, or fewshots.jsonl tweaks that preserve behavior and pass the eval gate.

- **Minor (v1.x.0):** Material instruction updates, boundary-rule refinements, or meta.yaml parameter adjustments (e.g., model or max_tokens) that change classification behavior and require full eval comparison (`--compare`).

- **Major (vx.0.0):** Breaking alignment changes with schema_version or major taxonomy/contract shifts.

## 4. Promotion, Canary, Auto-Revert & Rollback

**Evaluate First:** Run `evals/run_eval.py --compare <current_active> <candidate>` and inspect per-class F1, confusion matrix, latency, and cost. Promotion is blocked if the eval gate fails.

**Canary Rollout:** Configure canary in `prompts/registry.yaml` (or via Admin Prompt Manager `3_prompt_manager.py` after reviewing diff + eval comparison + confirmation). Traffic is routed deterministically by hashing `ticket_id`, and `prompt_version` is reported on every response.

**Auto-Revert:** If canary fallback rate or disagreement rate crosses configured thresholds, the router automatically reverts traffic back to active (persisting revert state in shared Redis/DB).

**Rollback:** Operators can roll back active to the prior known-good version at any time with a one-line registry/config change or Admin action, recorded in audit and `prompts/CHANGELOG.md`.