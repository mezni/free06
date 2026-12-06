from __future__ import annotations

from ticket_classifier.memory_stores import (
    CustomerMemoryStore,
    ScopedMemoryCoordinator,
    ThreadMemoryStore,
    estimate_tokens,
)


class TestThreadAndCustomerMemory:
    def test_ttl_expiration_for_thread_and_customer_stores(self) -> None:
        t_store = ThreadMemoryStore(default_ttl_s=60.0)
        c_store = CustomerMemoryStore(default_ttl_s=120.0)

        t_store.put_turn(
            tenant_id="tenant-a",
            thread_id="th-1",
            content="User asked about invoice #99",
            ttl_s=60.0,
            now_monotonic=100.0,
        )
        c_store.upsert_fact(
            tenant_id="tenant-a",
            customer_id="cust-1",
            fact_key="tier",
            content="Enterprise annual plan",
            ttl_s=120.0,
            now_monotonic=100.0,
        )

        assert t_store.get_turns(tenant_id="tenant-a", thread_id="th-1", now_monotonic=159.0) == [
            "User asked about invoice #99"
        ]
        assert t_store.get_turns(tenant_id="tenant-a", thread_id="th-1", now_monotonic=160.0) == []

        assert c_store.get_facts(
            tenant_id="tenant-a", customer_id="cust-1", now_monotonic=219.0
        ) == ["tier: Enterprise annual plan"]
        assert (
            c_store.get_facts(tenant_id="tenant-a", customer_id="cust-1", now_monotonic=220.0) == []
        )

    def test_enforces_token_budget_and_updates_memory_hash(self) -> None:
        t_store = ThreadMemoryStore(default_ttl_s=600.0)
        c_store = CustomerMemoryStore(default_ttl_s=600.0)
        coord = ScopedMemoryCoordinator(
            thread_store=t_store,
            customer_store=c_store,
            default_max_tokens=20,
        )

        long_turn = "A" * 120  # ~30 tokens
        short_turn = "Refund requested"
        t_store.put_turn(
            tenant_id="tenant-a", thread_id="th-budget", content=long_turn, now_monotonic=10.0
        )
        t_store.put_turn(
            tenant_id="tenant-a", thread_id="th-budget", content=short_turn, now_monotonic=11.0
        )
        c_store.upsert_fact(
            tenant_id="tenant-a",
            customer_id="cust-budget",
            fact_key="region",
            content="EU-Central",
            now_monotonic=10.0,
        )

        ctx = coord.build_context(
            tenant_id="tenant-a",
            thread_id="th-budget",
            customer_id="cust-budget",
            max_tokens=20,
            now_monotonic=12.0,
        )
        assert ctx.estimated_tokens <= 20
        assert ctx.truncated is True
        assert short_turn in ctx.thread_items
        assert ctx.memory_hash != "none"
        assert estimate_tokens(long_turn) > 20

    def test_tenant_isolation_prevents_cross_tenant_thread_and_customer_leaks(self) -> None:
        t_store = ThreadMemoryStore(default_ttl_s=600.0)
        c_store = CustomerMemoryStore(default_ttl_s=600.0)
        coord = ScopedMemoryCoordinator(thread_store=t_store, customer_store=c_store)

        t_store.put_turn(
            tenant_id="tenant-alpha",
            thread_id="shared-thread-id",
            content="Confidential alpha thread turn",
            now_monotonic=50.0,
        )
        c_store.upsert_fact(
            tenant_id="tenant-alpha",
            customer_id="shared-cust-id",
            fact_key="sla",
            content="15-minute platinum SLA",
            now_monotonic=50.0,
        )

        assert (
            t_store.get_turns(
                tenant_id="tenant-beta", thread_id="shared-thread-id", now_monotonic=51.0
            )
            == []
        )
        assert (
            c_store.get_facts(
                tenant_id="tenant-beta", customer_id="shared-cust-id", now_monotonic=51.0
            )
            == []
        )

        beta_ctx = coord.build_context(
            tenant_id="tenant-beta",
            thread_id="shared-thread-id",
            customer_id="shared-cust-id",
            now_monotonic=51.0,
        )
        assert beta_ctx.thread_items == []
        assert beta_ctx.customer_items == []
        assert beta_ctx.memory_hash == "none"
