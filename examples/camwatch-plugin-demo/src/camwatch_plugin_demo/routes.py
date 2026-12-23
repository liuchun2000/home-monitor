"""示例插件路由与前端面板演示（entry point: camwatch.routes）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import Response

camwatch_contract = "1.2"

UI = {
    "label": "示例面板",
    "hint": "第三方插件 REST 路由 + 前端挂载点演示（请求 /api/plugins/demo/ping）",
}

router = APIRouter()

_UI_JS = """export async function mount(ctx) {
  const data = await ctx.api('/api/plugins/demo/ping');
  ctx.root.innerHTML = `<div class="card"><h3>示例插件面板</h3>
    <div class="muted" style="font-size:12px">前端模块由插件自己的路由提供（/api/plugins/demo/ui.js），
    后端数据来自 /api/plugins/demo/ping：</div>
    <pre style="white-space:pre-wrap">${ctx.esc(JSON.stringify(data, null, 2))}</pre></div>`;
}
"""


@router.get("/ping")
def ping() -> dict[str, Any]:
    return {"ok": True, "plugin": "demo", "message": "hello from camwatch-plugin-demo"}


@router.get("/ui.js")
def ui_js() -> Response:
    return Response(content=_UI_JS, media_type="text/javascript")
