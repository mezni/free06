from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable

from ticket_classifier.schemas import Classification, TicketIn


@dataclass
class RolloutConfig:
    """Live runtime rollout configuration (mutable without redeploy)."""

    active_version: str
    previous_version: str
    canary_version: str | None = None
    canary_weight: float = 0.0
    shadow_version: str | None = None
    shadow_enabled: bool = False
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_by: str = "system"
    audit_events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ShadowComparisonRecord:
    """Captured comparison between primary and shadow classifications."""

    tenant_id: str
    ticket_id: str
    primary_version: str
    shadow_version: str
    primary_category: str
    shadow_category: str
    primary_priority: str
    shadow_priority: str
    agreed: bool
    shadow_latency_ms: float
    shadow_error: str | None = None
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class RolloutExecutionResult:
    """Outcome of executing a classification under active/canary/shadow rollout rules."""

    classification: Classification
    served_version: str
    is_canary: bool
    shadow_record: ShadowComparisonRecord | None = None


ClassifierRunner = Callable[[TicketIn, str], Classification]


class ShadowCanaryRolloutController:
    """
    Manages canary traffic splitting, shadow execution, live promotion, and instant
    rollback without requiring a service deploy.
    """

    def __init__(
        self,
        *,
        active_version: str,
        previous_version: str | None = None,
        canary_version: str | None = None,
        canary_weight: float = 0.0,
        shadow_version: str | None = None,
        shadow_enabled: bool = False,
        max_shadow_records: int = 2000,
    ) -> None:
        self._lock = threading.RLock()
        self._config = RolloutConfig(
            active_version=active_version,
            previous_version=previous_version or active_version,
            canary_version=canary_version,
            canary_weight=self._clamp_weight(canary_weight),
            shadow_version=shadow_version,
            shadow_enabled=bool(shadow_enabled and shadow_version),
        )
        self._max_shadow_records = max(10, int(max_shadow_records))
        self._shadow_records: list[ShadowComparisonRecord] = []

    @staticmethod
    def _clamp_weight(weight: float) -> float:
        w = float(weight)
        if w < 0.0:
            return 0.0
        if w > 1.0:
            return 1.0
        return round(w, 4)

    @staticmethod
    def _bucket_for_ticket(tenant_id: str, ticket_id: str) -> float:
        digest = hashlib.sha256(f"{tenant_id}:{ticket_id}".encode("utf-8")).hexdigest()
        # Map first 8 hex chars to [0.0, 1.0)
        return int(digest[:8], 16) / float(0x1_0000_0000)

    def get_config(self) -> RolloutConfig:
        with self._lock:
            return RolloutConfig(
                active_version=self._config.active_version,
                previous_version=self._config.previous_version,
                canary_version=self._config.canary_version,
                canary_weight=self._config.canary_weight,
                shadow_version=self._config.shadow_version,
                shadow_enabled=self._config.shadow_enabled,
                updated_at=self._config.updated_at,
                updated_by=self._config.updated_by,
                audit_events=list(self._config.audit_events),
            )

    def configure_canary(
        self,
        *,
        canary_version: str | None,
        canary_weight: float,
        actor_id: str,
    ) -> RolloutConfig:
        with self._lock:
            clamped = self._clamp_weight(canary_weight)
            self._config.canary_version = canary_version if clamped > 0.0 else None
            self._config.canary_weight = clamped if canary_version else 0.0
            self._config.updated_at = datetime.now(UTC)
            self._config.updated_by = actor_id
            self._config.audit_events.append(
                {
                    "action": "configure_canary",
                    "canary_version": self._config.canary_version,
                    "canary_weight": self._config.canary_weight,
                    "actor_id": actor_id,
                    "timestamp": self._config.updated_at.isoformat(),
                }
            )
            return self.get_config()

    def configure_shadow(
        self,
        *,
        shadow_version: str | None,
        enabled: bool,
        actor_id: str,
    ) -> RolloutConfig:
        with self._lock:
            self._config.shadow_version = shadow_version
            self._config.shadow_enabled = bool(enabled and shadow_version)
            self._config.updated_at = datetime.now(UTC)
            self._config.updated_by = actor_id
            self._config.audit_events.append(
                {
                    "action": "configure_shadow",
                    "shadow_version": self._config.shadow_version,
                    "shadow_enabled": self._config.shadow_enabled,
                    "actor_id": actor_id,
                    "timestamp": self._config.updated_at.isoformat(),
                }
            )
            return self.get_config()

    def promote_canary_or_version(
        self,
        *,
        target_version: str | None = None,
        actor_id: str,
    ) -> RolloutConfig:
        """Promote the canary version (or explicit target_version) to active without a deploy."""
        with self._lock:
            dest = target_version or self._config.canary_version
            if not dest:
                raise ValueError("No canary_version or target_version available to promote.")
            prior_active = self._config.active_version
            self._config.previous_version = prior_active
            self._config.active_version = dest
            if self._config.canary_version == dest:
                self._config.canary_version = None
                self._config.canary_weight = 0.0
            self._config.updated_at = datetime.now(UTC)
            self._config.updated_by = actor_id
            self._config.audit_events.append(
                {
                    "action": "promote_without_deploy",
                    "from_version": prior_active,
                    "to_version": dest,
                    "actor_id": actor_id,
                    "timestamp": self._config.updated_at.isoformat(),
                }
            )
            return self.get_config()

    def rollback_without_deploy(
        self,
        *,
        actor_id: str,
        target_version: str | None = None,
    ) -> RolloutConfig:
        """Roll back active_version to previous_version (or target_version) without a deploy."""
        with self._lock:
            dest = target_version or self._config.previous_version
            if not dest:
                raise ValueError("No rollback target version available.")
            prior_active = self._config.active_version
            self._config.active_version = dest
            self._config.previous_version = prior_active
            self._config.canary_version = None
            self._config.canary_weight = 0.0
            self._config.updated_at = datetime.now(UTC)
            self._config.updated_by = actor_id
            self._config.audit_events.append(
                {
                    "action": "rollback_without_deploy",
                    "from_version": prior_active,
                    "to_version": dest,
                    "actor_id": actor_id,
                    "timestamp": self._config.updated_at.isoformat(),
                }
            )
            return self.get_config()

    def select_version_for_request(
        self,
        *,
        tenant_id: str,
        ticket_id: str,
    ) -> tuple[str, bool]:
        with self._lock:
            active = self._config.active_version
            canary_ver = self._config.canary_version
            weight = self._config.canary_weight

        if canary_ver and weight > 0.0:
            if weight >= 1.0 or self._bucket_for_ticket(tenant_id, ticket_id) < weight:
                return canary_ver, True
        return active, False

    def execute(
        self,
        *,
        tenant_id: str,
        ticket: TicketIn,
        runner: ClassifierRunner,
        shadow_runner: ClassifierRunner | None = None,
    ) -> RolloutExecutionResult:
        served_version, is_canary = self.select_version_for_request(
            tenant_id=tenant_id,
            ticket_id=ticket.ticket_id,
        )
        primary_cls = runner(ticket, served_version)

        with self._lock:
            shadow_enabled = self._config.shadow_enabled
            shadow_ver = self._config.shadow_version

        shadow_rec: ShadowComparisonRecord | None = None
        if shadow_enabled and shadow_ver and shadow_ver != served_version:
            active_shadow_fn = shadow_runner or runner
            try:
                shadow_cls = active_shadow_fn(ticket, shadow_ver)
                agreed = (
                    primary_cls.category == shadow_cls.category
                    and primary_cls.priority == shadow_cls.priority
                )
                shadow_rec = ShadowComparisonRecord(
                    tenant_id=tenant_id,
                    ticket_id=ticket.ticket_id,
                    primary_version=served_version,
                    shadow_version=shadow_ver,
                    primary_category=primary_cls.category.value,
                    shadow_category=shadow_cls.category.value,
                    primary_priority=primary_cls.priority.value,
                    shadow_priority=shadow_cls.priority.value,
                    agreed=agreed,
                    shadow_latency_ms=1.0,
                )
            except Exception as exc:
                # Shadow errors never fail or alter the primary response
                shadow_rec = ShadowComparisonRecord(
                    tenant_id=tenant_id,
                    ticket_id=ticket.ticket_id,
                    primary_version=served_version,
                    shadow_version=shadow_ver,
                    primary_category=primary_cls.category.value,
                    shadow_category="error",
                    primary_priority=primary_cls.priority.value,
                    shadow_priority="error",
                    agreed=False,
                    shadow_latency_ms=0.0,
                    shadow_error=str(exc),
                )

            with self._lock:
                self._shadow_records.append(shadow_rec)
                if len(self._shadow_records) > self._max_shadow_records:
                    self._shadow_records = self._shadow_records[-self._max_shadow_records :]

        return RolloutExecutionResult(
            classification=primary_cls,
            served_version=served_version,
            is_canary=is_canary,
            shadow_record=shadow_rec,
        )

    def shadow_summary(self) -> dict[str, Any]:
        with self._lock:
            records = list(self._shadow_records)
        total = len(records)
        if total == 0:
            return {"count": 0, "agreement_rate": 1.0, "disagreements": []}
        agreed_count = sum(1 for r in records if r.agreed)
        disagreements = [
            {
                "ticket_id": r.ticket_id,
                "primary": f"{r.primary_version}:{r.primary_category}/{r.primary_priority}",
                "shadow": f"{r.shadow_version}:{r.shadow_category}/{r.shadow_priority}",
                "error": r.shadow_error,
            }
            for r in records
            if not r.agreed
        ]
        return {
            "count": total,
            "agreement_rate": round(agreed_count / total, 4),
            "disagreements": disagreements,
        }
