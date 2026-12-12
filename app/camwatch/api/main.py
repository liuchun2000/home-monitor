"""FastAPI 应用入口。

/            → 单页管理界面（camwatch/web/index.html）
/api/...     → REST 接口
/evidence/.. → 证据图（直接映射到 CAMWATCH_EVIDENCE_DIR）

生命周期：启动时装配全局状态并按配置拉起管道；关闭时停掉所有 worker、关数据库。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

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

    evidence_dir = Path((settings or Settings.load()).evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/evidence", StaticFiles(directory=str(evidence_dir)), name="evidence")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    return app


app = create_app()
