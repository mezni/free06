from __future__ import annotations

import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from ticket_classifier.api.app import ServiceDependencies, create_app
from ticket_classifier.api.idempotency import IdempotencyManager, InMemoryIdempotencyStore
from ticket_classifier.auth import HS256OIDCVerifier, create_test_hs256_token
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

TEST_SECRET = "test-oidc-secret-key-2026"


class _StubLLM:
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
                confidence=0.9,
                order_id=ticket.order_id,
                language="en",
                needs_order_lookup=False,
                assumptions=[],
            ),
            latency_ms=5.0,
            model=self.model,
            tool_schema_hash=self.tool_schema_hash,
        )


def _make_client(tmp_path: Path) -> TestClient:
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
        llm_client=_StubLLM(),
        budgets=StageBudgets(),
        token_verifier=HS256OIDCVerifier(signing_secret=TEST_SECRET),
    )
    return TestClient(create_app(deps))


def _token(*, sub: str, tenant_id: str, roles: list[str], exp_offset_s: int = 3600) -> str:
    return create_test_hs256_token(
        {
            "sub": sub,
            "tenant_id": tenant_id,
            "roles": roles,
            "exp": int(time.time()) + exp_offset_s,
        },
        secret=TEST_SECRET,
    )


class TestAuthRBACAndTenantScoping:
    def test_user_token_on_admin_route_returns_403(self, tmp_path: Path) -> None:
        client = _make_client(tmp_path)
        user_jwt = _token(sub="u-1", tenant_id="tenant-a", roles=["user"])

        res = client.get(
            "/admin/policy",
            headers={"Authorization": f"Bearer {user_jwt}"},
        )
        assert res.status_code == 403

    def test_admin_token_on_admin_route_succeeds_with_tenant_scope(self, tmp_path: Path) -> None:
        client = _make_client(tmp_path)
        admin_jwt = _token(sub="adm-1", tenant_id="tenant-a", roles=["admin"])

        res = client.get(
            "/admin/policy",
            headers={"Authorization": f"Bearer {admin_jwt}"},
        )
        assert res.status_code == 200
        assert res.json()["tenant_id"] == "tenant-a"

    def test_cross_tenant_header_rejected_with_403_for_non_platform_admin(
        self, tmp_path: Path
    ) -> None:
        client = _make_client(tmp_path)
        user_jwt = _token(sub="u-1", tenant_id="tenant-a", roles=["user"])

        res = client.post(
            "/classify",
            json={"ticket_id": "t-1", "body": "Billing check"},
            headers={
                "Authorization": f"Bearer {user_jwt}",
                "X-Tenant-Id": "tenant-b",
            },
        )
        assert res.status_code == 403

    def test_missing_or_expired_token_returns_401(self, tmp_path: Path) -> None:
        client = _make_client(tmp_path)
        assert client.get("/admin/policy").status_code == 401

        expired_jwt = _token(sub="u-1", tenant_id="tenant-a", roles=["admin"], exp_offset_s=-60)
        res = client.get(
            "/admin/policy",
            headers={"Authorization": f"Bearer {expired_jwt}"},
        )
        assert res.status_code == 401
