from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from typing import Protocol


class MemoryStoreBackend(Protocol):
    """Protocol for tenant-scoped customer memory stores (DB/Redis/test double)."""

    async def fetch_recent_tickets(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        limit: int = 5,
    ) -> list[dict[str, object]]:
        """Return recent ticket summary records scoped to tenant_id and customer_id."""
        ...


class InMemoryTicketStore:
    """Thread/async-safe in-memory store for local/unit testing with tenant isolation."""

    def __init__(
        self,
        records_by_tenant_customer: dict[tuple[str, str], list[dict[str, object]]] | None = None,
        *,
        simulated_delay_s: float = 0.0,
        raise_error: Exception | None = None,
    ) -> None:
        self._store: dict[tuple[str, str], list[dict[str, object]]] = {
            (k[0], k[1]): [dict(item) for item in v]
            for k, v in (records_by_tenant_customer or {}).items()
        }
        self._simulated_delay_s = simulated_delay_s
        self._raise_error = raise_error

    async def fetch_recent_tickets(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        limit: int = 5,
    ) -> list[dict[str, object]]:
        if self._simulated_delay_s > 0.0:
            await asyncio.sleep(self._simulated_delay_s)
        if self._raise_error is not None:
            raise self._raise_error
        items = self._store.get((tenant_id, customer_id), [])
        return [dict(item) for item in items[:limit]]


@dataclass(frozen=True)
class MemoryContext:
    """Result of bounded memory lookup; fails open to memory_hash='none'."""

    memory_hash: str
    context_block: str | None
    item_count: int
    timed_out: bool
    failed_open: bool
    elapsed_ms: float
    fallback_reason: str | None = None


def compute_memory_hash(
    *,
    tenant_id: str,
    customer_id: str,
    items: list[dict[str, object]],
) -> str:
    """Deterministic SHA-256 over tenant, customer, and bounded recent ticket history."""
    if not items:
        return "none"
    canonical = json.dumps(
        {
            "tenant_id": tenant_id,
            "customer_id": customer_id,
            "items": items,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def format_memory_block(items: list[dict[str, object]]) -> str | None:
    """Format customer history into plain data lines (never executable instructions)."""
    if not items:
        return None
    lines: list[str] = []
    for item in items:
        ticket_id = str(item.get("ticket_id", "unknown"))
        category = str(item.get("category", "unknown"))
        summary = str(item.get("summary", "")).strip()
        lines.append(f"- [{ticket_id}] category={category}: {summary}")
    return "\n".join(lines)


class TicketMemoryService:
    """
    Bounded memory lookup enforcing a hard 50ms timeout cap and fail-open behavior.
    If no customer_id is present, no items exist, or lookup times out / raises,
    returns memory_hash='none' and context_block=None so classification continues.
    """

    HARD_TIMEOUT_CAP_MS: float = 50.0

    def __init__(
        self,
        store: MemoryStoreBackend,
        *,
        timeout_ms: float = 50.0,
        max_items: int = 5,
    ) -> None:
        self._store = store
        # Never exceed the 50ms hard cap for memory lookup
        effective_ms = min(max(float(timeout_ms), 1.0), self.HARD_TIMEOUT_CAP_MS)
        self._timeout_s = effective_ms / 1000.0
        self._max_items = max(1, int(max_items))

    async def lookup(
        self,
        *,
        tenant_id: str,
        customer_id: str | None,
        remaining_deadline_s: float | None = None,
    ) -> MemoryContext:
        started = time.perf_counter()

        if not customer_id or not customer_id.strip():
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return MemoryContext(
                memory_hash="none",
                context_block=None,
                item_count=0,
                timed_out=False,
                failed_open=False,
                elapsed_ms=round(elapsed_ms, 3),
                fallback_reason="missing_customer_id",
            )

        effective_timeout_s = self._timeout_s
        if remaining_deadline_s is not None:
            if remaining_deadline_s <= 0.0:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                return MemoryContext(
                    memory_hash="none",
                    context_block=None,
                    item_count=0,
                    timed_out=True,
                    failed_open=True,
                    elapsed_ms=round(elapsed_ms, 3),
                    fallback_reason="deadline_exhausted",
                )
            effective_timeout_s = min(effective_timeout_s, remaining_deadline_s)

        clean_customer = customer_id.strip()

        try:
            raw_items = await asyncio.wait_for(
                self._store.fetch_recent_tickets(
                    tenant_id=tenant_id,
                    customer_id=clean_customer,
                    limit=self._max_items,
                ),
                timeout=effective_timeout_s,
            )
        except TimeoutError:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return MemoryContext(
                memory_hash="none",
                context_block=None,
                item_count=0,
                timed_out=True,
                failed_open=True,
                elapsed_ms=round(elapsed_ms, 3),
                fallback_reason="memory_timeout_50ms",
            )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return MemoryContext(
                memory_hash="none",
                context_block=None,
                item_count=0,
                timed_out=False,
                failed_open=True,
                elapsed_ms=round(elapsed_ms, 3),
                fallback_reason=f"memory_error:{type(exc).__name__}",
            )

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        bounded_items = list(raw_items[: self._max_items])
        if not bounded_items:
            return MemoryContext(
                memory_hash="none",
                context_block=None,
                item_count=0,
                timed_out=False,
                failed_open=False,
                elapsed_ms=round(elapsed_ms, 3),
                fallback_reason="no_history",
            )

        mem_hash = compute_memory_hash(
            tenant_id=tenant_id,
            customer_id=clean_customer,
            items=bounded_items,
        )
        block = format_memory_block(bounded_items)
        return MemoryContext(
            memory_hash=mem_hash,
            context_block=block,
            item_count=len(bounded_items),
            timed_out=False,
            failed_open=False,
            elapsed_ms=round(elapsed_ms, 3),
            fallback_reason=None,
        )
