from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from ticket_classifier.client_sdk import (
    APIAuthError,
    APIClientError,
    APIConflictError,
    APIServerError,
    APITimeoutError,
    APIValidationError,
    ClassifySubmissionRequest,
    TicketClassifierAPIClient,
)
from ticket_classifier.schemas import Classification, TicketCategory, TicketIn, TicketPriority


class StreamlitLike(Protocol):
    """Subset of Streamlit APIs used by the User app so UI logic stays testable."""

    @property
    def session_state(self) -> dict[str, Any]: ...

    def title(self, body: str) -> None: ...

    def caption(self, body: str) -> None: ...

    def subheader(self, body: str) -> None: ...

    def markdown(self, body: str) -> None: ...

    def divider(self) -> None: ...

    def info(self, body: str) -> None: ...

    def warning(self, body: str) -> None: ...

    def error(self, body: str) -> None: ...

    def success(self, body: str) -> None: ...

    def metric(self, label: str, value: Any, delta: Any = None) -> None: ...

    def json(self, body: Any) -> None: ...

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str: ...

    def text_area(
        self, label: str, value: str = "", height: int = 120, key: str | None = None
    ) -> str: ...

    def selectbox(
        self, label: str, options: list[str], index: int = 0, key: str | None = None
    ) -> str: ...

    def button(self, label: str, key: str | None = None, disabled: bool = False) -> bool: ...

    def columns(self, spec: int | list[int]) -> list[Any]: ...

    def container(self) -> Any: ...


@dataclass
class SubmittedTicketItem:
    ticket: TicketIn
    classification: Classification
    idempotency_key: str
    replayed: bool
    feedback_submitted: bool = False
    feedback_helpful: bool | None = None
    feedback_comment: str | None = None


@dataclass
class UserAppState:
    """Rerun-safe state stored in st.session_state['user_app_state']."""

    in_flight_fingerprint: str | None = None
    last_submitted_fingerprint: str | None = None
    last_idempotency_key: str | None = None
    latest_result: SubmittedTicketItem | None = None
    history: list[SubmittedTicketItem] = field(default_factory=list)
    last_error: str | None = None
    last_warning: str | None = None


def compute_submission_fingerprint(tenant_id: str, ticket: TicketIn) -> str:
    """Deterministic fingerprint for a ticket submission across Streamlit reruns."""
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


def get_or_create_app_state(session_state: dict[str, Any]) -> UserAppState:
    state = session_state.get("user_app_state")
    if not isinstance(state, UserAppState):
        state = UserAppState()
        session_state["user_app_state"] = state
    return state


def submit_ticket_once(
    *,
    client: TicketClassifierAPIClient,
    state: UserAppState,
    tenant_id: str,
    customer_id: str | None,
    ticket: TicketIn,
) -> SubmittedTicketItem | None:
    """
    Execute a ticket submission once per distinct payload fingerprint across reruns.
    If the exact same fingerprint is already in-flight or just completed on a rerun,
    prevents duplicate POST /classify calls.
    """
    fingerprint = compute_submission_fingerprint(tenant_id, ticket)

    if state.in_flight_fingerprint == fingerprint:
        state.last_warning = "Submission already in progress; duplicate rerun blocked."
        return state.latest_result

    if state.last_submitted_fingerprint == fingerprint and state.latest_result is not None:
        state.last_warning = (
            "Duplicate submit prevented on rerun: showing existing classification result."
        )
        return state.latest_result

    if state.last_submitted_fingerprint != fingerprint:
        state.last_idempotency_key = f"ui-{fingerprint[:24]}-{uuid.uuid4().hex[:8]}"

    idem_key = state.last_idempotency_key or str(uuid.uuid4())
    state.in_flight_fingerprint = fingerprint
    state.last_error = None
    state.last_warning = None

    try:
        envelope = client.classify_ticket(
            ClassifySubmissionRequest(
                ticket=ticket,
                tenant_id=tenant_id,
                customer_id=customer_id,
                idempotency_key=idem_key,
            )
        )
    except APIConflictError as exc:
        retry_s = exc.retry_after_s or 1
        state.last_warning = f"Request already in flight. Retry after {retry_s}s."
        return state.latest_result
    except APIAuthError as exc:
        state.last_error = f"Authentication/authorization error ({exc.status_code}): {exc.message}"
        return None
    except APIValidationError as exc:
        state.last_error = f"Validation error: {exc.message}"
        return None
    except APITimeoutError as exc:
        state.last_error = f"Classification timed out: {exc.message}"
        return None
    except APIServerError as exc:
        state.last_error = f"Service error ({exc.status_code or 'network'}): {exc.message}"
        return None
    except APIClientError as exc:
        state.last_error = f"API error: {exc.message}"
        return None
    finally:
        state.in_flight_fingerprint = None

    item = SubmittedTicketItem(
        ticket=ticket,
        classification=envelope.classification,
        idempotency_key=idem_key,
        replayed=envelope.replayed,
    )
    state.last_submitted_fingerprint = fingerprint
    state.latest_result = item
    state.history.insert(0, item)
    return item


def record_ticket_feedback(
    *,
    state: UserAppState,
    ticket_id: str,
    helpful: bool,
    comment: str | None = None,
) -> bool:
    """Record user feedback on a submitted ticket in session state without re-submitting."""
    updated = False
    for entry in state.history:
        if entry.ticket.ticket_id == ticket_id:
            entry.feedback_submitted = True
            entry.feedback_helpful = helpful
            entry.feedback_comment = comment.strip() if comment else None
            updated = True
    if state.latest_result and state.latest_result.ticket.ticket_id == ticket_id:
        state.latest_result.feedback_submitted = True
        state.latest_result.feedback_helpful = helpful
        state.latest_result.feedback_comment = comment.strip() if comment else None
        updated = True
    return updated


