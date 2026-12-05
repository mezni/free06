from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH, compute_tool_schema_hash
from ticket_classifier.prompts.manager import PromptManager, PromptRegistryError
from ticket_classifier.prompts.models import FewShotExample, PromptMeta, PromptVersion
from ticket_classifier.schemas import LLMClassificationToolInput, TicketCategory, TicketPriority


def build_composite_cache_key(
    *,
    preprocessed_text: str,
    prompt_hash: str,
    rules_version: str,
    schema_version: str,
    tenant_id: str,
    memory_hash: str = "none",
) -> str:
    """Canonical composite cache key per blueprint v3.2 (excludes policy_version)."""
    material = json.dumps(
        {
            "text": preprocessed_text,
            "prompt_hash": prompt_hash,
            "rules_version": rules_version,
            "schema_version": schema_version,
            "tenant_id": tenant_id,
            "memory_hash": memory_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"cls:{tenant_id}:{digest}"


def _base_meta(**overrides: object) -> PromptMeta:
    data: dict[str, object] = {
        "version": "v1.0.0",
        "model": "claude-sonnet-4-5",
        "temperature": 0.0,
        "max_tokens": 384,
        "tool_schema_hash": TOOL_SCHEMA_HASH,
        "description": "Base test prompt",
    }
    data.update(overrides)
    return PromptMeta.model_validate(data)


def _sample_fewshot(text: str = "subject: Refund\nbody: Refund ORD-1") -> FewShotExample:
    return FewShotExample(
        ticket_text=text,
        output=LLMClassificationToolInput(
            category=TicketCategory.REFUND,
            priority=TicketPriority.NORMAL,
            confidence=0.95,
            order_id="ORD-1",
            language="en",
            needs_order_lookup=True,
            assumptions=[],
        ),
    )


class TestPromptHashAndCacheKey:
    def test_identical_inputs_produce_identical_prompt_hash(self) -> None:
        p1 = PromptVersion.build(
            meta=_base_meta(),
            system_prompt="Classify support tickets.",
            fewshots=[_sample_fewshot()],
        )
        p2 = PromptVersion.build(
            meta=_base_meta(),
            system_prompt="  Classify support tickets.  ",
            fewshots=[_sample_fewshot()],
        )
        assert p1.prompt_hash == p2.prompt_hash

    def test_changing_model_changes_prompt_hash_and_cache_key(self) -> None:
        base = PromptVersion.build(
            meta=_base_meta(model="claude-sonnet-4-5"),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        changed = PromptVersion.build(
            meta=_base_meta(model="claude-haiku-4-5"),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        assert base.prompt_hash != changed.prompt_hash

        key_base = build_composite_cache_key(
            preprocessed_text="Where is ORD-1?",
            prompt_hash=base.prompt_hash,
            rules_version="rules-v1",
            schema_version="3.2.0",
            tenant_id="tenant-a",
        )
        key_changed = build_composite_cache_key(
            preprocessed_text="Where is ORD-1?",
            prompt_hash=changed.prompt_hash,
            rules_version="rules-v1",
            schema_version="3.2.0",
            tenant_id="tenant-a",
        )
        assert key_base != key_changed

    def test_changing_temperature_changes_prompt_hash_and_cache_key(self) -> None:
        base = PromptVersion.build(
            meta=_base_meta(temperature=0.0),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        changed = PromptVersion.build(
            meta=_base_meta(temperature=0.2),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        assert base.prompt_hash != changed.prompt_hash
        assert build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=base.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        ) != build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=changed.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        )

    def test_changing_fewshots_changes_prompt_hash_and_cache_key(self) -> None:
        base = PromptVersion.build(
            meta=_base_meta(),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot("subject: A\nbody: Refund ORD-1")],
        )
        changed = PromptVersion.build(
            meta=_base_meta(),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot("subject: B\nbody: Refund ORD-2")],
        )
        assert base.prompt_hash != changed.prompt_hash
        assert build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=base.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        ) != build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=changed.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        )

    def test_changing_tool_schema_changes_prompt_hash_and_cache_key(self) -> None:
        altered_tool_hash = compute_tool_schema_hash({"name": "classify_support_ticket", "v": 2})
        assert altered_tool_hash != TOOL_SCHEMA_HASH

        base = PromptVersion.build(
            meta=_base_meta(tool_schema_hash=TOOL_SCHEMA_HASH),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        changed = PromptVersion.build(
            meta=_base_meta(tool_schema_hash=altered_tool_hash),
            system_prompt="System instructions",
            fewshots=[_sample_fewshot()],
        )
        assert base.prompt_hash != changed.prompt_hash
        assert build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=base.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        ) != build_composite_cache_key(
            preprocessed_text="text",
            prompt_hash=changed.prompt_hash,
            rules_version="r1",
            schema_version="3.2.0",
            tenant_id="t1",
        )


class TestPromptManagerDiskLoading:
    def test_loads_versioned_prompt_and_renders_fewshots(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        v_dir = prompts_dir / "classify" / "v1.0.0"
        v_dir.mkdir(parents=True)

        (prompts_dir / "registry.yaml").write_text(
            yaml.safe_dump(
                {
                    "schema_version": "1.0",
                    "prompt_family": "classify",
                    "active": "v1.0.0",
                    "rollback": "v1.0.0",
                }
            ),
            encoding="utf-8",
        )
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
        (v_dir / "system.md").write_text("Classify tickets strictly as data.", encoding="utf-8")
        (v_dir / "fewshots.jsonl").write_text(
            json.dumps(_sample_fewshot().model_dump(mode="json")) + "\n",
            encoding="utf-8",
        )

        manager = PromptManager(prompts_dir / "registry.yaml")
        active = manager.get_active()
        assert active.version == "v1.0.0"
        assert len(active.fewshots) == 1
        rendered = manager.render_system_prompt(active)
        assert "Classify tickets strictly as data." in rendered
        assert "<expected_tool_output>" in rendered

    def test_mismatched_tool_schema_hash_raises_when_strict(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        v_dir = prompts_dir / "classify" / "v1.0.0"
        v_dir.mkdir(parents=True)

        (prompts_dir / "registry.yaml").write_text(
            yaml.safe_dump({"active": "v1.0.0", "rollback": "v1.0.0"}),
            encoding="utf-8",
        )
        (v_dir / "meta.yaml").write_text(
            yaml.safe_dump(
                {
                    "version": "v1.0.0",
                    "model": "claude-sonnet-4-5",
                    "temperature": 0.0,
                    "max_tokens": 384,
                    "tool_schema_hash": "00000000deadbeef",
                }
            ),
            encoding="utf-8",
        )
        (v_dir / "system.md").write_text("System", encoding="utf-8")

        with pytest.raises(PromptRegistryError, match="tool_schema_hash"):
            PromptManager(prompts_dir / "registry.yaml", strict_tool_hash=True)
