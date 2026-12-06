from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Protocol

from ticket_classifier.schemas import Classification, ClassificationSource


@dataclass(frozen=True)
class CacheKeyComponents:
    """
    Canonical inputs to the composite cache key.
    Intentionally excludes policy_version so policy threshold/review changes
    re-evaluate policy on cached classifications without recomputing the LLM.
    """

    tenant_id: str
    preprocessed_text: str
    prompt_hash: str
    rules_version: str
    schema_version: str
    memory_hash: str = "none"


def build_composite_cache_key(components: CacheKeyComponents) -> str:
    """Compute a tenant-prefixed SHA-256 cache key over all cache-relevant inputs."""
    canonical = json.dumps(
        {
            "tenant_id": components.tenant_id,
            "preprocessed_text": components.preprocessed_text,
            "prompt_hash": components.prompt_hash,
            "rules_version": components.rules_version,
            "schema_version": components.schema_version,
            "memory_hash": components.memory_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"cls:{components.tenant_id}:{digest}"


@dataclass
class _CacheEntry:
    key: str
    tenant_id: str
    prompt_hash: str
    rules_version: str
    schema_version: str
    classification_json: str
    expires_at_monotonic: float


class CacheBackend(Protocol):
    """Protocol for cache storage backends (in-memory, Redis, etc.)."""

    def get(self, key: str, *, now_monotonic: float | None = None) -> Classification | None: ...

    def set(
        self,
        key: str,
        classification: Classification,
        *,
        tenant_id: str,
        prompt_hash: str,
        rules_version: str,
        schema_version: str,
        ttl_s: float,
        now_monotonic: float | None = None,
    ) -> bool: ...

    def invalidate_tenant(self, tenant_id: str) -> int: ...

    def invalidate_prompt_hash(self, prompt_hash: str, *, tenant_id: str | None = None) -> int: ...

    def invalidate_version_mismatch(
        self,
        *,
        active_prompt_hash: str,
        active_rules_version: str,
        active_schema_version: str,
        tenant_id: str | None = None,
    ) -> int: ...


class InMemoryCompositeCache:
    """
    Tenant-isolated composite cache with TTL and strict no-fallback caching.
    Can be swapped for a Redis backend implementing CacheBackend in production.
    """

    def __init__(self, *, default_ttl_s: float = 3600.0) -> None:
        self._default_ttl_s = max(1.0, float(default_ttl_s))
        self._entries: dict[str, _CacheEntry] = {}

    @property
    def default_ttl_s(self) -> float:
        return self._default_ttl_s

    def get(self, key: str, *, now_monotonic: float | None = None) -> Classification | None:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        entry = self._entries.get(key)
        if entry is None:
            return None
        if now >= entry.expires_at_monotonic:
            del self._entries[key]
            return None
        return Classification.model_validate_json(entry.classification_json)

    def set(
        self,
        key: str,
        classification: Classification,
        *,
        tenant_id: str,
        prompt_hash: str,
        rules_version: str,
        schema_version: str,
        ttl_s: float | None = None,
        now_monotonic: float | None = None,
    ) -> bool:
        # Never cache fallback responses or entries with a fallback_reason
        if (
            classification.source == ClassificationSource.FALLBACK
            or classification.fallback_reason is not None
        ):
            return False

        effective_ttl = self._default_ttl_s if ttl_s is None else max(0.1, float(ttl_s))
        now = time.monotonic() if now_monotonic is None else now_monotonic
        self._entries[key] = _CacheEntry(
            key=key,
            tenant_id=tenant_id,
            prompt_hash=prompt_hash,
            rules_version=rules_version,
            schema_version=schema_version,
            classification_json=classification.model_dump_json(),
            expires_at_monotonic=now + effective_ttl,
        )
        return True

    def invalidate_tenant(self, tenant_id: str) -> int:
        to_delete = [k for k, v in self._entries.items() if v.tenant_id == tenant_id]
        for key in to_delete:
            del self._entries[key]
        return len(to_delete)

    def invalidate_prompt_hash(self, prompt_hash: str, *, tenant_id: str | None = None) -> int:
        to_delete = [
            k
            for k, v in self._entries.items()
            if v.prompt_hash == prompt_hash and (tenant_id is None or v.tenant_id == tenant_id)
        ]
        for key in to_delete:
            del self._entries[key]
        return len(to_delete)

    def invalidate_version_mismatch(
        self,
        *,
        active_prompt_hash: str,
        active_rules_version: str,
        active_schema_version: str,
        tenant_id: str | None = None,
    ) -> int:
        to_delete = [
            k
            for k, v in self._entries.items()
            if (tenant_id is None or v.tenant_id == tenant_id)
            and (
                v.prompt_hash != active_prompt_hash
                or v.rules_version != active_rules_version
                or v.schema_version != active_schema_version
            )
        ]
        for key in to_delete:
            del self._entries[key]
        return len(to_delete)


class ClassificationCacheService:
    """High-level composite cache wrapper returning source='cache' on hit."""

    def __init__(
        self,
        backend: CacheBackend,
        *,
        default_ttl_s: float = 3600.0,
    ) -> None:
        self._backend = backend
        self._default_ttl_s = default_ttl_s

    def key_for(self, components: CacheKeyComponents) -> str:
        return build_composite_cache_key(components)

    def lookup(
        self,
        components: CacheKeyComponents,
        *,
        now_monotonic: float | None = None,
    ) -> Classification | None:
        key = build_composite_cache_key(components)
        hit = self._backend.get(key, now_monotonic=now_monotonic)
        if hit is None:
            return None
        if hit.source == ClassificationSource.FALLBACK or hit.fallback_reason is not None:
            return None
        return hit.model_copy(update={"source": ClassificationSource.CACHE})

    def store(
        self,
        components: CacheKeyComponents,
        classification: Classification,
        *,
        ttl_s: float | None = None,
        now_monotonic: float | None = None,
    ) -> bool:
        key = build_composite_cache_key(components)
        return self._backend.set(
            key,
            classification,
            tenant_id=components.tenant_id,
            prompt_hash=components.prompt_hash,
            rules_version=components.rules_version,
            schema_version=components.schema_version,
            ttl_s=self._default_ttl_s if ttl_s is None else ttl_s,
            now_monotonic=now_monotonic,
        )

    def invalidate_tenant(self, tenant_id: str) -> int:
        return self._backend.invalidate_tenant(tenant_id)

    def invalidate_prompt_hash(self, prompt_hash: str, *, tenant_id: str | None = None) -> int:
        return self._backend.invalidate_prompt_hash(prompt_hash, tenant_id=tenant_id)

    def invalidate_stale_versions(
        self,
        *,
        active_prompt_hash: str,
        active_rules_version: str,
        active_schema_version: str,
        tenant_id: str | None = None,
    ) -> int:
        return self._backend.invalidate_version_mismatch(
            active_prompt_hash=active_prompt_hash,
            active_rules_version=active_rules_version,
            active_schema_version=active_schema_version,
            tenant_id=tenant_id,
        )
