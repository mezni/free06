# PII Policy: AI Ticket Classifier v3.2

## 1. Scope & Core Rule

All incoming support tickets pass through `src/ticket_classifier/preprocess/pipeline.py` prior to rules evaluation, memory lookup, cache lookup, LLM inference, and application logging. Raw unredacted text is never sent to the LLM provider, never used in Redis cache keys, and never emitted to application logs.

## 2. Redaction Rules & Order of Operations

Preprocessing executes in a strict deterministic sequence to prevent regex collisions:

### Step 1: Clean (cleaning.py)
Normalize whitespace, control characters, and Unicode encoding without altering semantic tokens.

### Step 2: Extract & Protect Order IDs (order_ids.py)
Match known order identifier patterns (e.g., `ORD-\d+` / tenant order formats), record the extracted primary `order_id`, and replace occurrences in the working text with non-PII placeholder tokens (e.g., `[ORDER_ID_1]`).

**Why first:** Long numeric order IDs can otherwise match phone-number or candidate card-number patterns and be destroyed before extraction.

### Step 3: Redact PII (pii.py)

**Payment Cards:** Detect 13–19 digit candidates (allowing spaces/hyphens), verify via the Luhn checksum, and replace valid card numbers with `[REDACTED_CARD]`. Non-Luhn numbers (such as timestamps, error codes, or protected order tokens) are preserved.

**Email Addresses:** Match RFC-style email patterns and replace with `[REDACTED_EMAIL]`.

**Phone Numbers:** Match international and North American phone patterns and replace with `[REDACTED_PHONE]`.

### Step 4: Restore Order IDs & Detect Language (order_ids.py, language.py)
Restore protected order ID tokens back into the sanitized text so rules, memory, and the LLM see exact order references alongside `[REDACTED_*]` placeholders, then detect language.

## 3. Storage & Exposure Matrix by Surface

| Surface | Text Form | Stored / Sent | Additional Controls |
|---|---|---|---|
| Anthropic LLM API (Primary & Shadow) | Preprocessed text (order IDs preserved, PII redacted) + redacted/delimited memory block | Sent over TLS; zero-retention / API data-usage terms verified prior to production data | |
| Redis Cache (cache.py) | Preprocessed (PII-redacted) text used in composite key hash and cached payload | Scoped by `tenant_id`; tracked in per-customer index for delete-on-request | |
| Application Logs (observability/logging.py) | No ticket body text; structured JSON metadata only (ticket_id, tenant_id, stage latencies, hashes, counts) | Automated redaction/allowlist filter on log formatter | |
| PostgreSQL (tickets, shadow_results, corrections) | shadow_results stores redacted text only; tickets stores sanitized text (and encrypted/restricted raw text if retained per tenant policy) | Tenant-scoped queries; subject to retention TTL and delete-on-request | |
| Admin UI (admin_app) | Redacted text displayed by default across review queue, disagreements, and audit views | Explicit "Reveal Raw Text" action requires admin role and writes an immutable entry to audit (`action="reveal_raw_text"`, `actor_id`, `ticket_id`, `timestamp`) | |