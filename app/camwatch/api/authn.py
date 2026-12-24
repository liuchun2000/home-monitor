"""请求鉴权：浏览器会话 Cookie 与服务级 Bearer 令牌双通道。

- 浏览器管理页：登录后由服务端下发 HttpOnly + SameSite=Lax 会话 Cookie；
  写请求（非 GET/HEAD/OPTIONS）额外校验 X-CSRF-Token（与会话绑定），防 CSRF。
- 脚本 / 健康检查 / 第三方集成：Authorization: Bearer <CAMWATCH_API_TOKEN>
  （兼容 X-API-Key）。Bearer 由调用方显式附加、天然免疫 CSRF，因此免检 CSRF。
- 首次登录强制改密：must_change_password=1 的用户只允许访问改密/登出/me 接口。

此模块只负责「解析凭证 + 放行/拦截」；会话与用户的存取在 db.py，密码原语在 auth.py。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from ..auth import COOKIE_NAME, CSRF_HEADER, UserRecord, hash_token
from ..config import Settings

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# 受保护的文档端点（/docs、/redoc、/openapi.json）
PROTECTED_DOC_PATHS = frozenset({
    "/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect",
})
# 无需登录即可访问的 API：健康检查（容器探活）、登录、当前身份探测、登出
PUBLIC_API_PATHS = frozenset({
    "/api/health", "/api/auth/login", "/api/auth/me", "/api/auth/logout",
})
PUBLIC_STATIC_PATHS = frozenset({"/", "/login", "/favicon.ico"})
PUBLIC_PREFIXES = ("/static/", "/vendor/")
# 首登强制改密（must_change_password=1）期间仍允许访问的接口
MUST_CHANGE_ALLOWED = frozenset({
    "/api/auth/me", "/api/auth/change-password", "/api/auth/logout",
})


@dataclass
class AuthContext:
    """一次请求的认证结果，挂在 request.state.auth 上供路由读取。"""

    authenticated: bool = False
    kind: str = ""  # "cookie"（浏览器会话）| "token"（服务级 Bearer 令牌）
    user: UserRecord | None = None
    csrf_token: str = ""
    session_token_hash: str = ""


def is_public_path(path: str) -> bool:
    if path in PUBLIC_STATIC_PATHS or path in PUBLIC_API_PATHS:
        return True
    return path.startswith(PUBLIC_PREFIXES)


def _extract_bearer(request: Request) -> str:
    raw = request.headers.get("authorization", "")
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def resolve_auth(request: Request, settings: Settings, db: Any) -> AuthContext:
    """解析请求凭证：先比对服务级 Bearer 令牌，再查浏览器会话 Cookie。

    过期会话在此惰性删除；数据库异常不在此吞掉（鉴权失败即拒绝更安全）。
    """
    ctx = AuthContext()
    provided = _extract_bearer(request)
    service_token = (settings.api_token or "").strip()
    if provided and service_token and secrets.compare_digest(provided, service_token):
        ctx.authenticated = True
        ctx.kind = "token"
        return ctx

    cookie = request.cookies.get(COOKIE_NAME, "")
    if not cookie:
        return ctx
    token_hash = hash_token(cookie)
    found = db.get_session_with_user(token_hash)
    if found is None:
        return ctx
    session, user = found
    now = time.time()
    if session.expires_at is not None and session.expires_at <= now:
        db.delete_session(token_hash)
        return ctx
    ctx.authenticated = True
    ctx.kind = "cookie"
    ctx.user = user
    ctx.csrf_token = session.csrf_token
    ctx.session_token_hash = token_hash
    return ctx


def _unauthorized() -> JSONResponse:
    return JSONResponse(
        {"detail": "未登录或会话已失效，请先登录"},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def make_auth_guard(settings: Settings) -> Callable[..., Any]:
    """构造 FastAPI HTTP 中间件函数（闭包绑定 create_app 时的 settings）。"""

    def _db() -> Any:
        # 延迟导入 get_state：state.py 依赖本模块构造鉴权守卫，避免模块级循环导入。
        from .state import get_state

        return get_state().db

    async def guard(request: Request, call_next: Callable[..., Any]) -> Response:
        path = request.url.path
        protected = path.startswith("/api") or path in PROTECTED_DOC_PATHS
        # 门禁顺序：公开路径 → 认证 → 首次登录强制改密 → cookie 会话的 CSRF 校验；
        # 任一层不通过即短路，不再执行后续检查或业务路由。
        if not protected or is_public_path(path):
            return await call_next(request)

        ctx = resolve_auth(request, settings, _db())
        if not ctx.authenticated:
            return _unauthorized()
        user = ctx.user
        if (
            user is not None
            and user.must_change_password
            and path not in MUST_CHANGE_ALLOWED
        ):
            return JSONResponse(
                {"detail": "首次登录必须修改密码"},
                status_code=403,
            )
        # Bearer token 由调用方显式携带，不依赖浏览器自动附加，因此只校验 cookie 会话；
        # compare_digest 避免按字节早退泄露时序信息。
        if ctx.kind == "cookie" and request.method.upper() not in SAFE_METHODS:
            provided_csrf = request.headers.get(CSRF_HEADER, "")
            if not provided_csrf or not secrets.compare_digest(
                provided_csrf, ctx.csrf_token
            ):
                return JSONResponse(
                    {"detail": "CSRF 校验失败，请刷新页面后重试"},
                    status_code=403,
                )
        # 认证上下文挂到 request.state，供路由层复用而不重复解析凭据。
        request.state.auth = ctx
        return await call_next(request)

    return guard
