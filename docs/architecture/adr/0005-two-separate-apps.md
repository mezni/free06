# ADR-0005: Deploy User and Admin Streamlit Interfaces as Separate Thin Clients

**Status:** Accepted

**Context:** Combining end-user ticket submission and administrative prompt promotion, raw-text reveal, and deletion controls into a single frontend increases blast radius, complicates SSO/network segmentation, and risks accidental exposure of privileged UI controls.

**Decision:** Build and deploy apps/user_app and apps/admin_app as two separate Docker containers with distinct OIDC/SSO configurations, separate secrets, and reverse-proxy network rules restricting /admin routes. Keep both apps strictly thin: all authorization, RBAC, tenant scoping, and idempotency enforcement live in the FastAPI backend (`api/deps.py`), never in Streamlit session state.

**Consequences:**

- **Positive:** Defense-in-depth isolation for admin endpoints and secrets, independent scaling/restarts, and zero trust in UI state (validated by API RBAC tests returning 403 for user tokens on /admin/*).

- **Negative:** Slight duplication in deployment manifests and shared client setup (`apps/shared/api_client.py`).