from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Protocol

from ticket_classifier.client_sdk import (
    APIAuthError,
    APIClientError,
    CorrectionSubmissionRequest,
    TicketClassifierAPIClient,
)
from ticket_classifier.db.models import AuditLogRecord, ClassificationRecord, CorrectionRecord
from ticket_classifier.db.repository import PersistenceRepository, TenantAccessError
from ticket_classifier.schemas import TicketCategory, TicketPriority


class AdminStreamlitLike(Protocol):
    """Subset of Streamlit UI methods required by the Admin Review app."""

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

    def text_input(self, label: str, value: str = "", key: str | None = None) -> str: ...

    def selectbox(
        self,
        label: str,
        options: list[str],
        index: int = 0,
        key: str | None = None,
    ) -> str: ...

    def button(self, label: str, key: str | None = None, disabled: bool = False) -> bool: ...

    def columns(self, spec: int | list[int]) -> list[Any]: ...


@dataclass
class AdminReviewState:
    """Session state for Admin Review Queue, Corrections, and Audit Trail."""

    selected_tenant_id: str = "tenant-default"
    status_filter: str = "pending"
    last_message: str | None = None
    last_error: str | None = None


def get_or_create_admin_review_state(session_state: dict[str, Any]) -> AdminReviewState:
    state = session_state.get("admin_review_state")
    if not isinstance(state, AdminReviewState):
        state = AdminReviewState()
        session_state["admin_review_state"] = state
    return state


def list_pending_review_classifications(
    repo: PersistenceRepository,
    *,
    tenant_id: str,
    limit: int = 50,
) -> list[ClassificationRecord]:
    """Return classifications flagged for human review within tenant_id."""
    clean_tenant = (tenant_id or "").strip()
    if not clean_tenant:
        return []
    tickets = repo.list_tickets_for_tenant(tenant_id=clean_tenant, limit=limit)
    flagged: list[ClassificationRecord] = []
    for t_rec in tickets:
        pair = repo.get_ticket_with_latest_classification(
            tenant_id=clean_tenant,
            ticket_id=t_rec.ticket_id,
        )
        if pair is not None and pair[1] is not None and pair[1].needs_human_review:
            flagged.append(pair[1])
    return flagged


def create_and_approve_correction(
    *,
    repo: PersistenceRepository,
    tenant_id: str,
    classification_id: str,
    corrected_category: TicketCategory,
    corrected_priority: TicketPriority,
    reviewer_id: str,
    approver_id: str,
    notes: str | None = None,
    api_client: TicketClassifierAPIClient | None = None,
) -> CorrectionRecord:
    """
    Create a pending correction and transition it to 'approved' within tenant_id,
    recording audit entries for both submission and approval.
    """
    pending = repo.submit_correction(
        tenant_id=tenant_id,
        classification_id=classification_id,
        corrected_category=corrected_category,
        corrected_priority=corrected_priority,
        reviewer_id=reviewer_id,
        notes=notes,
    )
    assert pending.status == "pending"

    if api_client is not None:
        try:
            api_client.submit_correction(
                CorrectionSubmissionRequest(
                    classification_id=classification_id,
                    corrected_category=corrected_category,
                    corrected_priority=corrected_priority,
                    notes=notes,
                ),
                tenant_id=tenant_id,
            )
        except APIAuthError:
            raise
        except APIClientError:
            # Local repository approval remains authoritative when remote sync is optional/offline
            pass

    approved = repo.approve_correction(
        tenant_id=tenant_id,
        correction_id=pending.id,
        approver_id=approver_id,
    )
    return approved


def approve_pending_correction(
    *,
    repo: PersistenceRepository,
    tenant_id: str,
    correction_id: str,
    approver_id: str,
) -> CorrectionRecord:
    """Transition an existing 'pending' correction to 'approved' for a tenant."""
    return repo.approve_correction(
        tenant_id=tenant_id,
        correction_id=correction_id,
        approver_id=approver_id,
    )


def get_corrections_audit_trail(
    repo: PersistenceRepository,
    *,
    tenant_id: str,
    limit: int = 100,
) -> list[AuditLogRecord]:
    """Fetch tenant-scoped audit logs for review and correction actions."""
    return repo.list_audit_logs(tenant_id=tenant_id, limit=limit)


