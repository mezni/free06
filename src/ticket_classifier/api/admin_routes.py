from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query

from ticket_classifier.auth import Principal, require_roles, resolve_scoped_tenant_id

admin_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_roles("admin", "platform_admin"))],
)


@admin_router.get("/policy")
async def get_admin_policy(
    principal: Principal = Depends(require_roles("admin", "platform_admin")),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    tenant_id: str | None = Query(default=None),
) -> dict[str, object]:
    scoped_tenant = resolve_scoped_tenant_id(principal, x_tenant_id or tenant_id)
    return {
        "tenant_id": scoped_tenant,
        "actor": principal.subject,
        "roles": sorted(principal.roles),
        "status": "ok",
    }


@admin_router.get("/audit-logs")
async def get_admin_audit_logs(
    principal: Principal = Depends(require_roles("admin", "platform_admin")),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    tenant_id: str | None = Query(default=None),
) -> dict[str, object]:
    scoped_tenant = resolve_scoped_tenant_id(principal, x_tenant_id or tenant_id)
    return {
        "tenant_id": scoped_tenant,
        "logs": [],
    }
