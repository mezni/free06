# Reviewer Guide: AI Ticket Classifier v3.2

## 1. Working the Review Queue (`1_review_queue.py`)

Sign in to the Admin App (`apps/admin_app`) via SSO over an authorized network path.

Open **Review Queue** to see tickets flagged with `needs_human_review=true`, including low-confidence predictions, policy-triggered reviews, and fail-safe fallback items (`category="other"`).

**Privacy default**: Ticket text is shown in redacted form by default. Only admin users can trigger an explicit **Reveal Raw Text** action, which is recorded in the immutable audit log.

## 2. Correcting Tickets & Auditing Corrections (`2_corrections_audit.py`)

Consult `docs/product/label-guide.md` before changing any label—especially boundary cases (refund vs. billing, shipping vs. refund, technical vs. account) and priority tie-breaking rules.

In **Corrections Audit**, review items submitted via user "looks wrong" flags or queue edits (`status="pending"`):

- **Approve** when the corrected category and priority match the label guide and represent a clean, non-malicious training/few-shot example. Approved items become eligible for correction memory (top-k 3–5 few-shot retrieval) and non-holdout eval candidates (golden or dev only—never `holdout_set.jsonl`).

- **Reject** when the original classification was already aligned with the label guide, the ticket is ambiguous/noisy/adversarial, or the proposed correction violates boundary rules.