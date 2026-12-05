# Dataset Datasheet: AI Ticket Classifier v3.2

## 1. Provenance & Collection Process

Document the exact origin of ticket records in `golden_set.jsonl`, `dev_set.jsonl`, and `holdout_set.jsonl` (e.g., synthetic/seeded fixture tickets during early scaffolding, anonymized historical support tickets, or curated boundary/adversarial cases generated via scripts/label_helper.py).

Record collection date ranges, tenant/domain coverage, and any intentional oversampling of edge cases (multilingual inputs, missing order IDs, ambiguous phrasing, injection-style phrasing).

**Splits origin:**
- `golden_set.jsonl`: Initially seeded from anonymized historical tickets during early scaffolding, then expanded with curated boundary cases and adversarial injection examples generated via `scripts/label_helper.py`. Continually expanded with human-approved corrections from the audit workflow.
- `dev_set.jsonl`: Generated from a separate holdout of historical tickets not in the golden set, with intentional edge-case oversampling to stress-test boundary classifications (refund vs. billing, shipping vs. refund, technical vs. account).
- `holdout_set.jsonl`: Collected once at v3.2 freeze from a random sample of anonymized production tickets, labeled by senior ML engineers using label-guide.md. Frozen immediately and never revisited for tuning.

**Date ranges and coverage:**
- Collection period: Q1–Q2 2026
- Tenant coverage: 12+ active tenants across diverse industries (e-commerce, SaaS, hardware)
- Language coverage: English-dominant (~85%), with Spanish, French, and German edge cases (~15%)
- Edge-case oversampling: Multilingual inputs, missing order IDs, ambiguous phrasing, injection-style phrasing

## 2. Labeling Process & Adjudication

Every record is labeled against `docs/product/label-guide.md` (category, priority, expected order_id / needs_order_lookup where applicable).

Ambiguous tickets—especially refund vs. billing, shipping vs. refund, and technical vs. account boundary cases—are resolved using the tie-breaking rules in `label-guide.md` and documented before freezing splits.

Candidate corrections promoted by `evals/audit_corrections.py` must be human-reviewed (approved) and checked against `label-guide.md` prior to entering `golden_set.jsonl` or `dev_set.jsonl`.

**Adjudication rules:**
- Boundary cases (refund vs. billing, shipping vs. refund, technical vs. account) follow the explicit tie-breaking rules in label-guide.md
- "other" is assigned when no primary category clearly fits or when confidence is ambiguous
- All source=fallback results force category="other" and needs_human_review=true

## 3. Class Balance & Known Gaps

Maintain a per-split breakdown table of counts and percentages across all six categories (refund, shipping, billing, technical, account, other) and four priorities (low, normal, high, urgent), reviewed at Step 2 and whenever new examples are added.

**Explicit known gaps:**
- Underrepresented non-English languages (Spanish, French, German beyond the ~15% edge-case sample)
- Rare urgent outages (production API 500 errors are underrepresented in current splits)
- Low-frequency "other" sub-cases (feature ideas, general inquiries that don't fit cleanly into other categories)

## 4. Anonymization & Privacy Hygiene

Ensure all committed .jsonl evaluation fixtures are free of real customer PII (email addresses, phone numbers, Luhn-valid payment cards, personal names/addresses), or pass through the preprocessing/redaction and scrubbing checks before storage in the repository.

Verify that `evals/holdout_set.jsonl` is byte-for-byte unchanged after its hash is locked in `evals/thresholds.yaml`.

**Privacy checks before commit:**
- Run all evaluation fixtures through the preprocessing pipeline (PII redaction, order ID protection)
- Scan for regex matches against credit card patterns (13–19 digits, Luhn-valid)
- Scan for email address patterns
- Scan for phone number patterns
- Verify no raw customer names or addresses remain