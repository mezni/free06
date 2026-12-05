# Deployment: AI Ticket Classifier v3.2

## 1. Docker Compose Topology & Network Boundaries

`docker-compose.yml` runs five core services with isolated responsibilities and network rules:

- **postgres**: Relational store (tickets, results, idempotency, idempotency_attempts, shadow_results, corrections, users, audit) with Alembic migrations (`db/migrations/`).

- **redis**: Cache backend (CACHE_BACKEND=redis), per-customer cache index, and shared canary/operational state (in-memory cache used in local dev when CACHE_BACKEND=memory).

- **api**: FastAPI service (`src/ticket_classifier/main.py`) built from Dockerfile; enforces OIDC/SSO auth, RBAC, tenant scoping, idempotency, pipeline execution, and async jobs/shadow workers.

- **user_app**: Streamlit user app (`apps/user_app/Dockerfile`) with OIDC login and user-app secrets only.

- **admin_app**: Streamlit admin app (`apps/admin_app/Dockerfile`) with SSO + admin role gating, separate secrets, and reverse-proxy/network restrictions so /admin and admin_app are unreachable without authorized network access and role claims.

## 2. Environment Variables (.env.example)

Configure via environment variables / secret manager (never commit secrets):

| Category | Variables |
|---|---|
| **Database & Cache** | DB_URL (Postgres DSN in prod; SQLite DSN in dev), CACHE_BACKEND (redis in prod, memory in dev), REDIS_URL |
| **LLM & Prompts** | ANTHROPIC_API_KEY, PROMPT_REGISTRY_PATH (default prompts/registry.yaml) |
| **Auth, Tenancy & Security** | OIDC_ISSUER_URL, OIDC_CLIENT_ID, OIDC_AUDIENCE, ADMIN_SSO_ISSUER_URL, ADMIN_ALLOWED_CIDRS / proxy network rules, PII_SALT / encryption settings as configured |
| **Runtime Budgets & Flags** | REQUEST_DEADLINE_MS=1800, LLM_TIMEOUT_MS=1200, MEMORY_TIMEOUT_MS=50, IDEMPOTENCY_LEASE_SECONDS=30, IDEMPOTENCY_TTL_HOURS=24, SHADOW_SAMPLE_RATE, SHADOW_QUEUE_MAXSIZE, SHADOW_TIMEOUT_MS=5000 |

## 3. Startup & Migration Checklist

- Provision secrets and verify network rules restricting admin_app and /admin/.
- Start postgres and redis, then run Alembic migrations against DB_URL.
- Start api, user_app, and admin_app, and confirm GET /health (200) and GET /ready (200).