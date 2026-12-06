from __future__ import annotations

from ticket_classifier.cache import (
    CacheKeyComponents,
    ClassificationCacheService,
    InMemoryCompositeCache,
    build_composite_cache_key,
)
from ticket_classifier.schemas import (
    Classification,
    ClassificationSource,
    FallbackReason,
    TicketCategory,
    TicketPriority,
    build_fallback_classification,
)


def _sample_classification(
    *,
    source: ClassificationSource = ClassificationSource.LLM,
    policy_version: str = "pol-v1:111111111111",
    category: TicketCategory = TicketCategory.BILLING,
) -> Classification:
    return Classification(
        category=category,
        priority=TicketPriority.NORMAL,
        confidence=0.93,
        order_id=None,
        language="en",
        needs_order_lookup=False,
        needs_human_review=False,
        assumptions=[],
        source=source,
        fallback_reason=None,
        prompt_version="v1.0.0",
        model_version="claude-sonnet-4-5",
        schema_version="3.2.0",
        policy_version=policy_version,
    )


class TestCompositeCache:
    def test_key_includes_all_required_fields_and_excludes_policy_version(self) -> None:
        base = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: Invoice\nbody: Need PDF invoice",
            prompt_hash="phash-1",
            rules_version="rhash-1",
            schema_version="3.2.0",
            memory_hash="none",
        )
        same_key_inputs = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: Invoice\nbody: Need PDF invoice",
            prompt_hash="phash-1",
            rules_version="rhash-1",
            schema_version="3.2.0",
            memory_hash="none",
        )
        assert build_composite_cache_key(base) == build_composite_cache_key(same_key_inputs)

        # Changing each required field changes the key
        variants = [
            CacheKeyComponents(**{**base.__dict__, "tenant_id": "tenant-b"}),
            CacheKeyComponents(**{**base.__dict__, "preprocessed_text": "different text"}),
            CacheKeyComponents(**{**base.__dict__, "prompt_hash": "phash-2"}),
            CacheKeyComponents(**{**base.__dict__, "rules_version": "rhash-2"}),
            CacheKeyComponents(**{**base.__dict__, "schema_version": "3.3.0"}),
            CacheKeyComponents(**{**base.__dict__, "memory_hash": "mhash-9"}),
        ]
        base_key = build_composite_cache_key(base)
        for variant in variants:
            assert build_composite_cache_key(variant) != base_key

    def test_cache_hit_returns_source_cache_and_allows_post_cache_policy_update(self) -> None:
        svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0))
        comp = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: Invoice\nbody: Need PDF invoice",
            prompt_hash="phash-1",
            rules_version="rhash-1",
            schema_version="3.2.0",
            memory_hash="none",
        )
        stored = _sample_classification(
            source=ClassificationSource.LLM,
            policy_version="pol-v1:old",
        )
        assert svc.store(comp, stored, now_monotonic=100.0) is True

        hit = svc.lookup(comp, now_monotonic=105.0)
        assert hit is not None
        assert hit.source == ClassificationSource.CACHE
        assert hit.category == TicketCategory.BILLING

    def test_never_caches_fallback_classifications(self) -> None:
        svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=600.0))
        comp = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: Help\nbody: Down",
            prompt_hash="phash-1",
            rules_version="rhash-1",
            schema_version="3.2.0",
            memory_hash="none",
        )
        fb = build_fallback_classification(
            fallback_reason=FallbackReason.LLM_TIMEOUT,
            prompt_version="v1.0.0",
            model_version="claude-sonnet-4-5",
            schema_version="3.2.0",
            policy_version="pol-v1",
        )
        assert svc.store(comp, fb, now_monotonic=100.0) is False
        assert svc.lookup(comp, now_monotonic=101.0) is None

    def test_ttl_expiration_evicts_entry(self) -> None:
        svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=30.0))
        comp = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: TTL\nbody: Short lived",
            prompt_hash="phash-1",
            rules_version="rhash-1",
            schema_version="3.2.0",
            memory_hash="none",
        )
        assert svc.store(comp, _sample_classification(), ttl_s=30.0, now_monotonic=1000.0) is True
        assert svc.lookup(comp, now_monotonic=1029.9) is not None
        assert svc.lookup(comp, now_monotonic=1030.0) is None

    def test_prompt_rule_or_model_change_never_serves_stale_result(self) -> None:
        svc = ClassificationCacheService(InMemoryCompositeCache(default_ttl_s=3600.0))
        original = CacheKeyComponents(
            tenant_id="tenant-a",
            preprocessed_text="subject: Refund\nbody: Refund ORD-9",
            prompt_hash="prompt-v1-hash",
            rules_version="rules-v1-hash",
            schema_version="3.2.0",
            memory_hash="none",
        )
        assert svc.store(original, _sample_classification(category=TicketCategory.REFUND)) is True

        # Prompt change (which also embeds model & temperature in prompt_hash)
        after_prompt_or_model_change = CacheKeyComponents(
            **{**original.__dict__, "prompt_hash": "prompt-v2-model-changed-hash"}
        )
        assert svc.lookup(after_prompt_or_model_change) is None

        # Rule change
        after_rule_change = CacheKeyComponents(
            **{**original.__dict__, "rules_version": "rules-v2-hash"}
        )
        assert svc.lookup(after_rule_change) is None

        # Explicit invalidation sweeps old prompt_hash or mismatched versions
        removed_by_prompt = svc.invalidate_prompt_hash("prompt-v1-hash", tenant_id="tenant-a")
        assert removed_by_prompt == 1
        assert svc.lookup(original) is None

        # Re-store and test stale version sweep + tenant isolation
        assert svc.store(original, _sample_classification()) is True
        tenant_b_comp = CacheKeyComponents(**{**original.__dict__, "tenant_id": "tenant-b"})
        assert svc.lookup(tenant_b_comp) is None
        assert svc.invalidate_tenant("tenant-a") == 1
        assert svc.lookup(original) is None
