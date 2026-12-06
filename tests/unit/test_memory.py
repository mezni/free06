from __future__ import annotations

import asyncio

import pytest

from ticket_classifier.memory import (
    InMemoryTicketStore,
    TicketMemoryService,
    compute_memory_hash,
)


class TestTicketMemoryService:
    @pytest.mark.asyncio
    async def test_returns_deterministic_memory_hash_and_context_block(self) -> None:
        items = [{"ticket_id": "t-10", "category": "billing", "summary": "Asked about VAT receipt"}]
        store = InMemoryTicketStore({("tenant-a", "cust-1"): items})
        service = TicketMemoryService(store, timeout_ms=50.0)

        ctx1 = await service.lookup(tenant_id="tenant-a", customer_id="cust-1")
        ctx2 = await service.lookup(tenant_id="tenant-a", customer_id="cust-1")

        expected_hash = compute_memory_hash(
            tenant_id="tenant-a",
            customer_id="cust-1",
            items=items,
        )
        assert ctx1.failed_open is False
        assert ctx1.timed_out is False
        assert ctx1.memory_hash == expected_hash
        assert ctx1.memory_hash != "none"
        assert ctx1.memory_hash == ctx2.memory_hash
        assert ctx1.context_block is not None
        assert "t-10" in ctx1.context_block

    @pytest.mark.asyncio
    async def test_fails_open_to_none_on_timeout_exceeding_50ms(self) -> None:
        # Store takes 120ms; service enforces 50ms timeout cap even if configured higher
        store = InMemoryTicketStore(
            {
                ("tenant-a", "cust-1"): [
                    {"ticket_id": "t-1", "category": "shipping", "summary": "Late"}
                ]
            },
            simulated_delay_s=0.120,
        )
        service = TicketMemoryService(store, timeout_ms=200.0)
        assert service._timeout_s == pytest.approx(0.050)

        ctx = await service.lookup(tenant_id="tenant-a", customer_id="cust-1")
        assert ctx.timed_out is True
        assert ctx.failed_open is True
        assert ctx.memory_hash == "none"
        assert ctx.context_block is None
        assert ctx.elapsed_ms < 110.0

    @pytest.mark.asyncio
    async def test_fails_open_to_none_on_store_exception(self) -> None:
        store = InMemoryTicketStore(
            {
                ("tenant-a", "cust-1"): [
                    {"ticket_id": "t-1", "category": "account", "summary": "MFA"}
                ]
            },
            raise_error=ConnectionError("redis connection refused"),
        )
        service = TicketMemoryService(store, timeout_ms=50.0)

        ctx = await service.lookup(tenant_id="tenant-a", customer_id="cust-1")
        assert ctx.timed_out is False
        assert ctx.failed_open is True
        assert ctx.memory_hash == "none"
        assert ctx.context_block is None
        assert ctx.fallback_reason == "memory_error:ConnectionError"

    @pytest.mark.asyncio
    async def test_missing_customer_id_or_empty_history_uses_memory_hash_none(self) -> None:
        store = InMemoryTicketStore(
            {("tenant-a", "cust-1"): [{"ticket_id": "t-1", "category": "other"}]}
        )
        service = TicketMemoryService(store, timeout_ms=50.0)

        missing_cust = await service.lookup(tenant_id="tenant-a", customer_id=None)
        assert missing_cust.memory_hash == "none"
        assert missing_cust.context_block is None
        assert missing_cust.failed_open is False

        no_history = await service.lookup(tenant_id="tenant-a", customer_id="cust-unknown")
        assert no_history.memory_hash == "none"
        assert no_history.context_block is None
        assert no_history.failed_open is False

    @pytest.mark.asyncio
    async def test_tenant_isolation_prevents_cross_tenant_memory_leak(self) -> None:
        store = InMemoryTicketStore(
            {
                ("tenant-a", "cust-shared"): [
                    {"ticket_id": "t-a", "category": "refund", "summary": "Refund"}
                ]
            }
        )
        service = TicketMemoryService(store, timeout_ms=50.0)

        other_tenant = await service.lookup(tenant_id="tenant-b", customer_id="cust-shared")
        assert other_tenant.memory_hash == "none"
        assert other_tenant.context_block is None
        await asyncio.sleep(0)
