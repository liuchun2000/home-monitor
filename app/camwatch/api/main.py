"""FastAPI 应用入口。

/            → 单页管理界面（camwatch/web/index.html）
/api/...     → REST 接口（含 /api/incidents/{id}/frame 证据图鉴权接口）
D11：不再把证据目录静态挂载到 /evidence，避免家人照片与证据图匿名可读。

生命周期：启动时装配全局状态并按配置拉起管道；关闭时停掉所有 worker、关数据库。
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from .. import __version__
from ..config import Settings
from ..logrotate import SizeTotalRotatingFileHandler
from ..storage import Storage
from .plugin_routes import discover_plugin_routes
from .routes import router as api_router
from .state import get_state, set_state

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(settings: Settings) -> None:
    """配置根日志：终端 + 文件双输出。

    - 终端 StreamHandler 与文件 FileHandler 用同一格式；
    - ``settings.log_file`` 留空则只输出到终端；
    - 文件日志按大小轮转（rotate）：单文件超过 ``log_max_bytes`` 切分为
      ``.1/.2/...``，备份数超过 ``log_backup_count`` 或总大小超过
      ``log_total_max_bytes`` 时删除最老备份；``log_max_bytes<=0`` 关闭轮转，
      退回普通 FileHandler（行为与旧版一致）；
    - 幂等：同一路径的文件 handler 已挂载时不重复添加（--reload 场景）；
    - 文件日志初始化失败（权限/磁盘）只告警，不阻止应用启动。
    """
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    fmt = logging.Formatter(_LOG_FORMAT)
    root = logging.getLogger()
    root.setLevel(level)

    # 终端：复用已存在的 StreamHandler（uvicorn 可能已配置），没有才补一个
    if not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in root.handlers
    ):
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        root.addHandler(stream)

    log_file = (settings.log_file or "").strip()
    if not log_file:
        return

    abs_path = os.path.abspath(log_file)
    if any(
        isinstance(h, logging.FileHandler) and h.baseFilename == abs_path
        for h in root.handlers
    ):
        return
    try:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        max_bytes = max(0, int(getattr(settings, "log_max_bytes", 0)))
        file_handler: logging.FileHandler
        if max_bytes > 0:
            file_handler = SizeTotalRotatingFileHandler(
                log_file,
                maxBytes=max_bytes,
                backupCount=max(0, int(getattr(settings, "log_backup_count", 0))),
                total_max_bytes=max(0, int(getattr(settings, "log_total_max_bytes", 0))),
                encoding="utf-8",
            )
        else:
            # log_max_bytes<=0：不轮转，保持旧版行为（单文件无限增长）。
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(fmt)
        file_handler.setLevel(level)
        root.addHandler(file_handler)
    except Exception as exc:  # noqa: BLE001 - 文件日志不可用不能阻止启动
        logging.getLogger(__name__).warning("文件日志初始化失败 %s: %s", log_file, exc)


def _page_html(filename: str, *assets: tuple[str, str]) -> HTMLResponse:
    """读取前端 HTML 并为指定资源 URL 追加 ?v=<mtime>（no-cache，便于越过旧缓存）。"""
    html = (WEB_DIR / filename).read_text(encoding="utf-8")
    for url, rel in assets:
        try:
            ver = int((WEB_DIR / rel).stat().st_mtime)
        except OSError:
            ver = 0
        html = html.replace(f'"{url}"', f'"{url}?v={ver}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def _page_ctx(request: Request, auth_settings: Settings) -> Any:
    from .authn import resolve_auth

    return resolve_auth(request, auth_settings, get_state().db)


def _register_page_routes(app: FastAPI, auth_settings: Settings) -> None:
    """注册管理页 / 登录页 / favicon 路由。"""
    # 首页与前端资源一律 no-cache（每次用 ETag 重校验），并给入口资源加 ?v=<mtime>：
    # 阶段4 把 app.js 从经典脚本改成 ES module，若浏览器还留着旧的 app.js（旧响应带
    # max-age=86400，不会重校验），新 HTML 以 type=module 加载旧脚本会因作用域变化导致
    # 所有内联 onclick 失效；?v= 变化可强制越过这类旧缓存。
    @app.get("/", include_in_schema=False)
    def index(request: Request) -> Response:
        """管理页：启用鉴权时未登录跳转 /login；首登未改密也先回登录页改密。"""
        if auth_settings.auth_enabled:
            ctx = _page_ctx(request, auth_settings)
            if not ctx.authenticated:
                return RedirectResponse("/login", status_code=302)
            if ctx.user is not None and ctx.user.must_change_password:
                return RedirectResponse("/login?change=1", status_code=302)
        return _page_html(
            "index.html",
            ("/static/app.js", "static/app.js"),
            ("/static/style.css", "static/style.css"),
        )

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request, change: str = "") -> Response:
        """独立登录 / 改密页；已正常登录访问则回首页，?change=1 时允许已登录用户改密。"""
        if not auth_settings.auth_enabled:
            return RedirectResponse("/", status_code=302)
        ctx = _page_ctx(request, auth_settings)
        if ctx.authenticated:
            must_change = ctx.user is not None and ctx.user.must_change_password
            if not must_change and change != "1":
                return RedirectResponse("/", status_code=302)
        return _page_html(
            "login.html",
            ("/static/style.css", "static/style.css"),
            ("/static/login.js", "static/login.js"),
        )

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-cache"},
        )


def _register_static_routes(app: FastAPI) -> None:
    """注册静态资源路由（固定文件映射 + 单层 modules + vendor，不放行任意路径）。"""
    # 阶段1：前端 CSS/JS 从单页拆出为独立文件，显式路由 serve（与 vendor 同风格、无 StaticFiles
    # 依赖）。固定文件名映射，不接受路径参数，避免任意文件读取；静态资源不含数据，放行鉴权。
    @app.get("/static/style.css", include_in_schema=False)
    def style_css() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "style.css", media_type="text/css",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/favicon.svg", include_in_schema=False)
    def favicon_svg() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/app.js", include_in_schema=False)
    def app_js() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "app.js", media_type="application/javascript",
            # 阶段4：app.js 变为 ES module 入口，禁缓存避免旧经典脚本残留
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/static/login.js", include_in_schema=False)
    def login_js() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "login.js", media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    # 阶段4：app.js 按职责拆为 static/modules/*.js（原生 ES module，无需打包器）。
    # 只允许固定命名规则的单层文件名，拒绝路径分隔符/穿越；文件不存在返回 404。
    _static_module_re = re.compile(r"^[a-z0-9_]+\.js$")

    @app.get("/static/modules/{name}", include_in_schema=False)
    def static_module(name: str) -> FileResponse:
        if not _static_module_re.match(name):
            raise HTTPException(status_code=404, detail="not found")
        path = WEB_DIR / "static" / "modules" / name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="not found")
        return FileResponse(
            path, media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    # G 组：本地化 hls.js（离线可部署）；前端在 auto/hls 模式且摄像头走 mediamtx 时使用。
    @app.get("/vendor/hls.min.js", include_in_schema=False)
    def hls_vendor() -> FileResponse:
        return FileResponse(
            WEB_DIR / "vendor" / "hls.min.js",
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )


def create_app(settings: Settings | None = None, *, db: Storage | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.load()
        configure_logging(s)
        from .bootstrap import build_state

        state = build_state(s, db=db)
        set_state(state)
        logger.info(
            "camwatch 启动: stub=%s db=%s evidence=%s",
            state.stub,
            state.settings.db_path,
            state.settings.evidence_dir,
        )
        state.supervisor.sync()
        try:
            yield
        finally:
            state.shutdown()
            set_state(None)
            logger.info("camwatch 已停止")

    app = FastAPI(title="camwatch", version=__version__, lifespan=lifespan)
    app.include_router(api_router)
    # P1-3：第三方插件 REST 路由（camwatch.routes entry_points），统一挂到 /api/plugins/<name>
    app.include_router(discover_plugin_routes())

    # 登录鉴权（方案 A）：浏览器 Session Cookie + 服务令牌 Bearer 双通道。
    # 保护全部 /api（白名单：/api/health、/api/auth/login|me|logout）与 API 文档；
    # 页面层：未登录访问 / 重定向到独立登录页 /login（已登录访问 /login 回首页）。
    # CAMWATCH_AUTH_ENABLED=0 仅用于测试/排障关闭。
    auth_settings = settings or Settings.load()
    if auth_settings.auth_enabled:
        from .authn import make_auth_guard

        app.middleware("http")(make_auth_guard(auth_settings))

    # 证据图目录仍由 worker 写盘，但只通过 /api/incidents/{id}/frame 鉴权后读取
    evidence_dir = Path((settings or Settings.load()).evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    _register_page_routes(app, auth_settings)
    _register_static_routes(app)
    return app


app = create_app()