def render_user_app(st: StreamlitLike, client: TicketClassifierAPIClient | None = None) -> None:
    """Render the Streamlit User application (submit form, result card, my tickets, feedback)."""
    st.title("Support Ticket Classifier")
    st.caption("Submit a support ticket, inspect its classification, and track your tickets.")

    state = get_or_create_app_state(st.session_state)
    api_client = client or TicketClassifierAPIClient(
        base_url=os.getenv("TICKET_API_URL", "http://localhost:8000"),
        bearer_token=os.getenv("USER_BEARER_TOKEN"),
        default_tenant_id=os.getenv("DEFAULT_TENANT_ID", "tenant-default"),
    )

    st.subheader("Submit Ticket")
    tenant_id = (
        st.text_input(
            "Tenant ID",
            value=os.getenv("DEFAULT_TENANT_ID", "tenant-default"),
            key="user_tenant_id",
        ).strip()
        or "tenant-default"
    )
    customer_id_raw = st.text_input(
        "Customer ID (optional)", value="", key="user_customer_id"
    ).strip()
    customer_id = customer_id_raw or None
    ticket_id = st.text_input(
        "Ticket ID",
        value=f"tkt-{uuid.uuid4().hex[:8]}",
        key="user_ticket_id",
    ).strip()
    subject = st.text_input("Subject", value="", key="user_subject").strip()
    body = st.text_area("Description", value="", height=120, key="user_body").strip()
    order_id_raw = st.text_input("Order ID (optional)", value="", key="user_order_id").strip()
    order_id = order_id_raw or None
    priority_hint_raw = st.selectbox(
        "Requested Priority (optional)",
        options=["", *[p.value for p in TicketPriority]],
        index=0,
        key="user_priority_hint",
    )
    priority_hint = TicketPriority(priority_hint_raw) if priority_hint_raw else None

    is_locked = state.in_flight_fingerprint is not None
    submit_clicked = st.button("Submit Ticket", key="submit_ticket_btn", disabled=is_locked)

    if submit_clicked:
        if not ticket_id or not body:
            state.last_error = "Ticket ID and Description are required."
        else:
            ticket_payload = TicketIn(
                ticket_id=ticket_id,
                tenant_id=tenant_id,
                customer_id=customer_id,
                subject=subject,
                body=body,
                order_id=order_id,
                priority_hint=priority_hint,
            )
            submit_ticket_once(
                client=api_client,
                state=state,
                tenant_id=tenant_id,
                customer_id=customer_id,
                ticket=ticket_payload,
            )

    if state.last_error:
        st.error(state.last_error)
    if state.last_warning:
        st.warning(state.last_warning)

    st.divider()
    st.subheader("Classification Result")
    if state.latest_result is None:
        st.info("No ticket classified yet in this session.")
    else:
        latest = state.latest_result
        cls = latest.classification
        cols = st.columns(4)
        cols[0].metric("Category", cls.category.value)
        cols[1].metric("Priority", cls.priority.value)
        cols[2].metric("Confidence", f"{cls.confidence:.2f}")
        cols[3].metric("Human Review", "Required" if cls.needs_human_review else "No")

        st.markdown(
            f"**Ticket:** `{latest.ticket.ticket_id}` | **Source:** `{cls.source.value}` | "
            f"**Prompt:** `{cls.prompt_version}` | **Replayed:** `{latest.replayed}`"
        )
        if cls.fallback_reason:
            st.warning(f"Fallback reason: `{cls.fallback_reason.value}`")

        st.markdown("**Was this classification helpful?**")
        fb_cols = st.columns(2)
        if fb_cols[0].button("Helpful", key=f"fb_up_{latest.ticket.ticket_id}"):
            record_ticket_feedback(state=state, ticket_id=latest.ticket.ticket_id, helpful=True)
            st.success("Feedback recorded: helpful.")
        if fb_cols[1].button("Needs Review / Incorrect", key=f"fb_down_{latest.ticket.ticket_id}"):
            record_ticket_feedback(state=state, ticket_id=latest.ticket.ticket_id, helpful=False)
            st.info("Feedback recorded: flagged as inaccurate.")

    st.divider()
    st.subheader("My Tickets")
    if not state.history:
        st.info("Your submitted tickets will appear here.")
    else:
        for entry in state.history:
            c = entry.classification
            fb_label = (
                "Helpful"
                if entry.feedback_submitted and entry.feedback_helpful is True
                else "Flagged"
                if entry.feedback_submitted and entry.feedback_helpful is False
                else "Pending"
            )
            st.markdown(
                f"* **`{entry.ticket.ticket_id}`** — `{entry.ticket.subject or '(no subject)'}` "
                f"→ **{c.category.value.upper()}** (`{c.priority.value}`, conf `{c.confidence:.2f}`, "
                f"source `{c.source.value}`, feedback: `{fb_label}`)"
            )
            if st.button(
                f"Mark Helpful ({entry.ticket.ticket_id})", key=f"hist_fb_{entry.ticket.ticket_id}"
            ):
                record_ticket_feedback(
                    state=state,
                    ticket_id=entry.ticket.ticket_id,
                    helpful=True,
                )


def main() -> None:
    import streamlit as st  # type: ignore[import-not-found]

    render_user_app(st)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
