from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request

from pydantic import BaseModel, ConfigDict, Field

from ticket_classifier.schemas import Classification, TicketCategory, TicketIn, TicketPriority


class APIClientError(Exception):
    """Base error raised by TicketClassifierAPIClient."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.details = details or {}


class APITimeoutError(APIClientError):
    """Raised when a request exceeds the configured client timeout."""


class APIAuthError(APIClientError):
    """Raised on HTTP 401 (unauthenticated) or HTTP 403 (forbidden / RBAC / tenant scope)."""


class APIConflictError(APIClientError):
    """Raised on HTTP 409 (active idempotency lease), preserving Retry-After."""


class APIValidationError(APIClientError):
    """Raised on HTTP 422 (invalid payload or idempotency payload mismatch)."""


class APIServerError(APIClientError):
    """Raised on HTTP 5xx or unexpected transport/decoding failures."""


class ClassifySubmissionRequest(BaseModel):
    """Typed payload sent by the User app to POST /classify."""

    model_config = ConfigDict(extra="forbid")

    ticket: TicketIn
    tenant_id: str | None = None
    customer_id: str | None = None
    idempotency_key: str | None = None


class ClassifyResultEnvelope(BaseModel):
    """Typed classification response plus transport/idempotency metadata."""

    model_config = ConfigDict(extra="forbid")

    classification: Classification
    replayed: bool = False
    idempotency_key: str | None = None


class CorrectionSubmissionRequest(BaseModel):
    """Typed payload submitted by reviewers/admins for a classification."""

    model_config = ConfigDict(extra="forbid")

    classification_id: str = Field(min_length=1, max_length=128)
    corrected_category: TicketCategory
    corrected_priority: TicketPriority
    notes: str | None = Field(default=None, max_length=1000)


class CorrectionRecordResponse(BaseModel):
    """Typed response representing a stored or approved correction."""

    model_config = ConfigDict(extra="forbid")

    id: str
    classification_id: str
    corrected_category: TicketCategory
    corrected_priority: TicketPriority
    status: str
    reviewer_id: str
    approved_by: str | None = None


@dataclass(frozen=True)
class HTTPTransportResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes


class HTTPTransport(Protocol):
    """Transport abstraction so production urllib/httpx and test doubles share one interface."""

    def send(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_s: float,
    ) -> HTTPTransportResponse: ...


class UrllibTransport:
    """Standard-library HTTP transport with explicit per-call timeout."""

    def send(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_s: float,
    ) -> HTTPTransportResponse:
        req = urllib_request.Request(
            url=url,
            data=body,
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib_request.urlopen(req, timeout=timeout_s) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return HTTPTransportResponse(
                    status_code=int(resp.status),
                    headers=resp_headers,
                    body=resp.read(),
                )
        except urllib_error.HTTPError as exc:
            err_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            err_body = exc.read() if exc.fp is not None else b""
            return HTTPTransportResponse(
                status_code=int(exc.code),
                headers=err_headers,
                body=err_body,
            )
        except TimeoutError as exc:
            raise APITimeoutError(
                f"Request to {url} timed out after {timeout_s:.2f}s.",
                status_code=None,
            ) from exc
        except urllib_error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise APITimeoutError(
                    f"Request to {url} timed out after {timeout_s:.2f}s.",
                    status_code=None,
                ) from exc
            raise APIServerError(
                f"Network error calling {url}: {exc.reason}",
                status_code=None,
            ) from exc


class TicketClassifierAPIClient:
    """
    Shared typed API client consumed by both the User Streamlit app and Admin Streamlit app.
    Enforces timeouts, attaches Bearer token and tenant headers, and translates HTTP errors
    into typed APIClientError subclasses.
    """

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str | None = None,
        default_tenant_id: str | None = None,
        timeout_s: float = 2.5,
        admin_timeout_s: float = 5.0,
        transport: HTTPTransport | None = None,
    ) -> None:
        clean_base = base_url.rstrip("/")
        if not clean_base:
            raise ValueError("base_url must be a non-empty URL.")
        self._base_url = clean_base
        self._bearer_token = bearer_token
        self._default_tenant_id = default_tenant_id
        self._timeout_s = max(0.05, float(timeout_s))
        self._admin_timeout_s = max(0.05, float(admin_timeout_s))
        self._transport: HTTPTransport = transport or UrllibTransport()

    def with_token(self, bearer_token: str | None) -> TicketClassifierAPIClient:
        return TicketClassifierAPIClient(
            base_url=self._base_url,
            bearer_token=bearer_token,
            default_tenant_id=self._default_tenant_id,
            timeout_s=self._timeout_s,
            admin_timeout_s=self._admin_timeout_s,
            transport=self._transport,
        )

    def health(self) -> dict[str, Any]:
        payload = self._request_json(
            method="GET",
            path="/health",
            timeout_s=min(self._timeout_s, 1.0),
        )
        return payload if isinstance(payload, dict) else {"raw": payload}

    def ready(self) -> dict[str, Any]:
        payload = self._request_json(
            method="GET",
            path="/ready",
            timeout_s=min(self._timeout_s, 1.0),
        )
        return payload if isinstance(payload, dict) else {"raw": payload}

    def classify_ticket(
        self,
        request: ClassifySubmissionRequest,
    ) -> ClassifyResultEnvelope:
        idem_key = request.idempotency_key or str(uuid.uuid4())
        headers: dict[str, str] = {"Idempotency-Key": idem_key}
        effective_tenant = request.tenant_id or request.ticket.tenant_id or self._default_tenant_id
        if effective_tenant:
            headers["X-Tenant-Id"] = effective_tenant
        if request.customer_id or request.ticket.customer_id:
            headers["X-Customer-Id"] = request.customer_id or request.ticket.customer_id or ""

        raw_resp = self._send_raw(
            method="POST",
            path="/classify",
            headers=headers,
            json_body=request.ticket.model_dump(mode="json"),
            timeout_s=self._timeout_s,
        )
        parsed_json = self._decode_json_body(raw_resp)
        classification = Classification.model_validate(parsed_json)
        replayed = raw_resp.headers.get("idempotent-replayed", "").lower() == "true"
        return ClassifyResultEnvelope(
            classification=classification,
            replayed=replayed,
            idempotency_key=idem_key,
        )

    def get_admin_policy(self, *, tenant_id: str | None = None) -> dict[str, Any]:
        path = "/admin/policy"
        if tenant_id:
            path = f"{path}?tenant_id={tenant_id}"
        payload = self._request_json(
            method="GET",
            path=path,
            tenant_id=tenant_id,
            timeout_s=self._admin_timeout_s,
        )
        return payload if isinstance(payload, dict) else {"data": payload}

    def get_admin_metrics(
        self,
        *,
        tenant_id: str | None = None,
        window_minutes: int = 60,
    ) -> dict[str, Any]:
        sep = "&" if "?" in "/admin/metrics" else "?"
        path = f"/admin/metrics{sep}window_minutes={int(window_minutes)}"
        if tenant_id:
            path = f"{path}&tenant_id={tenant_id}"
        payload = self._request_json(
            method="GET",
            path=path,
            tenant_id=tenant_id,
            timeout_s=self._admin_timeout_s,
        )
        return payload if isinstance(payload, dict) else {"data": payload}

    def get_what_broke(
        self,
        *,
        tenant_id: str | None = None,
        window_minutes: int = 60,
    ) -> dict[str, Any]:
        path = f"/admin/what-broke?window_minutes={int(window_minutes)}"
        if tenant_id:
            path = f"{path}&tenant_id={tenant_id}"
        payload = self._request_json(
            method="GET",
            path=path,
            tenant_id=tenant_id,
            timeout_s=self._admin_timeout_s,
        )
        return payload if isinstance(payload, dict) else {"data": payload}

    def submit_correction(
        self,
        request: CorrectionSubmissionRequest,
        *,
        tenant_id: str | None = None,
    ) -> CorrectionRecordResponse:
        payload = self._request_json(
            method="POST",
            path="/admin/corrections",
            tenant_id=tenant_id,
            json_body=request.model_dump(mode="json"),
            timeout_s=self._admin_timeout_s,
        )
        return CorrectionRecordResponse.model_validate(payload)

    def _build_headers(
        self,
        extra_headers: dict[str, str] | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        resolved_tenant = tenant_id or self._default_tenant_id
        if resolved_tenant:
            headers["X-Tenant-Id"] = resolved_tenant
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def _send_raw(
        self,
        *,
        method: str,
        path: str,
        timeout_s: float,
        headers: dict[str, str] | None = None,
        tenant_id: str | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> HTTPTransportResponse:
        url = f"{self._base_url}{path}"
        merged_headers = self._build_headers(extra_headers=headers, tenant_id=tenant_id)
        encoded_body = (
            json.dumps(json_body, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            if json_body is not None
            else None
        )
        resp = self._transport.send(
            method=method,
            url=url,
            headers=merged_headers,
            body=encoded_body,
            timeout_s=timeout_s,
        )
        if 200 <= resp.status_code < 300:
            return resp

        parsed_err = self._try_parse_json(resp.body)
        detail_msg = (
            str(parsed_err.get("detail"))
            if isinstance(parsed_err, dict) and parsed_err.get("detail") is not None
            else resp.body.decode("utf-8", errors="replace").strip() or f"HTTP {resp.status_code}"
        )
        err_dict = parsed_err if isinstance(parsed_err, dict) else {"raw": detail_msg}

        if resp.status_code in (401, 403):
            raise APIAuthError(detail_msg, status_code=resp.status_code, details=err_dict)
        if resp.status_code == 409:
            retry_after_raw = resp.headers.get("retry-after") or (
                str(parsed_err.get("retry_after_s"))
                if isinstance(parsed_err, dict) and parsed_err.get("retry_after_s") is not None
                else None
            )
            retry_after = (
                int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else 1
            )
            raise APIConflictError(
                detail_msg,
                status_code=409,
                retry_after_s=retry_after,
                details=err_dict,
            )
        if resp.status_code == 422:
            raise APIValidationError(detail_msg, status_code=422, details=err_dict)
        if resp.status_code >= 500:
            raise APIServerError(detail_msg, status_code=resp.status_code, details=err_dict)

        raise APIClientError(detail_msg, status_code=resp.status_code, details=err_dict)

    def _request_json(
        self,
        *,
        method: str,
        path: str,
        timeout_s: float,
        tenant_id: str | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        resp = self._send_raw(
            method=method,
            path=path,
            timeout_s=timeout_s,
            tenant_id=tenant_id,
            json_body=json_body,
        )
        return self._decode_json_body(resp)

    @staticmethod
    def _decode_json_body(resp: HTTPTransportResponse) -> Any:
        try:
            return json.loads(resp.body.decode("utf-8"))
        except Exception as exc:
            raise APIServerError(
                f"Invalid JSON response body (HTTP {resp.status_code}): {exc}",
                status_code=resp.status_code,
            ) from exc

    @staticmethod
    def _try_parse_json(raw: bytes) -> Any:
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None
