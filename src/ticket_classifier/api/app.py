from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse

from ticket_classifier.api.admin_routes import admin_router
from ticket_classifier.api.idempotency import (
    IdempotencyConflictError,
    IdempotencyExhaustedError,
    IdempotencyManager,
    IdempotencyPayloadMismatchError,
    InMemoryIdempotencyStore,
)
from ticket_classifier.auth import (
    HS256OIDCVerifier,
    Principal,
    TokenVerifier,
    get_optional_principal,
    resolve_scoped_tenant_id,
)
from ticket_classifier.cache import (
    CacheKeyComponents,
    ClassificationCacheService,
    InMemoryCompositeCache,
)
from ticket_classifier.llm.client import AnthropicToolClient, LLMClassificationResponse
from ticket_classifier.memory import InMemoryTicketStore, MemoryContext, TicketMemoryService
from ticket_classifier.policy import PolicyEngine
from ticket_classifier.preprocess.pipeline import preprocess_ticket
from ticket_classifier.prompts.manager import PromptManager
from ticket_classifier.resilience import (
    DeadlineBudget,
    StageBudgets,
    build_fallback_with_provenance,
)
from ticket_classifier.rules import RulesFastPath
from ticket_classifier.schemas import (
    SCHEMA_VERSION,
    Classification,
    FallbackReason,
    TicketIn,
)


class LLMClassifierProtocol(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def tool_schema_hash(self) -> str: ...

    def classify(
        self,
        ticket: TicketIn,
        *,
        system_prompt: str = "",
        preprocessed_text: str | None = None,
        memory_block: str | None = None,
        timeout_override_s: float | None = None,
    ) -> LLMClassificationResponse: ...


@dataclass
class ServiceDependencies:
    prompt_manager: PromptManager
    rules_engine: RulesFastPath
    memory_service: TicketMemoryService
    cache_service: ClassificationCacheService
    policy_engine: PolicyEngine
    idempotency_manager: IdempotencyManager
    llm_client: LLMClassifierProtocol | None
    budgets: StageBudgets
    token_verifier: TokenVerifier = field(
        default_factory=lambda: HS256OIDCVerifier(signing_secret="dev-oidc-signing-secret")
    )


def _build_default_dependencies() -> ServiceDependencies:
    registry_path = Path(os.getenv("PROMPTS_REGISTRY_PATH", "prompts/registry.yaml"))
    strict_hash = os.getenv("STRICT_TOOL_SCHEMA_HASH", "false").lower() == "true"
    prompt_manager = PromptManager(registry_path, strict_tool_hash=strict_hash)
    rules_engine = RulesFastPath()
    memory_service = TicketMemoryService(InMemoryTicketStore(), timeout_ms=50.0)
    cache_service = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=3600.0))
    policy_engine = PolicyEngine()
    idempotency_manager = IdempotencyManager(
        InMemoryIdempotencyStore(),
        lease_duration_s=30.0,
        max_cas_retries=3,
        max_attempts=3,
    )
    budgets = StageBudgets(
        total_deadline_ms=float(os.getenv("TOTAL_DEADLINE_MS", "1800.0")),
        llm_cap_ms=float(os.getenv("LLM_TIMEOUT_MS", "1200.0")),
        memory_cap_ms=float(os.getenv("MEMORY_TIMEOUT_MS", "50.0")),
    )
    llm_client: LLMClassifierProtocol | None = None
    if os.getenv("ANTHROPIC_API_KEY"):
        llm_client = AnthropicToolClient(
            model=prompt_manager.get_active().model,
            max_tokens=prompt_manager.get_active().max_tokens,
            temperature=prompt_manager.get_active().temperature,
            timeout_s=budgets.llm_cap_ms / 1000.0,
        )
    return ServiceDependencies(
        prompt_manager=prompt_manager,
        rules_engine=rules_engine,
        memory_service=memory_service,
        cache_service=cache_service,
        policy_engine=policy_engine,
        idempotency_manager=idempotency_manager,
        llm_client=llm_client,
        budgets=budgets,
        token_verifier=HS256OIDCVerifier(
            signing_secret=os.getenv("OIDC_SIGNING_SECRET", "dev-oidc-signing-secret"),
            expected_issuer=os.getenv("OIDC_EXPECTED_ISSUER") or None,
            expected_audience=os.getenv("OIDC_EXPECTED_AUDIENCE") or None,
        ),
    )


