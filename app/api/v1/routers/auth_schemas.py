from __future__ import annotations

# app/api/v1/routers/auth_schemas.py: 定义 auth 路由私有的 v1 请求和响应模型。

from typing import Literal

from pydantic import BaseModel, Field


class AuthLoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=256)
    password: str = Field(..., min_length=1, max_length=1024)


class AuthChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=1024)
    new_password: str = Field(..., min_length=1, max_length=1024)


class AuthTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    role: str
    roles: list[str]
    permissions: list[str]
    user_id: str
    username: str
    tenant_id: str
    company_id: str
    department_id: str


class CurrentUserResponse(BaseModel):
    id: str
    username: str
    role: str
    roles: list[str]
    permissions: list[str]
    tenant_id: str
    company_id: str
    department_id: str
    display_name: str | None = None


class AuthLogoutResponse(BaseModel):
    status: Literal["ok"] = "ok"
