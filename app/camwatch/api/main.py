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
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .. import __version__
from ..config import Settings
from ..logrotate import SizeTotalRotatingFileHandler
from .deps import get_state, set_state
from .routes import router as api_router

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


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.load()
        configure_logging(s)
        from .deps import build_state

        state = build_state(s)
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

    # D11：可选令牌鉴权。设置 CAMWATCH_API_TOKEN 后，所有 REST、证据图、
    # API 文档都要带 Authorization: Bearer <token>；管理页会提示输入并记在 localStorage。
    # 首页静态 HTML 放行（不含敏感数据），证据图改走 /api/incidents/{id}/frame 接口。
    api_token = (settings or Settings.load()).api_token
    if api_token:
        @app.middleware("http")
        async def token_guard(request: Request, call_next):  # type: ignore[no-untyped-def]
            path = request.url.path
            protected = (
                path.startswith("/api")
                or path in ("/docs", "/redoc", "/openapi.json")
            )
            if protected:
                provided = request.headers.get("authorization", "")
                if provided.lower().startswith("bearer "):
                    provided = provided[7:].strip()
                else:
                    provided = request.headers.get("x-api-key", "")
                if not secrets.compare_digest(provided, api_token):
                    return JSONResponse(
                        {"detail": "需要 API 令牌（Authorization: Bearer <CAMWATCH_API_TOKEN>）"},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            return await call_next(request)

    # 证据图目录仍由 worker 写盘，但只通过 /api/incidents/{id}/frame 鉴权后读取
    evidence_dir = Path((settings or Settings.load()).evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    # 首页与前端资源一律 no-cache（每次用 ETag 重校验），并给入口资源加 ?v=<mtime>：
    # 阶段4 把 app.js 从经典脚本改成 ES module，若浏览器还留着旧的 app.js（旧响应带
    # max-age=86400，不会重校验），新 HTML 以 type=module 加载旧脚本会因作用域变化导致
    # 所有内联 onclick 失效；?v= 变化可强制越过这类旧缓存。
    def _index_html() -> HTMLResponse:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        for url, rel in (("/static/app.js", "static/app.js"), ("/static/style.css", "static/style.css")):
            try:
                ver = int((WEB_DIR / rel).stat().st_mtime)
            except OSError:
                ver = 0
            html = html.replace(f'"{url}"', f'"{url}?v={ver}"')
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def index() -> HTMLResponse:
        return _index_html()

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(
            WEB_DIR / "static" / "favicon.svg",
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-cache"},
        )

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

    return app


app = create_app()