def render_admin_review_app(
    st: AdminStreamlitLike,
    *,
    repo: PersistenceRepository,
    actor_id: str = "admin-reviewer",
    api_client: TicketClassifierAPIClient | None = None,
) -> None:
    """Render Admin Review Queue, Corrections Approval Workflow, and Audit Trail."""
    st.title("Admin Console — Review Queue & Corrections")
    st.caption("Inspect flagged classifications, approve label corrections, and audit changes.")

    state = get_or_create_admin_review_state(st.session_state)
    default_tenant = os.getenv("DEFAULT_TENANT_ID", "tenant-default")
    tenant_id = (
        st.text_input(
            "Tenant ID",
            value=state.selected_tenant_id or default_tenant,
            key="admin_review_tenant_id",
        ).strip()
        or default_tenant
    )
    state.selected_tenant_id = tenant_id

    state.status_filter = st.selectbox(
        "Correction Status Filter",
        options=["pending", "approved", "all"],
        index=["pending", "approved", "all"].index(state.status_filter)
        if state.status_filter in {"pending", "approved", "all"}
        else 0,
        key="admin_correction_status_filter",
    )

    if state.last_error:
        st.error(state.last_error)
    if state.last_message:
        st.success(state.last_message)

    st.divider()
    st.subheader("Human Review Queue")
    flagged = list_pending_review_classifications(repo, tenant_id=tenant_id)
    if not flagged:
        st.info(f"No classifications currently flagged for human review in tenant '{tenant_id}'.")
    else:
        for item in flagged:
            st.markdown(
                f"* **`{item.id}`** — category `{item.category}` (`{item.priority}`), "
                f"confidence `{item.confidence:.2f}`, source `{item.source}`"
            )
            cat_choice = st.selectbox(
                f"Corrected Category ({item.id})",
                options=[c.value for c in TicketCategory],
                index=[c.value for c in TicketCategory].index(item.category)
                if item.category in {c.value for c in TicketCategory}
                else 0,
                key=f"corr_cat_{item.id}",
            )
            pri_choice = st.selectbox(
                f"Corrected Priority ({item.id})",
                options=[p.value for p in TicketPriority],
                index=[p.value for p in TicketPriority].index(item.priority)
                if item.priority in {p.value for p in TicketPriority}
                else 0,
                key=f"corr_pri_{item.id}",
            )
            if st.button(f"Submit & Approve ({item.id})", key=f"btn_approve_{item.id}"):
                try:
                    approved = create_and_approve_correction(
                        repo=repo,
                        tenant_id=tenant_id,
                        classification_id=item.id,
                        corrected_category=TicketCategory(cat_choice),
                        corrected_priority=TicketPriority(pri_choice),
                        reviewer_id=actor_id,
                        approver_id=actor_id,
                        notes="Approved via Admin Review Queue",
                        api_client=api_client,
                    )
                    state.last_error = None
                    state.last_message = (
                        f"Correction {approved.id} moved from pending to {approved.status}."
                    )
                except (TenantAccessError, APIAuthError) as exc:
                    state.last_error = str(exc)

    st.divider()
    st.subheader("Corrections & Audit Log")
    logs = get_corrections_audit_trail(repo, tenant_id=tenant_id)
    if not logs:
        st.info("No audit entries recorded for this tenant yet.")
    else:
        for entry in logs:
            st.markdown(
                f"* `#{entry.sequence_no}` **`{entry.event_type}`** — `{entry.entity_type}:{entry.entity_id}` "
                f"by `{entry.actor_id}` | `{entry.details}`"
            )


def main() -> None:
    import streamlit as st  # type: ignore[import-not-found]
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from ticket_classifier.db.models import Base

    db_url = os.getenv("DATABASE_URL", "sqlite:///./ticket_classifier_dev.db")
    engine = create_engine(db_url, future=True)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        repo = PersistenceRepository(session)
        render_admin_review_app(st, repo=repo)  # type: ignore[arg-type]
        session.commit()


if __name__ == "__main__":
    main()
