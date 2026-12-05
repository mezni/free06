from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ticket_classifier.schemas import LLMClassificationToolInput


class PromptMeta(BaseModel):
    """Validated representation of prompts/classify/<version>/meta.yaml."""

    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=128)
    temperature: float = Field(ge=0.0, le=1.0)
    max_tokens: int = Field(ge=64, le=4096)
    tool_schema_hash: str = Field(min_length=8, max_length=128)
    description: str = Field(default="", max_length=500)


class FewShotExample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_text: str = Field(min_length=1, max_length=8000)
    output: LLMClassificationToolInput


class CanaryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str | None = None
    traffic_percentage: int = Field(default=0, ge=0, le=100)
    max_fallback_rate: float = Field(default=0.05, ge=0.0, le=1.0)
    max_disagreement_rate: float = Field(default=0.15, ge=0.0, le=1.0)


class ShadowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str | None = None
    sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)


class PromptRegistryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default="1.0")
    prompt_family: str = Field(default="classify")
    active: str = Field(min_length=1)
    rollback: str = Field(min_length=1)
    canary: CanaryConfig = Field(default_factory=CanaryConfig)
    shadow: ShadowConfig = Field(default_factory=ShadowConfig)


class PromptVersion(BaseModel):
    """Immutable loaded prompt bundle with deterministic prompt_hash."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    meta: PromptMeta
    system_prompt: str = Field(min_length=1)
    fewshots: tuple[FewShotExample, ...] = ()
    prompt_hash: str = Field(min_length=64, max_length=64)

    @property
    def version(self) -> str:
        return self.meta.version

    @property
    def model(self) -> str:
        return self.meta.model

    @property
    def temperature(self) -> float:
        return self.meta.temperature

    @property
    def max_tokens(self) -> int:
        return self.meta.max_tokens

    @property
    def tool_schema_hash(self) -> str:
        return self.meta.tool_schema_hash

    @classmethod
    def build(
        cls,
        *,
        meta: PromptMeta,
        system_prompt: str,
        fewshots: list[FewShotExample] | tuple[FewShotExample, ...],
    ) -> PromptVersion:
        frozen_fewshots = tuple(fewshots)
        digest = compute_prompt_hash(
            meta=meta,
            system_prompt=system_prompt,
            fewshots=frozen_fewshots,
        )
        return cls(
            meta=meta,
            system_prompt=system_prompt,
            fewshots=frozen_fewshots,
            prompt_hash=digest,
        )


def compute_prompt_hash(
    *,
    meta: PromptMeta,
    system_prompt: str,
    fewshots: tuple[FewShotExample, ...] | list[FewShotExample],
) -> str:
    """Deterministic SHA-256 over model, generation params, tool_schema_hash, system.md, and fewshots."""
    canonical_payload: dict[str, Any] = {
        "version": meta.version,
        "model": meta.model,
        "temperature": float(meta.temperature),
        "max_tokens": int(meta.max_tokens),
        "tool_schema_hash": meta.tool_schema_hash,
        "system_prompt": system_prompt.strip(),
        "fewshots": [
            {
                "ticket_text": item.ticket_text.strip(),
                "output": item.output.model_dump(mode="json"),
            }
            for item in fewshots
        ],
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
