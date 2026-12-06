from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query

from ticket_classifier.auth import Principal, require_roles, resolve_scoped_tenant_id
from fastapi import Request
from ticket_classifier.observability import ObservabilityCollector


admin_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_roles("admin", "platform_admin"))],
)


def _get_observability(request: Request) -> ObservabilityCollector:
    obs: ObservabilityCollector | None = getattr(request.app.state, "observability", None)
    if obs is None:
        deps = getattr(request.app.state, "deps", None)
        obs = getattr(deps, "observability", None)
    if obs is None:
        obs = ObservabilityCollector()
    return obs


@admin_router.get("/metrics")
async def get_admin_metrics(
    request: Request,
    principal: Principal = Depends(require_roles("admin", "platform_admin")),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    tenant_id: str | None = Query(default=None),
    window_minutes: int = Query(default=60, ge=1, le=1440),
) -> dict[str, object]:
    scoped_tenant = resolve_scoped_tenant_id(principal, x_tenant_id or tenant_id)
    obs = _get_observability(request)
    target_tenant = (
        None
        if "platform_admin" in principal.roles and not (x_tenant_id or tenant_id)
        else scoped_tenant
    )
    return obs.summarize(tenant_id=target_tenant, window_minutes=window_minutes)


@admin_router.get("/what-broke")
async def get_what_broke(
    request: Request,
    principal: Principal = Depends(require_roles("admin", "platform_admin")),
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    tenant_id: str | None = Query(default=None),
    window_minutes: int = Query(default=60, ge=1, le=1440),
) -> dict[str, object]:
    scoped_tenant = resolve_scoped_tenant_id(principal, x_tenant_id or tenant_id)
    obs = _get_observability(request)
    target_tenant = (
        None
        if "platform_admin" in principal.roles and not (x_tenant_id or tenant_id)
        else scoped_tenant
    )
    return obs.what_broke(tenant_id=target_tenant, window_minutes=window_minutes)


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
