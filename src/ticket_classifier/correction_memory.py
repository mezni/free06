from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from ticket_classifier.db.models import CorrectionRecord
from ticket_classifier.db.repository import PersistenceRepository
from ticket_classifier.memory_stores import estimate_tokens
from ticket_classifier.schemas import TicketCategory, TicketPriority


@dataclass(frozen=True)
class ApprovedCorrectionExample:
    """Approved human correction example available for few-shot retrieval."""

    correction_id: str
    tenant_id: str
    ticket_excerpt: str
    category: TicketCategory
    priority: TicketPriority
    notes: str | None = None


@dataclass(frozen=True)
class RetrievedFewShotContext:
    """Budgeted few-shot examples retrieved from approved corrections."""

    tenant_id: str
    examples: list[ApprovedCorrectionExample] = field(default_factory=list)
    formatted_block: str = ""
    estimated_tokens: int = 0
    memory_hash: str = "none"


_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


class CorrectionMemoryStore:
    """
    Tenant-isolated store of approved corrections for few-shot prompt augmentation.
    Pending or unapproved corrections are never indexed into active few-shot retrieval.
    """

    def __init__(self) -> None:
        self._by_tenant: dict[str, list[ApprovedCorrectionExample]] = {}

    def record_approved_correction(
        self,
        *,
        tenant_id: str,
        correction_id: str,
        ticket_excerpt: str,
        category: TicketCategory,
        priority: TicketPriority,
        status: str = "approved",
        notes: str | None = None,
    ) -> bool:
        clean_tenant = (tenant_id or "").strip()
        clean_id = (correction_id or "").strip()
        excerpt = (ticket_excerpt or "").strip()
        if not clean_tenant or not clean_id or not excerpt:
            raise ValueError("tenant_id, correction_id, and ticket_excerpt must be non-empty.")

        # Strictly ignore non-approved corrections
        if status.strip().lower() != "approved":
            return False

        example = ApprovedCorrectionExample(
            correction_id=clean_id,
            tenant_id=clean_tenant,
            ticket_excerpt=excerpt,
            category=category,
            priority=priority,
            notes=notes.strip() if notes else None,
        )
        bucket = self._by_tenant.setdefault(clean_tenant, [])
        existing_idx = next(
            (i for i, item in enumerate(bucket) if item.correction_id == clean_id),
            None,
        )
        if existing_idx is not None:
            bucket[existing_idx] = example
        else:
            bucket.append(example)
        return True

    def sync_from_repository(
        self,
        *,
        repo: PersistenceRepository,
        tenant_id: str,
        corrections: list[CorrectionRecord],
        excerpts_by_classification_id: dict[str, str],
    ) -> int:
        """Ingest only approved corrections belonging to tenant_id."""
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id must be non-empty.")

        ingested = 0
        for rec in corrections:
            if rec.tenant_id != clean_tenant:
                continue
            if (rec.status or "").strip().lower() != "approved":
                continue
            excerpt = excerpts_by_classification_id.get(rec.classification_id, "").strip()
            if not excerpt:
                excerpt = f"classification={rec.classification_id} notes={rec.notes or ''}".strip()
            stored = self.record_approved_correction(
                tenant_id=clean_tenant,
                correction_id=rec.id,
                ticket_excerpt=excerpt,
                category=TicketCategory(rec.corrected_category),
                priority=TicketPriority(rec.corrected_priority),
                status=rec.status,
                notes=rec.notes,
            )
            if stored:
                ingested += 1
        return ingested

    def list_approved(self, *, tenant_id: str) -> list[ApprovedCorrectionExample]:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            return []
        return list(self._by_tenant.get(clean_tenant, []))

    def delete_tenant_corrections(self, *, tenant_id: str) -> int:
        clean_tenant = (tenant_id or "").strip()
        removed = self._by_tenant.pop(clean_tenant, None)
        return len(removed) if removed else 0

    def retrieve_few_shots(
        self,
        *,
        tenant_id: str,
        query_text: str,
        top_k: int = 3,
        max_tokens: int = 300,
    ) -> RetrievedFewShotContext:
        clean_tenant = (tenant_id or "").strip()
        if not clean_tenant:
            raise ValueError("tenant_id must be non-empty.")

        candidates = self._by_tenant.get(clean_tenant, [])
        if not candidates or top_k <= 0 or max_tokens <= 0:
            return RetrievedFewShotContext(tenant_id=clean_tenant)

        query_tokens = _tokenize(query_text)
        scored: list[tuple[float, int, ApprovedCorrectionExample]] = []
        for idx, ex in enumerate(candidates):
            ex_tokens = _tokenize(f"{ex.ticket_excerpt} {ex.notes or ''}")
            if not query_tokens or not ex_tokens:
                overlap = 0.0
            else:
                overlap = len(query_tokens & ex_tokens) / len(query_tokens | ex_tokens)
            # Prefer higher lexical overlap, breaking ties toward newer corrections (higher index)
            scored.append((overlap, idx, ex))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        selected: list[ApprovedCorrectionExample] = []
        used_tokens = 0
        lines: list[str] = []

        for _score, _idx, ex in scored:
            if len(selected) >= top_k:
                break
            line = (
                f'Ticket: "{ex.ticket_excerpt}" -> '
                f"category={ex.category.value}, priority={ex.priority.value}"
            )
            line_tokens = estimate_tokens(line)
            if used_tokens + line_tokens <= max_tokens:
                selected.append(ex)
                lines.append(line)
                used_tokens += line_tokens

        if not selected:
            return RetrievedFewShotContext(tenant_id=clean_tenant)

        formatted_block = "Approved Correction Few-Shot Examples:\n" + "\n".join(
            f"- {ln}" for ln in lines
        )
        canonical = json.dumps(
            {
                "tenant_id": clean_tenant,
                "ids": [ex.correction_id for ex in selected],
                "categories": [ex.category.value for ex in selected],
                "priorities": [ex.priority.value for ex in selected],
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        mem_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

        return RetrievedFewShotContext(
            tenant_id=clean_tenant,
            examples=selected,
            formatted_block=formatted_block,
            estimated_tokens=used_tokens,
            memory_hash=mem_hash,
        )