def create_app(deps: ServiceDependencies | None = None) -> FastAPI:
    app = FastAPI(title="AI Ticket Classifier", version="3.2.0")
    app.include_router(admin_router)
    state_deps = deps or _build_default_dependencies()
    app.state.deps = state_deps

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "ticket-classifier", "version": "3.2.0"}

    @app.get("/ready")
    async def ready() -> dict[str, object]:
        active = state_deps.prompt_manager.get_active()
        return {
            "status": "ready",
            "active_prompt_version": active.version,
            "prompt_hash": active.prompt_hash,
            "rules_version": state_deps.rules_engine.rules_version,
            "policy_version": state_deps.policy_engine.policy_version,
            "schema_version": SCHEMA_VERSION,
        }

    @app.post("/classify", response_model=Classification)
    async def classify_ticket(
        ticket: TicketIn,
        response: Response,
        principal: Principal | None = Depends(get_optional_principal),
        x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
        x_customer_id: str | None = Header(default=None, alias="X-Customer-Id"),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> Classification | JSONResponse:
        budget = DeadlineBudget(state_deps.budgets)
        requested_tenant = (x_tenant_id or "").strip() or None
        if principal is not None:
            # Authenticated callers are bound to their token's tenant scope.
            tenant_id = resolve_scoped_tenant_id(principal, requested_tenant)
        else:
            tenant_id = requested_tenant or "default"
        customer_id = x_customer_id or ticket.customer_id
        active_prompt = state_deps.prompt_manager.get_active()
        model_version = (
            state_deps.llm_client.model
            if state_deps.llm_client is not None
            else active_prompt.model
        )
        policy_ver = state_deps.policy_engine.policy_version
        rules_ver = state_deps.rules_engine.rules_version

        lease = None
        if idempotency_key:
            owner_token = str(uuid.uuid4())
            try:
                lease = state_deps.idempotency_manager.acquire(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    ticket=ticket,
                    owner_token=owner_token,
                )
            except IdempotencyPayloadMismatchError as exc:
                raise HTTPException(status_code=422, detail=exc.message) from exc
            except IdempotencyConflictError as exc:
                return JSONResponse(
                    status_code=409,
                    content={"detail": exc.message, "retry_after_s": exc.retry_after_s},
                    headers={"Retry-After": str(exc.retry_after_s)},
                )
            except IdempotencyExhaustedError as exc:
                headers = (
                    {"Retry-After": str(exc.retry_after_s)} if exc.status_code == 409 else None
                )
                return JSONResponse(
                    status_code=exc.status_code,
                    content={"detail": exc.message},
                    headers=headers,
                )

            if lease.replayed_classification is not None:
                response.headers["Idempotent-Replayed"] = "true"
                return lease.replayed_classification

        try:
            prep = preprocess_ticket(ticket)

            # 1. Deterministic rules fast path
            rule_match = state_deps.rules_engine.evaluate(
                ticket,
                prep,
                prompt_version=active_prompt.version,
                model_version=model_version,
                schema_version=SCHEMA_VERSION,
                policy_version=policy_ver,
            )
            if rule_match.matched and rule_match.classification is not None:
                final_decision = state_deps.policy_engine.evaluate(
                    rule_match.classification,
                    ticket=ticket,
                    preprocessed=prep,
                )
                final_cls = final_decision.classification
                if lease is not None:
                    state_deps.idempotency_manager.complete(lease, final_cls)
                return final_cls

            # 2. Bounded memory lookup (capped at 50ms & remaining deadline, fail-open)
            mem_ctx: MemoryContext = await state_deps.memory_service.lookup(
                tenant_id=tenant_id,
                customer_id=customer_id,
                remaining_deadline_s=budget.memory_timeout_s(),
            )

            # 3. Composite cache lookup (excludes policy_version)
            cache_comp = CacheKeyComponents(
                tenant_id=tenant_id,
                preprocessed_text=prep.preprocessed_text,
                prompt_hash=active_prompt.prompt_hash,
                rules_version=rules_ver,
                schema_version=SCHEMA_VERSION,
                memory_hash=mem_ctx.memory_hash,
            )
            cached = state_deps.cache_service.lookup(cache_comp)
            if cached is not None:
                # Policy always runs on cache hits
                pol_decision = state_deps.policy_engine.evaluate(
                    cached,
                    ticket=ticket,
                    preprocessed=prep,
                )
                final_cls = pol_decision.classification
                if lease is not None:
                    state_deps.idempotency_manager.complete(lease, final_cls)
                return final_cls

            # 4. Forced tool-use LLM call within remaining budget
            llm_timeout_s = budget.llm_timeout_s()
            if llm_timeout_s <= 0.0 or state_deps.llm_client is None:
                reason = (
                    FallbackReason.LLM_TIMEOUT if llm_timeout_s <= 0.0 else FallbackReason.LLM_ERROR
                )
                fallback_cls = build_fallback_with_provenance(
                    fallback_reason=reason,
                    prompt_version=active_prompt.version,
                    model_version=model_version,
                    schema_version=SCHEMA_VERSION,
                    policy_version=policy_ver,
                    ticket=ticket,
                    detected_language=prep.language,
                    order_id=prep.order_id,
                )
                pol_fb = state_deps.policy_engine.evaluate(
                    fallback_cls,
                    ticket=ticket,
                    preprocessed=prep,
                )
                final_cls = pol_fb.classification
                if lease is not None:
                    state_deps.idempotency_manager.complete(lease, final_cls)
                return final_cls

            rendered_system = state_deps.prompt_manager.render_system_prompt(active_prompt)
            llm_res = await asyncio.to_thread(
                state_deps.llm_client.classify,
                ticket,
                system_prompt=rendered_system,
                preprocessed_text=prep.preprocessed_text,
                memory_block=mem_ctx.context_block,
                timeout_override_s=llm_timeout_s,
            )

            if llm_res.fallback_reason is not None or llm_res.parsed is None:
                fallback_cls = build_fallback_with_provenance(
                    fallback_reason=llm_res.fallback_reason or FallbackReason.LLM_ERROR,
                    prompt_version=active_prompt.version,
                    model_version=llm_res.model or model_version,
                    schema_version=SCHEMA_VERSION,
                    policy_version=policy_ver,
                    ticket=ticket,
                    detected_language=prep.language,
                    order_id=prep.order_id,
                )
                pol_fb = state_deps.policy_engine.evaluate(
                    fallback_cls,
                    ticket=ticket,
                    preprocessed=prep,
                )
                final_cls = pol_fb.classification
                if lease is not None:
                    state_deps.idempotency_manager.complete(lease, final_cls)
                return final_cls

            # 5. Store non-fallback result in composite cache, then apply policy
            policy_decision = state_deps.policy_engine.apply_to_llm_output(
                ticket=ticket,
                preprocessed=prep,
                tool_output=llm_res.parsed,
                prompt_version=active_prompt.version,
                model_version=llm_res.model or model_version,
                schema_version=SCHEMA_VERSION,
            )
            state_deps.cache_service.store(cache_comp, policy_decision.classification)
            final_cls = policy_decision.classification
            if lease is not None:
                state_deps.idempotency_manager.complete(lease, final_cls)
            return final_cls

        except Exception as exc:
            if lease is not None:
                state_deps.idempotency_manager.mark_failed(
                    lease,
                    retryable=True,
                    error_detail=str(exc),
                )
            raise

    return app


app = create_app()
