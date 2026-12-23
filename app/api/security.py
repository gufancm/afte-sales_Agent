"""认证与租户上下文（LLD §12.1）。tenant_id/user_id 只来自可信令牌，不取请求体。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

import jwt
from fastapi import Header, HTTPException, Request

from app.config import get_settings


@dataclass
class Ctx:
    tenant_id: str
    user_id: str
    trace_id: str
    roles: tuple[str, ...] = ()


async def get_ctx(
    request: Request,
    authorization: str | None = Header(default=None),
    x_tenant_id: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
    x_reviewer_role: str | None = Header(default=None),
) -> Ctx:
    s = get_settings()
    trace = getattr(request.state, "trace_id", None) or str(uuid.uuid4())
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1]
        try:
            payload = jwt.decode(token, s.jwt_secret, algorithms=[s.jwt_alg], issuer=s.jwt_issuer,
                                 options={"require": ["sub", "tenant_id", "exp"]})
            roles = payload.get("roles", payload.get("role", []))
            if isinstance(roles, str):
                roles = [roles]
            if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
                raise HTTPException(401, "INVALID_TOKEN")
            if not all(isinstance(payload[k], str) and payload[k].strip() for k in ("sub", "tenant_id")):
                raise HTTPException(401, "INVALID_TOKEN")
            return Ctx(payload["tenant_id"], payload["sub"], trace, tuple(roles))
        except jwt.PyJWTError:
            raise HTTPException(status_code=401, detail="INVALID_TOKEN")
    # 仅开发环境允许用头部直接传租户/用户
    if s.app_env in ("development", "test") and x_tenant_id and x_user_id:
        return Ctx(x_tenant_id, x_user_id, trace, (x_reviewer_role,) if x_reviewer_role else ())
    raise HTTPException(status_code=401, detail="MISSING_CREDENTIALS")