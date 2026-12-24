"""路由域：auth（登录、登出、当前身份、首次改密/修改密码）。"""
from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...auth import (
    COOKIE_NAME,
    hash_password,
    hash_token,
    new_token,
    validate_new_password,
    verify_password,
)
from ..authn import resolve_auth
from ..state import StateDep

router = APIRouter(prefix="/api")

# 登录失败锁定：连续 5 次失败锁定 5 分钟（纯内存/DB 计数，无需额外依赖）
MAX_LOGIN_FAILURES = 5
LOCK_SECONDS = 300.0


class LoginIn(BaseModel):
    username: str = ""
    password: str = ""


class ChangePasswordIn(BaseModel):
    old_password: str = ""
    new_password: str = ""


def _same_origin(request: Request) -> bool:
    """登录接口防登录 CSRF：带 Origin 时必须与 Host 同源；无 Origin（curl/脚本）放行。"""
    origin = request.headers.get("origin", "").strip()
    if not origin:
        return True
    try:
        origin_netloc = urlparse(origin).netloc.lower()
    except ValueError:
        return False
    host = request.headers.get("host", "").strip().lower()
    return bool(origin_netloc) and origin_netloc == host


def _session_response(body: dict[str, Any], token: str, max_age: int) -> JSONResponse:
    """返回 JSON 并写入会话 Cookie（HttpOnly + SameSite=Lax，同源请求才会自动携带）。"""
    response = JSONResponse(body)
    kwargs: dict[str, Any] = {
        "key": COOKIE_NAME,
        "value": token,
        "path": "/",
        "httponly": True,
        "samesite": "lax",
    }
    if max_age > 0:
        kwargs["max_age"] = max_age
    response.set_cookie(**kwargs)
    return response


@router.get("/auth/me")
def auth_me(request: Request, st: StateDep) -> dict[str, Any]:
    """当前登录状态探测（公开）：未登录返回 authenticated=false，不报 401。"""
    if not st.settings.auth_enabled:
        return {
            "authenticated": True,
            "auth_enabled": False,
            "username": "anonymous",
            "must_change_password": False,
            "csrf_token": "",
            "auth_kind": "",
        }
    ctx = resolve_auth(request, st.settings, st.db)
    if not ctx.authenticated:
        return {"authenticated": False, "auth_enabled": True}
    return {
        "authenticated": True,
        "auth_enabled": True,
        "username": ctx.user.username if ctx.user else "api-token",
        "must_change_password": bool(ctx.user and ctx.user.must_change_password),
        "csrf_token": ctx.csrf_token if ctx.kind == "cookie" else "",
        "auth_kind": ctx.kind,
    }


@router.post("/auth/login")
def auth_login(payload: LoginIn, request: Request, st: StateDep) -> JSONResponse:
    """校验凭据并签发会话：同源检查 → 锁定检查 → 密码校验 → 落库 token_hash 并下发 Cookie。

    数据库只保存 token 的哈希，明文 token 仅随本次响应写入 HttpOnly Cookie，
    csrf_token 随响应体返回给页面；库泄露也无法直接伪造会话。
    """
    if not (payload.username or "").strip() or not payload.password:
        raise HTTPException(400, "请输入用户名和密码")
    # 防登录 CSRF：带 Origin 时必须与 Host 同源，避免第三方页面代发登录请求。
    if not _same_origin(request):
        raise HTTPException(403, "跨站登录请求被拒绝")
    db, settings = st.db, st.settings
    username = payload.username.strip()
    password = payload.password
    user = db.get_user_by_username(username)
    now = time.time()
    if user is None:
        raise HTTPException(401, "用户名或密码错误")
    # 先检查锁定窗口再校验密码：锁定期内不暴露密码对错，也不继续累加失败次数。
    if user.locked_until and user.locked_until > now:
        wait = int(user.locked_until - now) + 1
        raise HTTPException(429, f"登录失败次数过多，请 {wait} 秒后再试")
    if not verify_password(password, user.password_hash):
        attempts = user.failed_attempts + 1
        # 连续失败达到阈值才锁定，否则只累加计数；成功登录会清零。
        locked_until = now + LOCK_SECONDS if attempts >= MAX_LOGIN_FAILURES else 0.0
        db.update_user_login_failure(user.id, attempts, locked_until)
        raise HTTPException(401, "用户名或密码错误")

    db.mark_user_login_success(user.id)
    # 顺带清理过期会话，防止 session 表在长期运行中无限增长。
    db.delete_expired_sessions(now)
    token = new_token()
    csrf_token = new_token()
    ttl = int(settings.session_ttl_s)
    # session_ttl_s <= 0 表示会话永不过期（expires_at=None）。
    expires_at = now + ttl if ttl > 0 else None
    db.create_session(
        user_id=user.id,
        token_hash=hash_token(token),
        csrf_token=csrf_token,
        expires_at=expires_at,
        created_at=now,
    )
    return _session_response(
        {
            "ok": True,
            "username": user.username,
            "must_change_password": bool(user.must_change_password),
            "csrf_token": csrf_token,
        },
        token,
        ttl if ttl > 0 else 0,
    )


@router.post("/auth/logout")
def auth_logout(request: Request, st: StateDep) -> JSONResponse:
    """登出：吊销当前会话并清除 Cookie（幂等，未登录也可调用）。"""
    cookie = request.cookies.get(COOKIE_NAME, "")
    if cookie:
        st.db.delete_session(hash_token(cookie))
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@router.post("/auth/change-password")
def auth_change_password(payload: ChangePasswordIn, request: Request, st: StateDep) -> JSONResponse:
    """修改密码（含首次登录强制改密）：成功后吊销该用户全部会话，需用新密码重新登录。"""
    ctx = resolve_auth(request, st.settings, st.db)
    if not ctx.authenticated or ctx.user is None:
        raise HTTPException(401, "需要用户登录会话")
    user = ctx.user
    old_password = payload.old_password or ""
    new_password = payload.new_password or ""
    if not verify_password(old_password, user.password_hash):
        raise HTTPException(400, "原密码错误")
    err = validate_new_password(user.username, old_password, new_password)
    if err:
        raise HTTPException(400, err)
    st.db.update_user_password(user.id, hash_password(new_password))
    st.db.delete_user_sessions(user.id)
    response = JSONResponse({"ok": True, "relogin": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    return response
