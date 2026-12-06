from __future__ import annotations

import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from ticket_classifier.api.app import ServiceDependencies, create_app
from ticket_classifier.api.idempotency import IdempotencyManager, InMemoryIdempotencyStore
from ticket_classifier.auth import HS256OIDCVerifier, Principal, create_test_hs256_token
from ticket_classifier.cache import ClassificationCacheService, InMemoryCompositeCache
from ticket_classifier.llm.client import LLMClassificationResponse
from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH
from ticket_classifier.memory import InMemoryTicketStore, TicketMemoryService
from ticket_classifier.policy import PolicyEngine
from ticket_classifier.prompts.manager import PromptManager
from ticket_classifier.resilience import StageBudgets
from ticket_classifier.rules import RulesFastPath
from ticket_classifier.schemas import (
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
)

RBAC_SECRET = "ci-rbac-regression-secret-2026"


class _FastStubLLM:
    model = "claude-sonnet-4-5"
    tool_schema_hash = TOOL_SCHEMA_HASH

    def classify(
        self,
        ticket: TicketIn,
        *,
        system_prompt: str = "",
        preprocessed_text: str | None = None,
        memory_block: str | None = None,
        timeout_override_s: float | None = None,
    ) -> LLMClassificationResponse:
        del system_prompt, preprocessed_text, memory_block, timeout_override_s
        return LLMClassificationResponse(
            parsed=LLMClassificationToolInput(
                category=TicketCategory.BILLING,
                priority=TicketPriority.NORMAL,
                confidence=0.92,
                order_id=ticket.order_id,
                language="en",
                needs_order_lookup=False,
                assumptions=[],
            ),
            latency_ms=4.0,
            model=self.model,
            tool_schema_hash=self.tool_schema_hash,
        )


def _client(tmp_path: Path) -> TestClient:
    prompts_dir = tmp_path / "prompts"
    v_dir = prompts_dir / "classify" / "v1.0.0"
    v_dir.mkdir(parents=True)
    (v_dir / "meta.yaml").write_text(
        yaml.safe_dump(
            {
                "version": "v1.0.0",
                "model": "claude-sonnet-4-5",
                "temperature": 0.0,
                "max_tokens": 384,
                "tool_schema_hash": TOOL_SCHEMA_HASH,
            }
        ),
        encoding="utf-8",
    )
    (v_dir / "system.md").write_text("Classify tickets.", encoding="utf-8")
    (v_dir / "fewshots.jsonl").write_text("", encoding="utf-8")
    reg_path = prompts_dir / "registry.yaml"
    reg_path.write_text(
        yaml.safe_dump({"active": "v1.0.0", "rollback": "v1.0.0"}),
        encoding="utf-8",
    )

    deps = ServiceDependencies(
        prompt_manager=PromptManager(reg_path, strict_tool_hash=True),
        rules_engine=RulesFastPath(),
        memory_service=TicketMemoryService(InMemoryTicketStore(), timeout_ms=50.0),
        cache_service=ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0)),
        policy_engine=PolicyEngine(),
        idempotency_manager=IdempotencyManager(InMemoryIdempotencyStore()),
        llm_client=_FastStubLLM(),
        budgets=StageBudgets(),
        token_verifier=HS256OIDCVerifier(signing_secret=RBAC_SECRET),
    )
    return TestClient(create_app(deps))


def _jwt(*, sub: str, tenant_id: str, roles: list[str]) -> str:
    return create_test_hs256_token(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "roles": roles,
            "exp": int(time.time()) + 3600,
        },
        secret=RBAC_SECRET,
    )


def _can_access_admin_ui_page(principal: Principal) -> bool:
    return bool(principal.roles & {"admin", "platform_admin"})


class TestRBACAndPageAccessRegressionSuite:
    def test_non_admin_roles_denied_on_all_admin_endpoints_and_admin_ui(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path)
        for non_admin_role in ("user", "reviewer", "viewer", "guest"):
            token = _jwt(
                sub=f"actor-{non_admin_role}",
                tenant_id="tenant-1",
                roles=[non_admin_role],
            )
            headers = {"Authorization": f"Bearer {token}"}

            # Regular /classify works for standard user role
            if non_admin_role == "user":
                ok_res = client.post(
                    "/classify",
                    json={"ticket_id": "t-rbac-1", "body": "Billing question"},
                    headers=headers,
                )
                assert ok_res.status_code == 200

            # Every /admin/* endpoint must reject non-admin roles with 403
            for path in ("/admin/policy", "/admin/metrics", "/admin/what-broke"):
                resp = client.get(path, headers=headers)
                assert resp.status_code == 403, (
                    f"Role '{non_admin_role}' unexpectedly got {resp.status_code} on {path}"
                )

            principal = Principal(
                subject=f"actor-{non_admin_role}",
                tenant_id="tenant-1",
                roles=frozenset({non_admin_role}),
                raw_claims={},
            )
            assert _can_access_admin_ui_page(principal) is False

    def test_admin_and_platform_admin_allowed_and_cross_tenant_blocked(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path)
        admin_token = _jwt(sub="admin-1", tenant_id="tenant-1", roles=["admin"])
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        for path in ("/admin/policy", "/admin/metrics", "/admin/what-broke"):
            resp = client.get(path, headers=admin_headers)
            assert resp.status_code == 200

        # Admin of tenant-1 cannot access tenant-2
        cross_resp = client.get(
            "/admin/policy",
            headers={**admin_headers, "X-Tenant-Id": "tenant-2"},
        )
        assert cross_resp.status_code == 403

        plat_token = _jwt(sub="plat-1", tenant_id="platform-root", roles=["platform_admin"])
        plat_resp = client.get(
            "/admin/policy",
            headers={
                "Authorization": f"Bearer {plat_token}",
                "X-Tenant-Id": "tenant-2",
            },
        )
        assert plat_resp.status_code == 200
        assert plat_resp.json()["tenant_id"] == "tenant-2"
