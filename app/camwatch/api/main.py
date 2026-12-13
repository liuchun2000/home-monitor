"""FastAPI 应用入口。

/            → 单页管理界面（camwatch/web/index.html）
/api/...     → REST 接口（含 /api/incidents/{id}/frame 证据图鉴权接口）
D11：不再把证据目录静态挂载到 /evidence，避免家人照片与证据图匿名可读。

生命周期：启动时装配全局状态并按配置拉起管道；关闭时停掉所有 worker、关数据库。
"""

from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from ..config import Settings
from .deps import get_state, set_state
from .routes import router as api_router

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings.load()
        logging.basicConfig(
            level=getattr(logging, s.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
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

    app = FastAPI(title="camwatch", version="0.2.0", lifespan=lifespan)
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

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    return app


app = create_app()
