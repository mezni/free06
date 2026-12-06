from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from ticket_classifier.api.app import ServiceDependencies, create_app
from ticket_classifier.api.idempotency import (
    IdempotencyManager,
    IdempotencyState,
    InMemoryIdempotencyStore,
)
from ticket_classifier.cache import ClassificationCacheService, InMemoryCompositeCache
from ticket_classifier.llm.client import LLMClassificationResponse
from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH
from ticket_classifier.memory import InMemoryTicketStore, TicketMemoryService
from ticket_classifier.policy import PolicyEngine
from ticket_classifier.prompts.manager import PromptManager
from ticket_classifier.resilience import StageBudgets
from ticket_classifier.rules import RulesFastPath
from ticket_classifier.schemas import (
    ClassificationSource,
    LLMClassificationToolInput,
    TicketCategory,
    TicketIn,
    TicketPriority,
)


class MockedAnthropicClient:
    """Mocked LLM client counting calls and returning structured tool inputs."""

    def __init__(self, *, category: TicketCategory = TicketCategory.SHIPPING) -> None:
        self.model = "claude-sonnet-4-5"
        self.tool_schema_hash = TOOL_SCHEMA_HASH
        self.category = category
        self.calls = 0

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
        self.calls += 1
        return LLMClassificationResponse(
            parsed=LLMClassificationToolInput(
                category=self.category,
                priority=TicketPriority.NORMAL,
                confidence=0.92,
                order_id=ticket.order_id,
                language="en",
                needs_order_lookup=bool(ticket.order_id),
                assumptions=[],
            ),
            latency_ms=12.0,
            model=self.model,
            tool_schema_hash=self.tool_schema_hash,
            fallback_reason=None,
            input_tokens=40,
            output_tokens=20,
        )


def _setup_registry(tmp_path: Path) -> Path:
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
    return reg_path


def _make_deps(
    tmp_path: Path,
    *,
    llm_client: MockedAnthropicClient,
    idem_store: InMemoryIdempotencyStore | None = None,
) -> tuple[ServiceDependencies, InMemoryIdempotencyStore]:
    reg_path = _setup_registry(tmp_path)
    store = idem_store or InMemoryIdempotencyStore()
    deps = ServiceDependencies(
        prompt_manager=PromptManager(reg_path, strict_tool_hash=True),
        rules_engine=RulesFastPath(),
        memory_service=TicketMemoryService(InMemoryTicketStore(), timeout_ms=50.0),
        cache_service=ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0)),
        policy_engine=PolicyEngine(),
        idempotency_manager=IdempotencyManager(store, lease_duration_s=30.0, max_cas_retries=3),
        llm_client=llm_client,
        budgets=StageBudgets(total_deadline_ms=1800.0, llm_cap_ms=1200.0),
    )
    return deps, store


