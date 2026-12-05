# User Guide: AI Ticket Classifier v3.2

## 1. Signing In & Submitting a Ticket

Sign in to the User App (`apps/user_app`) via OIDC. All ticket actions are automatically scoped to your tenant and account.

Open **Submit Ticket** (`1_submit.py`), fill in the ticket subject/body (and optional order/thread context), and submit using the form.

Each form submission—and each edit to a submission—generates a fresh Idempotency-Key automatically so accidental double-clicks or retries do not create duplicate tickets, while intentional edits are never blocked by a payload mismatch.

For bulk submissions, use **Batch Upload** (`3_batch_upload.py`), which dispatches an async job with per-item idempotency keys and polls until completion.

## 2. Reading Your Result Card & Badges

After classification (typically under 1.5 s p95), **My Tickets** (`2_my_tickets.py`) and the result card display:

- **Category & Priority**: Assigned queue (refund, shipping, billing, technical, account, or other) and urgency (low, normal, high, urgent).

- **Order ID & Lookup Flag**: Detected `order_id` (if present) and `needs_order_lookup` indicator. Note that order IDs are protected during preprocessing while sensitive personal data (such as credit card numbers verified via Luhn, emails, and phone numbers) is redacted before processing.

- **Human Review Badge** (`needs_human_review`): Indicates whether policy or a fail-safe fallback (`source="fallback"`, `category="other"`) routed the ticket for human inspection.

- **Provenance Metadata**: Shows `source` (cache, rules, llm, fallback) and `prompt_version` / `policy_version` for traceability.

## 3. Flagging a Wrong Result ("Looks Wrong")

If a classification looks inaccurate:

Open the ticket in **My Tickets** and click **Looks Wrong / Flag Result**.

Provide the expected category/priority and a brief note, then submit (`POST /feedback`).

Your feedback enters the pending corrections queue for a reviewer or admin to audit—it does not immediately alter live model behavior until approved.