# Label Guide

## 1. Category Taxonomy

Every ticket maps to exactly one category enum value:

| Category | Definition | Typical Signals | Boundary & Tie-Breaking Rules |
|---|---|---|---|
| **refund** | Requests to reverse a charge, return an item for money back, or credit a duplicate/erroneous charge back to the payment method | "refund", "money back", "charged twice", "return for credit", "cancel and refund" | **Refund vs. Billing**: If the customer wants money returned or a charge reversed/credited back, choose refund. If they ask why a charge happened, ask for an invoice/statement, or want to change billing cycle/payment method without demanding a refund, choose billing. |
| **shipping** | Physical delivery status, transit delays, tracking, wrong/missing/damaged items in shipment, address changes before dispatch | "tracking", "arrived late", "lost package", "missing item", "wrong address", "carrier" | **Shipping vs. Refund**: If the package is late, lost, or damaged and they first ask where it is or for a replacement/reshipment, choose shipping. If they explicitly demand their money back instead of delivery/replacement, choose refund. |
| **billing** | Invoices, receipts, tax/VAT, plan pricing questions, upcoming charges, payment method updates, past-due balance inquiries | "invoice", "receipt", "why was I billed", "update card", "pricing", "plan renewal" | **Billing vs. Account**: Billing covers charges, invoices, payment instruments, and subscription charges; account covers login, profile, password/SSO, permissions, or closing/deleting the user account itself. |
| **technical** | Product/service bugs, errors, outages, API/integration failures, performance issues, feature not working as expected | "500 error", "crashes", "bug", "not loading", "webhook failed", "timeout", "broken" | **Technical vs. Account**: If the system throws an error or feature fails during normal use, choose technical. If access is blocked due to credentials, MFA, role/org membership, or account lock, choose account. |
| **account** | Identity, authentication, login/MFA, user profile, email/password changes, workspace/user access, account deletion | "locked out", "reset password", "2FA", "change email", "invite member", "delete account" | **Account vs. Billing**: Login/access/profile/membership is account, even if mentioned alongside a workspace—unless the core issue is an invoice or charge (billing). |
| **other** | General inquiries, feedback/feature requests, spam/off-topic messages, or ambiguous tickets lacking clear intent | "just saying hi", "feature idea", vague single-word notes, mixed unrelated requests | **Fail-safe & Tie-breaker**: Use other when no primary category clearly fits or when confidence is ambiguous. All source=fallback results force category="other" and needs_human_review=true. |

## 2. Priority Levels

| Priority | Definition | Criteria |
|---|---|---|
| **urgent** | Severe operational or financial impact requiring immediate attention | Production outage/data loss blocking critical workflow, security/account compromise, high-value payment/charge error with immediate deadline |
| **high** | Major friction or time-sensitive issue affecting active use | Core feature broken with workaround, overdue/failed shipment needed soon, disputed charge or billing error needing prompt resolution |
| **normal** | Standard support request with normal SLA | Routine refund/return, standard shipping status check, invoice copy, normal account/profile update |
| **low** | Non-urgent inquiry, cosmetic issue, or low-impact request | General questions, minor UI/cosmetic bug, future/non-urgent request |

## 3. Tie-Breaking & Human Review Rules

- **Intent over entity**: Classify by what the user needs resolved (e.g., an order ID mentioned in a login failure still points to account or technical, not automatically shipping).
- **Explicit reversal wins**: A clear request for money back (refund) overrides a secondary mention of shipping or billing.
- **Ambiguity flags review**: When multiple categories are plausible or facts are missing, record assumptions in assumptions and set needs_human_review=true via the policy layer.

## 4. Examples per Label

| Category | Priority | Order ID | Needs Order Lookup | Example |
|---|---|---|---|---|
| refund (normal) | normal | ORD-8841 | true | "Order ORD-8841 arrived and I want a full refund back to my card." -> category="refund", priority="normal", order_id="ORD-8841", needs_order_lookup=true |
| shipping (high) | high | ORD-9920 | true | "Tracking for ORD-9920 hasn't moved in 6 days and it was supposed to arrive yesterday." -> category="shipping", priority="high", order_id="ORD-9920", needs_order_lookup=true |
| billing (normal) | normal | — | false | "Can you send me a PDF invoice for last month's subscription charge?" -> category="billing", priority="normal", order_id=null, needs_order_lookup=false |
| technical (urgent) | urgent | — | false | "Checkout API is returning HTTP 502 for all customers right now." -> category="technical", priority="urgent", order_id=null, needs_order_lookup=false |
| account (normal) | normal | — | false | "I didn't receive my password reset email and can't sign in." -> category="account", priority="normal", order_id=null, needs_order_lookup=false |
| other (low) | low | — | false | "Do you plan to add dark mode to the customer portal someday?" -> category="other", priority="low", order_id=null, needs_order_lookup=false |