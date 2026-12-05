# Data Model: AI Ticket Classifier v3.2

## 1. Tenant Scoping & Structural Enforcement

Every tenant-owned table includes `tenant_id` (UUID or string key, indexed, non-null) and participates in composite foreign keys `((tenant_id, parent_id))` where applicable so cross-tenant foreign-key links are structurally impossible.

**Single shared query helper (`tenancy.py`):** All SQLAlchemy/repository queries and memory/cache calls take an explicit `tenant_id` parameter and apply tenant scoping through one shared helper (`scope_query(stmt, tenant_id)` / `TenantStore`).

**No unscoped store methods:** Repository/store methods omit default `tenant_id` values and raise or fail in unit/adversarial tests (`tests/adversarial/test_tenant_isolation.py`) if called without a `tenant_id`.

**Dialect portability:** Models use standard SQLAlchemy types compatible with PostgreSQL (production, managed via Alembic migrations in `db/migrations/`) and SQLite (local/dev testing).

---

## 2. Entity Relationship Overview

```text
tenants (1) ────< tickets (N) ────< results (N)
   │                   │                 │
   │                   │                 └────< shadow_results (N)
   │                   │
   │                   └────< corrections (N)
   │
   ├──< idempotency (N) ────< idempotency_attempts (N)
   ├──< users (N)
   └──< audit (N)
```

---

## 3. Tables & Key Columns

### tickets

Stores incoming support ticket records and sanitized text.

**Primary Key:** `(tenant_id, ticket_id)` (with `ticket_id` unique)

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | not null | indexed |
| `ticket_id` | not null | unique |
| `customer_id` | nullable | indexed for retention & delete-on-request |
| `thread_id` | nullable | indexed for thread memory |
| `text_redacted` | not null | PII-redacted text with protected order IDs |
| `text_raw` | nullable | governed by PII & retention policy; never logged |
| `detected_language` | not null | |
| `extracted_order_id` | nullable | |
| `created_at` | not null | |

### results

Stores classification outputs and full version provenance per ticket attempt/evaluation.

**Primary Key:** `(tenant_id, result_id)`

**Foreign Key:** `(tenant_id, ticket_id)` references `tickets(tenant_id, ticket_id)`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `result_id` | — | |
| `ticket_id` | not null | |
| `category` | refund | shipping | billing | technical | account | other |
| `priority` | low | normal | high | urgent |
| `confidence` | float in [0.0, 1.0] | |
| `order_id` | nullable string | |
| `language` | string | |
| `needs_order_lookup` | bool | |
| `needs_human_review` | bool — set by policy layer | |
| `assumptions_json` | JSON list of strings | |
| `source` | cache | rules | llm | fallback |
| `fallback_reason` | llm_timeout | llm_error | invalid_output | null |
| `memory_hash` | string — hash of rendered memory block, or "none" | |
| `prompt_version`, `model_version`, `schema_version`, `policy_version` | strings | |
| `latency_ms` | int | |
| `created_at` | not null | |

### idempotency

Tracks idempotent request lifecycle per `(tenant_id, idempotency_key)` for 24 hours.

**Primary Key:** `(tenant_id, idempotency_key)`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `idempotency_key` | not null | |
| `request_hash` | not null — SHA-256 of canonical request payload, permanently bound for the key's lifetime | |
| `status` | in_progress | completed | failed_retryable | failed_terminal |
| `attempts` | int, default 0 | |
| `lease_expires_at` | nullable timestamp — created_at/updated_at + 30s while in_progress | |
| `response_json` | nullable JSON — stores final post-policy response when completed, or last fallback response on failed_retryable / failed_terminal | |
| `ticket_id` | nullable | |
| `created_at`, `updated_at` | not null | |

### idempotency_attempts

Retains every execution attempt for auditing, debugging retries, and delete-on-request verification.

**Primary Key:** `(tenant_id, attempt_id)`

**Foreign Key:** `(tenant_id, idempotency_key)` references `idempotency(tenant_id, idempotency_key)`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `attempt_id` | — | |
| `idempotency_key` | not null | |
| `attempt_number` | int, 1-indexed | |
| `outcome` | completed | failed_retryable | failed_terminal | lease_expired |
| `fallback_reason` | nullable | |
| `latency_ms` | int | |
| `created_at` | not null | |

### shadow_results

Isolated table for async shadow evaluations; never read by the primary response path.

**Primary Key:** `(tenant_id, shadow_result_id)`

