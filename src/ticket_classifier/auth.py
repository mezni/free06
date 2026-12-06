from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Protocol

from fastapi import Depends, Header, HTTPException, Request


class AuthError(Exception):
    """Base authentication/authorization error."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity extracted from a verified OIDC/JWT token."""

    subject: str
    tenant_id: str
    roles: frozenset[str]
    raw_claims: dict[str, object]

    def has_any_role(self, allowed_roles: set[str] | frozenset[str]) -> bool:
        return bool(self.roles & set(allowed_roles))


class TokenVerifier(Protocol):
    """Protocol for OIDC / JWT token verifiers (JWKS/OIDC in prod, HMAC/stub in tests)."""

    def verify(self, token: str) -> Principal: ...


def _b64url_decode(segment: str) -> bytes:
    padded = segment + "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def create_test_hs256_token(
    claims: dict[str, object],
    *,
    secret: str = "dev-oidc-signing-secret",
) -> str:
    """Helper for tests and local dev to sign a compact HS256 JWT."""
    header = _b64url_encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload = _b64url_encode(
        json.dumps(claims, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


class HS256OIDCVerifier:
    """
    Verifies OIDC-style JWT bearer tokens with issuer/audience/exp checks.
    For production external IdPs (Okta/Auth0/Keycloak), swap in a JWKS-backed verifier
    implementing TokenVerifier.
    """

    def __init__(
        self,
        *,
        signing_secret: str,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
        leeway_s: int = 10,
    ) -> None:
        if not signing_secret:
            raise ValueError("signing_secret must be non-empty.")
        self._secret = signing_secret.encode("utf-8")
        self._issuer = expected_issuer
        self._audience = expected_audience
        self._leeway_s = leeway_s

    def verify(self, token: str) -> Principal:
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError(401, "Malformed bearer token.")

        header_b64, payload_b64, sig_b64 = parts
        try:
            header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
            claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            provided_sig = _b64url_decode(sig_b64)
        except Exception as exc:
            raise AuthError(401, "Invalid token encoding.") from exc

        if not isinstance(header, dict) or header.get("alg") != "HS256":
            raise AuthError(401, "Unsupported JWT algorithm.")
        if not isinstance(claims, dict):
            raise AuthError(401, "Invalid token claims payload.")

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(self._secret, signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(provided_sig, expected_sig):
            raise AuthError(401, "Invalid token signature.")

        now = int(time.time())
        exp = claims.get("exp")
        if exp is not None:
            try:
                if now > int(exp) + self._leeway_s:
                    raise AuthError(401, "Token has expired.")
            except (TypeError, ValueError) as exc:
                raise AuthError(401, "Invalid exp claim.") from exc

        if self._issuer and claims.get("iss") != self._issuer:
            raise AuthError(401, "Invalid token issuer.")

        if self._audience:
            aud = claims.get("aud")
            aud_ok = (aud == self._audience) or (isinstance(aud, list) and self._audience in aud)
            if not aud_ok:
                raise AuthError(401, "Invalid token audience.")

        subject = str(claims.get("sub") or "").strip()
        tenant_id = str(claims.get("tenant_id") or "").strip()
        if not subject or not tenant_id:
            raise AuthError(401, "Token missing required 'sub' or 'tenant_id' claim.")

        raw_roles = claims.get("roles")
        if isinstance(raw_roles, list):
            roles = frozenset(str(r).strip().lower() for r in raw_roles if str(r).strip())
        elif isinstance(claims.get("role"), str) and claims["role"].strip():
            roles = frozenset({str(claims["role"]).strip().lower()})
        else:
            roles = frozenset()

        return Principal(
            subject=subject,
            tenant_id=tenant_id,
            roles=roles,
            raw_claims=claims,
        )


def _extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise AuthError(401, "Missing Authorization bearer token.")
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() != "bearer" or not credentials.strip():
        raise AuthError(401, "Authorization header must use Bearer scheme.")
    return credentials.strip()


def get_current_principal(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal:
    """FastAPI dependency verifying the bearer token and attaching Principal to request.state."""
    verifier: TokenVerifier | None = getattr(request.app.state, "token_verifier", None)
    if verifier is None:
        deps = getattr(request.app.state, "deps", None)
        verifier = getattr(deps, "token_verifier", None)
    if verifier is None:
        raise HTTPException(status_code=500, detail="Token verifier not configured.")

    try:
        token = _extract_bearer_token(authorization)
        principal = verifier.verify(token)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    request.state.principal = principal
    return principal


def get_optional_principal(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal | None:
    """Dependency that authenticates when a bearer token is supplied, else returns None."""
    if not authorization:
        return None
    return get_current_principal(request, authorization)


def require_roles(*allowed_roles: str):
    """Dependency enforcing that the authenticated Principal holds at least one allowed role."""
    normalized_roles = frozenset(r.strip().lower() for r in allowed_roles if r.strip())

    def _dependency(principal: Principal = Depends(get_current_principal)) -> Principal:
        if not principal.has_any_role(normalized_roles):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: requires one of roles {sorted(normalized_roles)}.",
            )
        return principal

    return _dependency


def resolve_scoped_tenant_id(
    principal: Principal,
    requested_tenant_id: str | None = None,
) -> str:
    """
    Enforce tenant scoping:
    - Non-platform_admin callers are strictly bound to principal.tenant_id.
      Passing a conflicting X-Tenant-Id or body.tenant_id returns 403.
    - platform_admin callers may target a requested_tenant_id or default to principal.tenant_id.
    """
    if requested_tenant_id:
        clean_req = requested_tenant_id.strip()
        if clean_req and clean_req != principal.tenant_id:
            if "platform_admin" not in principal.roles:
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden: cross-tenant access is not permitted.",
                )
            return clean_req
    return principal.tenant_id
