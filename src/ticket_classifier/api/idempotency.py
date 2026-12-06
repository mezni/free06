from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from ticket_classifier.schemas import Classification, TicketIn


class IdempotencyState(str, Enum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED_RETRYABLE = "failed_retryable"
    FAILED_TERMINAL = "failed_terminal"


@dataclass
class IdempotencyRecord:
    tenant_id: str
    idempotency_key: str
    payload_hash: str
    state: IdempotencyState
    owner_token: str
    lease_expires_at_monotonic: float
    version: int = 1
    attempt_count: int = 1
    response_json: str | None = None
    error_detail: str | None = None


class IdempotencyStoreBackend(Protocol):
    """Protocol for idempotency records with optimistic CAS version checks."""

    def get(self, tenant_id: str, idempotency_key: str) -> IdempotencyRecord | None: ...

    def put_if_absent(self, record: IdempotencyRecord) -> bool: ...

    def cas_update(self, expected_version: int, updated: IdempotencyRecord) -> bool: ...


class InMemoryIdempotencyStore:
    """Thread/async-compatible in-memory CAS store for tests and single-node dev."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], IdempotencyRecord] = {}

    def _clone(self, rec: IdempotencyRecord) -> IdempotencyRecord:
        return IdempotencyRecord(
            tenant_id=rec.tenant_id,
            idempotency_key=rec.idempotency_key,
            payload_hash=rec.payload_hash,
            state=rec.state,
            owner_token=rec.owner_token,
            lease_expires_at_monotonic=rec.lease_expires_at_monotonic,
            version=rec.version,
            attempt_count=rec.attempt_count,
            response_json=rec.response_json,
            error_detail=rec.error_detail,
        )

    def get(self, tenant_id: str, idempotency_key: str) -> IdempotencyRecord | None:
        rec = self._records.get((tenant_id, idempotency_key))
        return self._clone(rec) if rec is not None else None

    def put_if_absent(self, record: IdempotencyRecord) -> bool:
        key = (record.tenant_id, record.idempotency_key)
        if key in self._records:
            return False
        self._records[key] = self._clone(record)
        return True

    def cas_update(self, expected_version: int, updated: IdempotencyRecord) -> bool:
        key = (updated.tenant_id, updated.idempotency_key)
        current = self._records.get(key)
        if current is None or current.version != expected_version:
            return False
        self._records[key] = self._clone(updated)
        return True


class IdempotencyConflictError(Exception):
    """Raised when an active lease is held by another in-flight request (HTTP 409)."""

    def __init__(
        self,
        retry_after_s: int,
        message: str = "Request with this Idempotency-Key is already in progress.",
    ) -> None:
        super().__init__(message)
        self.retry_after_s = max(1, int(retry_after_s))
        self.message = message


class IdempotencyPayloadMismatchError(Exception):
    """Raised when the same Idempotency-Key is reused with a different request payload (HTTP 422)."""

    def __init__(
        self, message: str = "Idempotency-Key payload does not match original request."
    ) -> None:
        super().__init__(message)
        self.message = message


class IdempotencyExhaustedError(Exception):
    """Raised when CAS retries are exhausted or a terminal failure state is recorded."""

    def __init__(self, message: str, *, status_code: int = 409, retry_after_s: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class AcquiredLease:
    tenant_id: str
    idempotency_key: str
    payload_hash: str
    owner_token: str
    version: int
    attempt_count: int
    replayed_classification: Classification | None = None

    @property
    def is_replay(self) -> bool:
        return self.replayed_classification is not None


def compute_request_payload_hash(tenant_id: str, ticket: TicketIn) -> str:
    """Canonical SHA-256 over tenant scope and normalized ticket payload."""
    canonical = json.dumps(
        {
            "tenant_id": tenant_id,
            "ticket": ticket.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IdempotencyManager:
    """
    Coordinates idempotency acquisition, 30s lease ownership, CAS retries,
    replay detection, payload mismatch rejection, and terminal/retryable failure states.
    """

    def __init__(
        self,
        store: IdempotencyStoreBackend,
        *,
        lease_duration_s: float = 30.0,
        max_cas_retries: int = 3,
        max_attempts: int = 3,
    ) -> None:
        self._store = store
        self._lease_duration_s = float(lease_duration_s)
        self._max_cas_retries = max(1, int(max_cas_retries))
        self._max_attempts = max(1, int(max_attempts))

    def acquire(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        ticket: TicketIn,
        owner_token: str,
        now_monotonic: float | None = None,
    ) -> AcquiredLease:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        payload_hash = compute_request_payload_hash(tenant_id, ticket)

        for _ in range(self._max_cas_retries):
            existing = self._store.get(tenant_id, idempotency_key)

            if existing is None:
                fresh = IdempotencyRecord(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                    state=IdempotencyState.IN_PROGRESS,
                    owner_token=owner_token,
                    lease_expires_at_monotonic=now + self._lease_duration_s,
                    version=1,
                    attempt_count=1,
                )
                if self._store.put_if_absent(fresh):
                    return AcquiredLease(
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        payload_hash=payload_hash,
                        owner_token=owner_token,
                        version=1,
                        attempt_count=1,
                    )
                continue

            if existing.payload_hash != payload_hash:
                raise IdempotencyPayloadMismatchError()

            if existing.state == IdempotencyState.COMPLETED and existing.response_json:
                cached_resp = Classification.model_validate_json(existing.response_json)
                return AcquiredLease(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                    owner_token=existing.owner_token,
                    version=existing.version,
                    attempt_count=existing.attempt_count,
                    replayed_classification=cached_resp,
                )

            if existing.state == IdempotencyState.FAILED_TERMINAL:
                raise IdempotencyExhaustedError(
                    existing.error_detail or "Idempotency key reached terminal failure.",
                    status_code=422,
                )

            if existing.state == IdempotencyState.IN_PROGRESS:
                remaining_lease_s = existing.lease_expires_at_monotonic - now
                if remaining_lease_s > 0.0:
                    raise IdempotencyConflictError(
                        retry_after_s=max(1, int(remaining_lease_s + 0.999))
                    )
                # Lease expired: take over with CAS
                next_attempt = existing.attempt_count + 1
                if next_attempt > self._max_attempts:
                    terminal = IdempotencyRecord(
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        payload_hash=payload_hash,
                        state=IdempotencyState.FAILED_TERMINAL,
                        owner_token=owner_token,
                        lease_expires_at_monotonic=now,
                        version=existing.version + 1,
                        attempt_count=existing.attempt_count,
                        error_detail="Maximum idempotency lease attempts exceeded.",
                    )
                    self._store.cas_update(existing.version, terminal)
                    raise IdempotencyExhaustedError(
                        terminal.error_detail or "Terminal idempotency failure.",
                        status_code=422,
                    )

                takeover = IdempotencyRecord(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                    state=IdempotencyState.IN_PROGRESS,
                    owner_token=owner_token,
                    lease_expires_at_monotonic=now + self._lease_duration_s,
                    version=existing.version + 1,
                    attempt_count=next_attempt,
                )
                if self._store.cas_update(existing.version, takeover):
                    return AcquiredLease(
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        payload_hash=payload_hash,
                        owner_token=owner_token,
                        version=takeover.version,
                        attempt_count=takeover.attempt_count,
                    )
                continue

            if existing.state == IdempotencyState.FAILED_RETRYABLE:
                next_attempt = existing.attempt_count + 1
                if next_attempt > self._max_attempts:
                    terminal = IdempotencyRecord(
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        payload_hash=payload_hash,
                        state=IdempotencyState.FAILED_TERMINAL,
                        owner_token=owner_token,
                        lease_expires_at_monotonic=now,
                        version=existing.version + 1,
                        attempt_count=existing.attempt_count,
                        error_detail=existing.error_detail or "Retry budget exhausted.",
                    )
                    self._store.cas_update(existing.version, terminal)
                    raise IdempotencyExhaustedError(
                        terminal.error_detail or "Terminal idempotency failure.",
                        status_code=422,
                    )

                retry_lease = IdempotencyRecord(
                    tenant_id=tenant_id,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                    state=IdempotencyState.IN_PROGRESS,
                    owner_token=owner_token,
                    lease_expires_at_monotonic=now + self._lease_duration_s,
                    version=existing.version + 1,
                    attempt_count=next_attempt,
                )
                if self._store.cas_update(existing.version, retry_lease):
                    return AcquiredLease(
                        tenant_id=tenant_id,
                        idempotency_key=idempotency_key,
                        payload_hash=payload_hash,
                        owner_token=owner_token,
                        version=retry_lease.version,
                        attempt_count=retry_lease.attempt_count,
                    )
                continue

        raise IdempotencyExhaustedError(
            "Concurrent modification contention exceeded CAS retry limit.",
            status_code=409,
            retry_after_s=1,
        )

    def complete(
        self,
        lease: AcquiredLease,
        classification: Classification,
        *,
        now_monotonic: float | None = None,
    ) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        current = self._store.get(lease.tenant_id, lease.idempotency_key)
        if current is None or current.owner_token != lease.owner_token:
            return False
        updated = IdempotencyRecord(
            tenant_id=lease.tenant_id,
            idempotency_key=lease.idempotency_key,
            payload_hash=lease.payload_hash,
            state=IdempotencyState.COMPLETED,
            owner_token=lease.owner_token,
            lease_expires_at_monotonic=now + self._lease_duration_s,
            version=current.version + 1,
            attempt_count=current.attempt_count,
            response_json=classification.model_dump_json(),
        )
        return self._store.cas_update(current.version, updated)

    def mark_failed(
        self,
        lease: AcquiredLease,
        *,
        retryable: bool,
        error_detail: str,
        now_monotonic: float | None = None,
    ) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        current = self._store.get(lease.tenant_id, lease.idempotency_key)
        if current is None or current.owner_token != lease.owner_token:
            return False

        exhausted = current.attempt_count >= self._max_attempts
        target_state = (
            IdempotencyState.FAILED_TERMINAL
            if (not retryable or exhausted)
            else IdempotencyState.FAILED_RETRYABLE
        )
        updated = IdempotencyRecord(
            tenant_id=lease.tenant_id,
            idempotency_key=lease.idempotency_key,
            payload_hash=lease.payload_hash,
            state=target_state,
            owner_token=lease.owner_token,
            lease_expires_at_monotonic=now,
            version=current.version + 1,
            attempt_count=current.attempt_count,
            error_detail=error_detail,
        )
        return self._store.cas_update(current.version, updated)
