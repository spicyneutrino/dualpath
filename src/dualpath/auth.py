"""Verified principal extraction and school-level tenant authorization for AWS Cognito JWT vs local dev.

In `cognito_jwt` mode:
- Authentication fails closed (HTTP 401) on missing, malformed, or expired API Gateway HTTP API v2 JWT claims.
- Client-supplied `X-Actor` headers are NEVER read or trusted.
- Authorization enforces school-level isolation (`custom:school_id`) on every cohort, student, case, document,
  import preview, and PDF operation, rejecting missing or mismatched school claims with HTTP 403.
"""

from __future__ import annotations

import time
from math import isfinite
from typing import Annotated, Any, Literal

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel

AuthMode = Literal["local_dev", "cognito_jwt"]


class Principal(BaseModel):
    """Authenticated actor identity mapped into `AuditEvent.actor` and school-level authorization."""

    actor: str
    display_name: str
    email: str | None = None
    groups: tuple[str, ...] = ()
    tenant_id: str | None = None
    auth_mode: Literal["cognito_jwt", "aws_iam", "local_dev"]


def _parse_groups(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    text = str(raw).strip().strip("[]")
    return tuple(part.strip() for part in text.replace(",", " ").split() if part.strip())


def principal_from_http_api_event(event: dict[str, Any], *, now_epoch: float | None = None) -> Principal:
    """Extract a verified Cognito JWT principal from an API Gateway HTTP API v2 event.

    Raises `PermissionError` when required claims are missing, malformed, or expired.
    """
    if not isinstance(event, dict):
        raise PermissionError("Missing trusted API Gateway event")
    ctx = event.get("requestContext") or {}
    auth = ctx.get("authorizer") or {}
    jwt = auth.get("jwt") if isinstance(auth, dict) else None
    claims = jwt.get("claims") if isinstance(jwt, dict) else None
    if not isinstance(claims, dict):
        raise PermissionError("Missing verified Cognito JWT claims")
    iss = str(claims.get("iss") or "").strip()
    sub = str(claims.get("sub") or "").strip()
    if not iss or not sub:
        raise PermissionError("Cognito JWT claims must include nonblank iss and sub")
    try:
        exp = float(claims["exp"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise PermissionError("Invalid exp claim in Cognito JWT") from exc
    if not isfinite(exp):
        raise PermissionError("Invalid exp claim in Cognito JWT")
    current = time.time() if now_epoch is None else now_epoch
    if exp <= current:
        raise PermissionError("Cognito JWT token has expired")
    email = str(claims.get("email") or "").strip() or None
    tenant = str(claims.get("custom:school_id") or "").strip() or None
    groups = _parse_groups(claims.get("cognito:groups"))
    return Principal(
        actor=f"{iss}#{sub}",
        display_name=email or sub,
        email=email,
        groups=groups,
        tenant_id=tenant,
        auth_mode="cognito_jwt",
    )


def require_school_access(principal: Principal, target_school_id: str | None) -> str | None:
    """Enforce school-level tenant isolation in `cognito_jwt` mode.

    Returns the effective authorized school_id (the principal's `tenant_id` in cloud mode, or `target_school_id`
    in local dev mode). Raises HTTP 403 if a cloud principal lacks a school assignment or requests another school.
    """
    if principal.auth_mode != "cognito_jwt":
        return target_school_id
    if not principal.tenant_id:
        raise HTTPException(403, "Authenticated user is not assigned to a school (missing custom:school_id)")
    if target_school_id is not None and target_school_id.strip() and target_school_id.strip() != principal.tenant_id:
        raise HTTPException(403, "Access denied for another school's records")
    return principal.tenant_id


def make_principal_dependency(auth_mode: AuthMode):
    """Return a FastAPI dependency that resolves the verified `Principal`."""
    if auth_mode == "cognito_jwt":
        def _cognito_principal(request: Request) -> Principal:
            event = request.scope.get("aws.event")
            try:
                principal = principal_from_http_api_event(event)
            except PermissionError as exc:
                raise HTTPException(401, str(exc) or "Valid Cognito JWT authorization is required") from exc
            require_school_access(principal, None)
            request.state.principal = principal
            return principal

        return _cognito_principal

    if auth_mode == "local_dev":
        def _local_dev_principal(request: Request, x_actor: Annotated[str, Header()] = "counselor") -> Principal:
            if not x_actor.strip():
                raise HTTPException(422, "X-Actor must not be blank")
            actor = x_actor.strip()
            principal = Principal(actor=actor, display_name=actor, auth_mode="local_dev")
            request.state.principal = principal
            return principal

        return _local_dev_principal

    raise ValueError(f"Unknown auth_mode {auth_mode!r}")
