from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any


def estimate_tokens(text: str) -> int:
    """Deterministic character-based token estimator (~4 chars per token for English/support text)."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    return max(1, (len(cleaned) + 3) // 4)


@dataclass
class _MemoryEntry:
    tenant_id: str
    scope_id: str
    content: str
    metadata: dict[str, Any]
    expires_at_monotonic: float
    updated_at_monotonic: float


@dataclass(frozen=True)
class BoundedMemorySlice:
    """Token-budgeted memory context and canonical hash for cache key inclusion."""

    tenant_id: str
    thread_id: str | None
    customer_id: str | None
    max_tokens: int
    thread_items: list[str] = field(default_factory=list)
    customer_items: list[str] = field(default_factory=list)
    estimated_tokens: int = 0
    truncated: bool = False
    memory_hash: str = "none"

    def as_prompt_block(self) -> str:
        sections: list[str] = []
        if self.thread_items:
            sections.append("Thread Context:\n" + "\n".join(f"- {x}" for x in self.thread_items))
        if self.customer_items:
            sections.append(
                "Customer Context:\n" + "\n".join(f"- {x}" for x in self.customer_items)
            )
        return "\n\n".join(sections)


class ThreadMemoryStore:
    """Tenant-isolated per-thread conversation memory store with TTL."""

    def __init__(self, *, default_ttl_s: float = 1800.0) -> None:
        self._default_ttl_s = max(0.1, float(default_ttl_s))
        self._entries: dict[tuple[str, str], list[_MemoryEntry]] = {}

    def put_turn(
        self,
        *,
        tenant_id: str,
        thread_id: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        ttl_s: float | None = None,
        now_monotonic: float | None = None,
    ) -> None:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_thread = self._clean_key(thread_id, "thread_id")
        text = content.strip()
        if not text:
            return

        now = time.monotonic() if now_monotonic is None else now_monotonic
        effective_ttl = self._default_ttl_s if ttl_s is None else max(0.1, float(ttl_s))
        key = (clean_tenant, clean_thread)
        bucket = self._entries.setdefault(key, [])
        bucket.append(
            _MemoryEntry(
                tenant_id=clean_tenant,
                scope_id=clean_thread,
                content=text,
                metadata=dict(metadata or {}),
                expires_at_monotonic=now + effective_ttl,
                updated_at_monotonic=now,
            )
        )

    def get_turns(
        self,
        *,
        tenant_id: str,
        thread_id: str,
        now_monotonic: float | None = None,
    ) -> list[str]:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_thread = self._clean_key(thread_id, "thread_id")
        now = time.monotonic() if now_monotonic is None else now_monotonic
        key = (clean_tenant, clean_thread)
        bucket = self._entries.get(key)
        if not bucket:
            return []

        alive = [entry for entry in bucket if now < entry.expires_at_monotonic]
        if alive:
            self._entries[key] = alive
        else:
            self._entries.pop(key, None)
        return [entry.content for entry in alive]

    def delete_thread(self, *, tenant_id: str, thread_id: str) -> int:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_thread = self._clean_key(thread_id, "thread_id")
        removed = self._entries.pop((clean_tenant, clean_thread), None)
        return len(removed) if removed else 0

    @staticmethod
    def _clean_key(value: str, field_name: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"{field_name} must be non-empty.")
        return cleaned


class CustomerMemoryStore:
    """Tenant-isolated per-customer profile/history memory store with TTL."""

    def __init__(self, *, default_ttl_s: float = 86400.0) -> None:
        self._default_ttl_s = max(0.1, float(default_ttl_s))
        self._entries: dict[tuple[str, str], dict[str, _MemoryEntry]] = {}

    def upsert_fact(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        fact_key: str,
        content: str,
        metadata: dict[str, Any] | None = None,
        ttl_s: float | None = None,
        now_monotonic: float | None = None,
    ) -> None:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_customer = self._clean_key(customer_id, "customer_id")
        clean_fact = self._clean_key(fact_key, "fact_key")
        text = content.strip()
        if not text:
            return

        now = time.monotonic() if now_monotonic is None else now_monotonic
        effective_ttl = self._default_ttl_s if ttl_s is None else max(0.1, float(ttl_s))
        scope = (clean_tenant, clean_customer)
        facts = self._entries.setdefault(scope, {})
        facts[clean_fact] = _MemoryEntry(
            tenant_id=clean_tenant,
            scope_id=clean_customer,
            content=text,
            metadata=dict(metadata or {}),
            expires_at_monotonic=now + effective_ttl,
            updated_at_monotonic=now,
        )

    def get_facts(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        now_monotonic: float | None = None,
    ) -> list[str]:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_customer = self._clean_key(customer_id, "customer_id")
        now = time.monotonic() if now_monotonic is None else now_monotonic
        scope = (clean_tenant, clean_customer)
        facts = self._entries.get(scope)
        if not facts:
            return []

        expired_keys = [k for k, v in facts.items() if now >= v.expires_at_monotonic]
        for k in expired_keys:
            del facts[k]
        if not facts:
            self._entries.pop(scope, None)
            return []

        ordered = sorted(facts.items(), key=lambda pair: pair[0])
        return [f"{k}: {v.content}" for k, v in ordered]

    def delete_customer(self, *, tenant_id: str, customer_id: str) -> int:
        clean_tenant = self._clean_key(tenant_id, "tenant_id")
        clean_customer = self._clean_key(customer_id, "customer_id")
        removed = self._entries.pop((clean_tenant, clean_customer), None)
        return len(removed) if removed else 0

    @staticmethod
    def _clean_key(value: str, field_name: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"{field_name} must be non-empty.")
        return cleaned


class ScopedMemoryCoordinator:
    """
    Combines ThreadMemoryStore and CustomerMemoryStore under a strict token budget
    and produces a deterministic memory_hash for composite cache keys.
    """

    def __init__(
        self,
        *,
        thread_store: ThreadMemoryStore,
        customer_store: CustomerMemoryStore,
        default_max_tokens: int = 256,
    ) -> None:
        self._thread_store = thread_store
        self._customer_store = customer_store
        self._default_max_tokens = max(16, int(default_max_tokens))

    def build_context(
        self,
        *,
        tenant_id: str,
        thread_id: str | None = None,
        customer_id: str | None = None,
        max_tokens: int | None = None,
        now_monotonic: float | None = None,
    ) -> BoundedMemorySlice:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id must be non-empty.")

        budget = self._default_max_tokens if max_tokens is None else max(0, int(max_tokens))
        raw_thread = (
            self._thread_store.get_turns(
                tenant_id=clean_tenant,
                thread_id=thread_id,
                now_monotonic=now_monotonic,
            )
            if thread_id
            else []
        )
        raw_customer = (
            self._customer_store.get_facts(
                tenant_id=clean_tenant,
                customer_id=customer_id,
                now_monotonic=now_monotonic,
            )
            if customer_id
            else []
        )

        selected_thread: list[str] = []
        selected_customer: list[str] = []
        used_tokens = 0
        truncated = False

        # Prioritize most recent thread turns first
        for turn in reversed(raw_thread):
            cost = estimate_tokens(turn)
            if used_tokens + cost <= budget:
                selected_thread.insert(0, turn)
                used_tokens += cost
            else:
                truncated = True

        # Fill remaining token budget with customer profile facts
        for fact in raw_customer:
            cost = estimate_tokens(fact)
            if used_tokens + cost <= budget:
                selected_customer.append(fact)
                used_tokens += cost
            else:
                truncated = True

        if not selected_thread and not selected_customer:
            mem_hash = "none"
        else:
            canonical = json.dumps(
                {
                    "tenant_id": clean_tenant,
                    "thread": selected_thread,
                    "customer": selected_customer,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            mem_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

        return BoundedMemorySlice(
            tenant_id=clean_tenant,
            thread_id=thread_id,
            customer_id=customer_id,
            max_tokens=budget,
            thread_items=selected_thread,
            customer_items=selected_customer,
            estimated_tokens=used_tokens,
            truncated=truncated,
            memory_hash=mem_hash,
        )