**Foreign Keys:** `(tenant_id, ticket_id)` -> `tickets`, `(tenant_id, primary_result_id)` -> `results`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `shadow_result_id` | — | |
| `ticket_id` | — | |
| `primary_result_id` | not null | |
| `customer_id` | nullable, indexed for delete-on-request | |
| `text_redacted` | not null | |
| `shadow_prompt_version` | not null | |
| `result_json` | not null | |
| `agrees_with_primary` | bool — compares category/priority/review agreement | |
| `latency_ms` | int | |
| `created_at` | not null | |

### corrections

Holds user feedback ("looks wrong") and reviewer/admin corrections from pending audit through approval.

**Primary Key:** `(tenant_id, correction_id)`

**Foreign Key:** `(tenant_id, ticket_id)` -> `tickets`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `correction_id` | — | |
| `ticket_id` | not null | |
| `customer_id` | nullable, indexed for delete-on-request | |
| `status` | pending | approved | rejected |
| `submitted_by` | string | |
| `reviewed_by` | nullable string | |
| `corrected_category` | enum | |
| `corrected_priority` | enum | |
| `notes` | nullable string | |
| `embedding_json` | nullable JSON float list — populated upon approval for correction few-shot retrieval | |
| `created_at`, `reviewed_at` | timestamps | |

### users

Tenant user/reviewer/admin directory mapping identities to roles and tenant access.

**Primary Key:** `(tenant_id, user_id)`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | — | |
| `user_id` | — | |
| `email` / `subject` | not null | |
| `role` | user | reviewer | admin |
| `is_active` | bool, default true | |
| `created_at`, `updated_at` | not null | |

### audit

Append-only audit log for sensitive admin operations (prompt promotion/rollback, config/role changes, raw text reveal, customer delete-on-request).

**Primary Key:** `(tenant_id, audit_id)`

| Column | Type | Constraints |
|---|---|---|
| `tenant_id` | not null | |
| `audit_id` | not null | |
| `actor_id` | not null | |
| `actor_role` | not null | |
| `action` | string — e.g., prompt_promote, prompt_rollback, reveal_raw_text, customer_delete, config_update | |
| `target_type`, `target_id` | strings; customer_delete uses hashed/non-PII reference and row counts, never raw customer PII | |
| `details_json` | JSON object | |
| `created_at` | not null | |

---

## 4. Redis Cache & Customer Index Structure

**Composite Cache Key:** Built from preprocessed_text, `prompt_hash` (model + params + few-shots + tool_schema_hash), `rules_version`, `schema_version`, `tenant_id`, and `memory_hash` ("none" when empty/skipped/errored). `policy_version` is deliberately excluded.

**Per-Customer Index:** Redis set `cache_idx:{tenant_id}:{customer_id}` storing active cache keys for `customer_id` so delete-on-request can evict cached entries immediately, backed by a short Redis TTL as an additional safety net.

---

## 5. Retention & Erasure Summary

| Store / Table | Data Held | Default TTL / Retention | Purge Mechanism |
|---|---|---|---|
| `idempotency` & `idempotency_attempts` | Request hashes, status, cached post-policy response, attempt history | 24 hours (keys > 24 h are treated as new; expired rows purged by retention job) | Scheduled batch delete by `created_at` + immediate delete on customer erasure |
| `tickets` & `results` | Ticket metadata/text, classification output, provenance versions | Configurable per tenant (default 90 days; configurable 30–365 days) | Scheduled retention sweep + immediate delete on customer erasure |
| `shadow_results` | Redacted text, shadow prompt result, `primary_result_id`, agreement flag, latency | 30 days | Scheduled retention sweep + immediate delete on customer erasure |
| `corrections` | Pending and approved correction records + embeddings | Pending: 90 days if unreviewed; Approved: retained while active prompt/corpus uses them, purged on customer erasure | Scheduled sweep for stale pending + immediate delete on customer erasure |
| Memory Stores (thread, customer) | Short-term thread context and per-customer history summaries | Thread: 24 hours; Customer: 30 days (configurable TTL) | Store TTL expiration + immediate delete on customer erasure |
| Redis Cache & Customer Index | Cached pre-policy LLM outputs + per-customer key set | 24 hours (short TTL serves as secondary guarantee) | Explicit key deletion via per-customer index set + TTL fallback |
| PostgreSQL: audit | Immutable security & compliance audit trail (promotions, reveals, deletions) | 365 days (or compliance requirement) | Append-only; customer PII is never written into audit payloads |

**delete-on-request:** Erased immediately on customer delete-on-request across all stores; non-PII completion entry written to audit.