from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from ticket_classifier.client_sdk import (
    APIAuthError,
    APIConflictError,
    APIServerError,
    APITimeoutError,
    APIValidationError,
    ClassifySubmissionRequest,
    CorrectionSubmissionRequest,
    HTTPTransportResponse,
    TicketClassifierAPIClient,
)
from ticket_classifier.schemas import TicketCategory, TicketIn, TicketPriority


@dataclass
class _QueuedTransport:
    responses: list[HTTPTransportResponse | Exception]
    last_call: dict[str, object] | None = None

    def send(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_s: float,
    ) -> HTTPTransportResponse:
        self.last_call = {
            "method": method,
            "url": url,
            "headers": headers,
            "body": body,
            "timeout_s": timeout_s,
        }
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _classification_payload() -> bytes:
    return json.dumps(
        {
            "category": "billing",
            "priority": "normal",
            "confidence": 0.94,
            "order_id": "ORD-77",
            "language": "en",
            "needs_order_lookup": False,
            "needs_human_review": False,
            "assumptions": [],
            "source": "llm",
            "fallback_reason": None,
            "prompt_version": "v1.0.0",
            "model_version": "claude-sonnet-4-5",
            "schema_version": "3.2.0",
            "policy_version": "pol-v1:1234",
        }
    ).encode("utf-8")


class TestSharedAPIClient:
    def test_classify_ticket_parses_response_and_replay_header(self) -> None:
        transport = _QueuedTransport(
            responses=[
                HTTPTransportResponse(
                    status_code=200,
                    headers={"idempotent-replayed": "true"},
                    body=_classification_payload(),
                )
            ]
        )
        client = TicketClassifierAPIClient(
            base_url="http://api.local:8000",
            bearer_token="jwt-token-123",
            default_tenant_id="tenant-a",
            timeout_s=1.8,
        )
        # Inject test transport
        client._transport = transport  # type: ignore[attr-defined]

        req = ClassifySubmissionRequest(
            ticket=TicketIn(ticket_id="t-1", body="Need invoice for ORD-77", order_id="ORD-77"),
            idempotency_key="idem-abc",
        )
        res = client.classify_ticket(req)
        assert res.classification.category == TicketCategory.BILLING
        assert res.replayed is True
        assert res.idempotency_key == "idem-abc"
        assert transport.last_call is not None
        assert transport.last_call["timeout_s"] == 1.8
        assert transport.last_call["headers"]["Authorization"] == "Bearer jwt-token-123"  # type: ignore[index]

    def test_maps_403_409_422_500_and_timeout_to_typed_errors(self) -> None:
        transport = _QueuedTransport(
            responses=[
                HTTPTransportResponse(
                    status_code=403,
                    headers={},
                    body=b'{"detail":"Forbidden: requires admin role"}',
                ),
                HTTPTransportResponse(
                    status_code=409,
                    headers={"retry-after": "15"},
                    body=b'{"detail":"In progress","retry_after_s":15}',
                ),
                HTTPTransportResponse(
                    status_code=422,
                    headers={},
                    body=b'{"detail":"Idempotency-Key payload mismatch"}',
                ),
                HTTPTransportResponse(
                    status_code=503,
                    headers={},
                    body=b'{"detail":"Service unavailable"}',
                ),
                APITimeoutError("Timed out"),
            ]
        )
        client = TicketClassifierAPIClient(base_url="http://api.local:8000", bearer_token="tok")
        client._transport = transport  # type: ignore[attr-defined]

        with pytest.raises(APIAuthError) as auth_exc:
            client.get_admin_policy()
        assert auth_exc.value.status_code == 403

        with pytest.raises(APIConflictError) as conflict_exc:
            client.get_admin_policy()
        assert conflict_exc.value.retry_after_s == 15

        with pytest.raises(APIValidationError) as val_exc:
            client.submit_correction(
                CorrectionSubmissionRequest(
                    classification_id="cls_1",
                    corrected_category=TicketCategory.REFUND,
                    corrected_priority=TicketPriority.HIGH,
                )
            )
        assert val_exc.value.status_code == 422

        with pytest.raises(APIServerError) as srv_exc:
            client.get_admin_metrics()
        assert srv_exc.value.status_code == 503

        with pytest.raises(APITimeoutError):
            client.health()
