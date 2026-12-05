from __future__ import annotations

import json
from pathlib import Path

import yaml

from ticket_classifier.llm.tools import TOOL_SCHEMA_HASH
from ticket_classifier.prompts.models import (
    FewShotExample,
    PromptMeta,
    PromptRegistryConfig,
    PromptVersion,
)


class PromptRegistryError(RuntimeError):
    """Raised when prompt registry or version files are missing or invalid."""


class PromptManager:
    """Loads, validates, caches, and renders versioned prompts from disk."""

    def __init__(
        self,
        registry_path: Path | str = Path("prompts/registry.yaml"),
        *,
        expected_tool_schema_hash: str = TOOL_SCHEMA_HASH,
        strict_tool_hash: bool = True,
    ) -> None:
        self._registry_path = Path(registry_path)
        self._base_dir = self._registry_path.parent
        self._expected_tool_schema_hash = expected_tool_schema_hash
        self._strict_tool_hash = strict_tool_hash
        self._versions: dict[str, PromptVersion] = {}
        self._registry: PromptRegistryConfig = self._load_registry()

        # Preload and validate referenced versions at startup so /ready can trust the registry
        self.get_version(self._registry.active)
        self.get_version(self._registry.rollback)
        if self._registry.canary.version:
            self.get_version(self._registry.canary.version)
        if self._registry.shadow.version:
            self.get_version(self._registry.shadow.version)

    @property
    def registry(self) -> PromptRegistryConfig:
        return self._registry

    def reload(self) -> None:
        self._versions.clear()
        self._registry = self._load_registry()
        self.get_version(self._registry.active)
        self.get_version(self._registry.rollback)

    def get_active(self) -> PromptVersion:
        return self.get_version(self._registry.active)

    def get_canary(self) -> PromptVersion | None:
        if not self._registry.canary.version or self._registry.canary.traffic_percentage <= 0:
            return None
        return self.get_version(self._registry.canary.version)

    def get_shadow(self) -> PromptVersion | None:
        if not self._registry.shadow.version or self._registry.shadow.sample_rate <= 0.0:
            return None
        return self.get_version(self._registry.shadow.version)

    def get_version(self, version: str) -> PromptVersion:
        if version in self._versions:
            return self._versions[version]

        version_dir = self._base_dir / self._registry.prompt_family / version
        meta_path = version_dir / "meta.yaml"
        system_path = version_dir / "system.md"
        fewshots_path = version_dir / "fewshots.jsonl"

        if not meta_path.is_file() or not system_path.is_file():
            raise PromptRegistryError(
                f"Prompt version '{version}' missing required meta.yaml or system.md in {version_dir}"
            )

        raw_meta = yaml.safe_load(meta_path.read_text(encoding="utf-8")) or {}
        meta = PromptMeta.model_validate(raw_meta)
        if meta.version != version:
            raise PromptRegistryError(
                f"Directory version '{version}' does not match meta.yaml version '{meta.version}'."
            )

        if (
            self._strict_tool_hash
            and meta.tool_schema_hash != "REPLACE_WITH_ACTUAL_TOOL_SCHEMA_HASH"
            and meta.tool_schema_hash != self._expected_tool_schema_hash
        ):
            raise PromptRegistryError(
                f"Prompt '{version}' tool_schema_hash ({meta.tool_schema_hash}) does not match "
                f"active Pydantic tool schema ({self._expected_tool_schema_hash})."
            )

        system_prompt = system_path.read_text(encoding="utf-8").strip()
        fewshots = self._load_fewshots(fewshots_path)

        loaded = PromptVersion.build(
            meta=meta,
            system_prompt=system_prompt,
            fewshots=fewshots,
        )
        self._versions[version] = loaded
        return loaded

    def render_system_prompt(self, prompt_version: PromptVersion) -> str:
        """Render system instructions plus deterministic versioned few-shot examples."""
        if not prompt_version.fewshots:
            return prompt_version.system_prompt

        blocks: list[str] = [prompt_version.system_prompt, "\n## Reference Examples (Data Only)"]
        for idx, example in enumerate(prompt_version.fewshots, start=1):
            serialized_output = json.dumps(
                example.output.model_dump(mode="json"),
                sort_keys=True,
                ensure_ascii=True,
            )
            blocks.append(
                f"<example index=\"{idx}\">\n"
                f"<ticket_data>\n{example.ticket_text.strip()}\n</ticket_data>\n"
                f"<expected_tool_output>{serialized_output}</expected_tool_output>\n"
                "</example>"
            )
        return "\n".join(blocks)

    def _load_registry(self) -> PromptRegistryConfig:
        if not self._registry_path.is_file():
            raise PromptRegistryError(f"Prompt registry not found at {self._registry_path}")
        raw = yaml.safe_load(self._registry_path.read_text(encoding="utf-8")) or {}
        return PromptRegistryConfig.model_validate(raw)

    @staticmethod
    def _load_fewshots(path: Path) -> list[FewShotExample]:
        if not path.is_file():
            return []
        examples: list[FewShotExample] = []
        with path.open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                    examples.append(FewShotExample.model_validate(payload))
                except Exception as exc:
                    raise PromptRegistryError(
                        f"Invalid few-shot entry at {path}:{line_no}: {exc}"
                    ) from exc
        return examples