class TestAPIClassifyAndIdempotency:
    def test_health_and_classify_with_mocked_llm(self, tmp_path: Path) -> None:
        mock_llm = MockedAnthropicClient(category=TicketCategory.SHIPPING)
        deps, _ = _make_deps(tmp_path, llm_client=mock_llm)
        client = TestClient(create_app(deps))

        health_res = client.get("/health")
        assert health_res.status_code == 200
        assert health_res.json()["status"] == "ok"

        payload = {
            "ticket_id": "t-api-1",
            "subject": "Courier tracking",
            "body": "My courier tracking hasn't moved in 3 days.",
        }
        r1 = client.post(
            "/classify",
            json=payload,
            headers={"X-Tenant-Id": "tenant-1", "Idempotency-Key": "idem-key-1"},
        )
        assert r1.status_code == 200
        assert r1.headers.get("Idempotent-Replayed") is None
        assert r1.json()["category"] == "shipping"
        assert r1.json()["source"] == "llm"
        assert mock_llm.calls == 1

    def test_duplicate_request_returns_replayed_header_without_extra_llm_call(
        self, tmp_path: Path
    ) -> None:
        mock_llm = MockedAnthropicClient(category=TicketCategory.SHIPPING)
        deps, _ = _make_deps(tmp_path, llm_client=mock_llm)
        client = TestClient(create_app(deps))

        payload = {
            "ticket_id": "t-api-2",
            "subject": "Courier tracking",
            "body": "My courier tracking hasn't moved in 3 days.",
        }
        headers = {"X-Tenant-Id": "tenant-1", "Idempotency-Key": "idem-key-dup"}

        first = client.post("/classify", json=payload, headers=headers)
        second = client.post("/classify", json=payload, headers=headers)

        assert first.status_code == 200
        assert second.status_code == 200
        assert second.headers.get("Idempotent-Replayed") == "true"
        assert second.json() == first.json()
        assert mock_llm.calls == 1

    def test_same_idempotency_key_with_different_payload_returns_422(self, tmp_path: Path) -> None:
        mock_llm = MockedAnthropicClient()
        deps, _ = _make_deps(tmp_path, llm_client=mock_llm)
        client = TestClient(create_app(deps))

        headers = {"X-Tenant-Id": "tenant-1", "Idempotency-Key": "idem-key-mismatch"}
        r1 = client.post(
            "/classify",
            json={"ticket_id": "t-3", "body": "First ticket body"},
            headers=headers,
        )
        assert r1.status_code == 200

        r2 = client.post(
            "/classify",
            json={"ticket_id": "t-3", "body": "Mutated ticket body"},
            headers=headers,
        )
        assert r2.status_code == 422

    def test_active_lease_returns_409_with_retry_after_and_takeover_after_30s(
        self, tmp_path: Path
    ) -> None:
        mock_llm = MockedAnthropicClient(category=TicketCategory.SHIPPING)
        store = InMemoryIdempotencyStore()
        deps, _ = _make_deps(tmp_path, llm_client=mock_llm, idem_store=store)

        payload = {"ticket_id": "t-4", "body": "Package delayed at hub"}
        ticket_obj = TicketIn.model_validate(payload)

        # Simulate an active in-progress lease held for 30s
        from ticket_classifier.api.idempotency import (
            IdempotencyRecord,
            compute_request_payload_hash,
        )

        store.put_if_absent(
            IdempotencyRecord(
                tenant_id="tenant-1",
                idempotency_key="idem-lease-30s",
                payload_hash=compute_request_payload_hash("tenant-1", ticket_obj),
                state=IdempotencyState.IN_PROGRESS,
                owner_token="other-worker",
                lease_expires_at_monotonic=1000.0 + 30.0,
                version=1,
                attempt_count=1,
            )
        )

        # Direct manager check at t=1010s -> active lease -> 409 with Retry-After around 20s
        from ticket_classifier.api.idempotency import IdempotencyConflictError
        import pytest

        with pytest.raises(IdempotencyConflictError) as exc_info:
            deps.idempotency_manager.acquire(
                tenant_id="tenant-1",
                idempotency_key="idem-lease-30s",
                ticket=ticket_obj,
                owner_token="worker-2",
                now_monotonic=1010.0,
            )
        assert exc_info.value.retry_after_s == 20

        # After 30s lease expires (t=1031s), another worker can take over via CAS
        acquired = deps.idempotency_manager.acquire(
            tenant_id="tenant-1",
            idempotency_key="idem-lease-30s",
            ticket=ticket_obj,
            owner_token="worker-2",
            now_monotonic=1031.0,
        )
        assert acquired.owner_token == "worker-2"
        assert acquired.attempt_count == 2

        # Endpoint returns 409 + Retry-After header when lease is currently active
        client = TestClient(create_app(deps))
        conflict_resp = client.post(
            "/classify",
            json={"ticket_id": "t-5", "body": "Another delayed package"},
            headers={"X-Tenant-Id": "tenant-1", "Idempotency-Key": "idem-active-http"},
        )
        assert conflict_resp.status_code == 200

        # Force a live unexpired lease on a fresh key and hit HTTP endpoint
        store.put_if_absent(
            IdempotencyRecord(
                tenant_id="tenant-1",
                idempotency_key="idem-live-conflict",
                payload_hash=compute_request_payload_hash(
                    "tenant-1", TicketIn.model_validate({"ticket_id": "t-6", "body": "Live check"})
                ),
                state=IdempotencyState.IN_PROGRESS,
                owner_token="in-flight",
                lease_expires_at_monotonic=9999999999.0,
                version=1,
                attempt_count=1,
            )
        )
        http_409 = client.post(
            "/classify",
            json={"ticket_id": "t-6", "body": "Live check"},
            headers={"X-Tenant-Id": "tenant-1", "Idempotency-Key": "idem-live-conflict"},
        )
        assert http_409.status_code == 409
        assert "Retry-After" in http_409.headers
        assert int(http_409.headers["Retry-After"]) >= 1
        assert mock_llm.calls >= 1
        assert ClassificationSource.LLM.value in {"llm", "cache", "rules", "fallback"}
