"""API 路由与响应结构契约快照。

固化两类契约，防止路由调整或字段误改影响前端与客户端：
  1. 路由注册表快照：全部 (method, path) 集合，确保端点不丢失、改名或改方法；
  2. 核心只读端点响应字段结构快照：字段集合稳定，前端与客户端依赖它。
response_model 由函数签名决定，无需单独快照。

用 stub 模式 + 临时库驱动，不碰真实摄像头/网络。conftest 的 autouse fixture 会在
每个测试前清掉 CAMWATCH_STUB，因此测试内部显式设置并在结束时恢复。

运行：
    cd app && .venv/bin/python -m pytest tests/test_api_contracts.py -q
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.routing import APIRoute

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


# --------------------------------------------------------------------------- 路由清单快照
# 83 个端点的 (method, /api/path) 基线；新增/删改会触发失败，
# 需人工确认后更新基线，以防路由被意外改动。
EXPECTED_ROUTES: set[tuple[str, str]] = {
    ("GET", "/api/health"),
    ("GET", "/api/health/alerts"),
    ("GET", "/api/plugins"),
    ("GET", "/api/spaces"),
    ("POST", "/api/spaces"),
    ("PUT", "/api/spaces/{space_id}"),
    ("DELETE", "/api/spaces/{space_id}"),
    ("GET", "/api/cameras"),
    ("POST", "/api/cameras"),
    ("PUT", "/api/cameras/{camera_id}"),
    ("DELETE", "/api/cameras/{camera_id}"),
    ("POST", "/api/cameras/{camera_id}/probe"),
    ("POST", "/api/onvif/discover"),
    ("POST", "/api/onvif/stream-uri"),
    ("POST", "/api/onvif/device-info"),
    ("GET", "/api/cameras/{camera_id}/snapshot"),
    ("POST", "/api/cameras/{camera_id}/start"),
    ("POST", "/api/cameras/{camera_id}/stop"),
    ("POST", "/api/cameras/{camera_id}/reset-cooldown"),
    ("POST", "/api/cameras/{camera_id}/rules/{rule_id}/reset-cooldown"),
    # M4：宠物丢失跨摄像头状态机（档案 CRUD、状态、事件、观测录入与手动评估）
    ("GET", "/api/pets"),
    ("POST", "/api/pets"),
    ("GET", "/api/pets/status"),
    ("GET", "/api/pets/events"),
    ("POST", "/api/pets/observe"),
    ("POST", "/api/pets/evaluate"),
    ("PUT", "/api/pets/{pet_id}"),
    ("DELETE", "/api/pets/{pet_id}"),
    ("POST", "/api/pets/{pet_id}/reset"),
    # M5：空间级区域 ROI、区域绑定与 schedule 规则状态持久化
    ("GET", "/api/zones"),
    ("POST", "/api/zones"),
    ("PUT", "/api/zones/{zone_id}"),
    ("DELETE", "/api/zones/{zone_id}"),
    ("GET", "/api/zone-bindings"),
    ("POST", "/api/zone-bindings"),
    ("PUT", "/api/zone-bindings/{binding_id}"),
    ("DELETE", "/api/zone-bindings/{binding_id}"),
    ("GET", "/api/zone-states"),
    ("DELETE", "/api/zone-states/{camera_id}/{rule_id}"),
    # M6：外部传感器输入（事件历史、读数写入、最新状态与清除状态）
    ("GET", "/api/sensors/events"),
    ("POST", "/api/sensors/events"),
    ("GET", "/api/sensors/states"),
    ("DELETE", "/api/sensors/states/{space_id}/{sensor_id}"),
    # M7：Home Assistant 原生集成（MQTT Discovery 手动刷新）
    ("POST", "/api/ha/discovery/refresh"),
    ("GET", "/api/dashboard"),
    ("PUT", "/api/dashboard"),
    ("GET", "/api/meta/defaults"),
    ("GET", "/api/schema/rules"),
    ("GET", "/api/rules"),
    ("POST", "/api/rules"),
    ("PUT", "/api/rules/{rule_id}"),
    ("DELETE", "/api/rules/{rule_id}"),
    ("GET", "/api/incidents"),
    ("GET", "/api/incidents/search"),
    ("GET", "/api/incidents/export.csv"),
    ("PATCH", "/api/incidents/{incident_id}/note"),
    ("PATCH", "/api/incidents/{incident_id}/annotation"),
    ("GET", "/api/incidents/{incident_id}/annotations"),
    ("POST", "/api/incidents/batch-annotate"),
    ("POST", "/api/incidents/batch-delete"),
    ("DELETE", "/api/incidents"),
    ("DELETE", "/api/incidents/{incident_id}"),
    ("GET", "/api/incidents/{incident_id}/frame"),
    ("GET", "/api/incidents/{incident_id}/clip"),
    ("GET", "/api/faces"),
    ("GET", "/api/faces/photo/{name}/{filename}"),
    ("DELETE", "/api/faces/photo/{name}/{filename}"),
    ("POST", "/api/faces"),
    ("POST", "/api/faces/reload"),
    ("PUT", "/api/faces/rename"),
    ("DELETE", "/api/faces/person/{name}"),
    ("GET", "/api/status"),
    ("POST", "/api/pipeline/sync"),
    ("POST", "/api/admin/components/reload"),
    ("POST", "/api/evaluation/miss-reports"),
    ("GET", "/api/evaluation/miss-reports"),
    ("DELETE", "/api/evaluation/miss-reports/{report_id}"),
    ("GET", "/api/evaluation/summary"),
    ("GET", "/api/evaluation/export"),
    # 登录鉴权（v3）：当前身份 / 登录 / 登出 / 改密（含首登强制改密）
    ("GET", "/api/auth/me"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/change-password"),
    # 多品牌云台控制（camwatch.camera_control）
    ("GET", "/api/camera-control/drivers"),
    ("GET", "/api/camera-control/cameras/{camera_id}"),
    ("POST", "/api/camera-control/cameras/{camera_id}/move"),
    ("POST", "/api/camera-control/cameras/{camera_id}/stop"),
    ("POST", "/api/camera-control/cameras/{camera_id}/presets"),
    ("POST", "/api/camera-control/cameras/{camera_id}/home"),
}


def _route_snapshot() -> set[tuple[str, str]]:
    from camwatch.api.routes import router

    snap: set[tuple[str, str]] = set()
    for r in router.routes:
        if not isinstance(r, APIRoute):
            continue
        for m in (r.methods or set()):
            if m not in {"HEAD", "OPTIONS"}:
                snap.add((m, r.path))
    return snap


def test_contract_route_registry() -> None:
    """路由清单：89 个端点的 (method, path) 完整且不变。"""
    snap = _route_snapshot()
    missing = EXPECTED_ROUTES - snap
    extra = snap - EXPECTED_ROUTES
    assert not missing, f"路由表中缺少端点: {sorted(missing)}"
    assert not extra, f"出现未登记的新路由（确认后更新基线）: {sorted(extra)}"
    assert len(snap) == 89, f"端点总数应为 89，实际 {len(snap)}"


# --------------------------------------------------------------------------- 响应结构快照
@pytest.fixture
def api_client() -> Iterator[Any]:
    """stub 模式的 TestClient，自带临时目录；退出时清理全局 state 与目录。"""
    from fastapi.testclient import TestClient

    from camwatch.api.deps import build_state, set_state
    from camwatch.api.main import create_app
    from camwatch.config import Settings

    old = os.environ.get("CAMWATCH_STUB")
    os.environ["CAMWATCH_STUB"] = "1"
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-api-contract-"))
    settings = Settings(
        db_path=str(tmp / "api.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        auto_start=False,
        mqtt_enabled=False,
        stream_buffer_s=0.0,
    )
    state = build_state(settings)
    set_state(state)
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            yield client
    finally:
        state.shutdown()
        set_state(None)
        if old is None:
            os.environ.pop("CAMWATCH_STUB", None)
        else:
            os.environ["CAMWATCH_STUB"] = old
        shutil.rmtree(tmp, ignore_errors=True)


def test_contract_health_response_shape(api_client: Any) -> None:
    """/api/health 字段集合稳定（前端健康检查依赖）。"""
    body = api_client.get("/api/health").json()
    assert isinstance(body, dict)
    required = {
        "ok", "stub", "version", "timezone", "pose", "face",
        "pose_ready", "face_ready", "detector_ready", "vlm_reachable", "errors",
    }
    assert required <= set(body), f"/api/health 缺少字段: {required - set(body)}"


def test_contract_rules_response_shape(api_client: Any) -> None:
    """/api/rules 列表项字段集合稳定（规则编辑器依赖）。"""
    body = api_client.get("/api/rules").json()
    assert isinstance(body, list) and body
    item = body[0]
    required = {
        "id", "name", "trigger_mode", "trigger_classes", "enabled",
        "confidence_threshold", "cooldown_s", "vlm_max_frames",
    }
    assert required <= set(item), f"规则项缺少字段: {required - set(item)}"


def test_contract_rule_schema_response_shape(api_client: Any) -> None:
    """/api/schema/rules 暴露规则字段元数据（单一事实来源端点）。"""
    body = api_client.get("/api/schema/rules").json()
    assert {"fields", "hints", "preset_rule_ids", "vlm_schema"} <= set(body)
    assert isinstance(body["fields"], list) and len(body["fields"]) >= 30
    # 每项字段元数据至少含 field/label/type/section
    for item in body["fields"]:
        assert {"field", "label", "type", "section"} <= set(item), f"字段元数据缺项: {item}"
    # 预置规则 id 与 /api/meta/defaults 一致
    assert set(body["preset_rule_ids"]) == {"fall", "stranger", "pet_appear", "window_open", "water_leak"}
    # 数值字段带合法边界 + 单项说明（前端 input title 直接用）
    with_limits = [f for f in body["fields"] if "limit" in f]
    assert any(f["field"] == "idle_interval_s" for f in with_limits)
    assert all(f.get("tip") for f in with_limits), "数值字段应带 tip 说明"
    assert any(f.get("gate") == "trigger_mode:motion" for f in body["fields"])
    # 关联说明由后端提供，前端直接渲染
    assert len(body["hints"]) >= 7 and all(isinstance(h, str) and h for h in body["hints"])


def test_contract_status_response_shape(api_client: Any) -> None:
    """/api/status 是每摄像头状态行列表，字段稳定（状态面板依赖）。"""
    body = api_client.get("/api/status").json()
    assert isinstance(body, list)
    if body:  # auto_start=False 时可能无 worker，列表可为空；有则校验字段
        required = {"camera_id", "camera_name", "state", "rules", "incidents", "notify"}
        assert required <= set(body[0]), f"状态行缺少字段: {required - set(body[0])}"


def test_contract_frontend_assets(api_client: Any) -> None:
    """前端静态资源契约：首页引用 CSS/JS，且脚本资源可加载、关键函数齐全。"""
    html_resp = api_client.get("/")
    html = html_resp.text
    assert 'href="/static/style.css' in html, "首页应引用 style.css"
    assert 'src="/static/app.js' in html, "首页应引用 app.js"
    assert "cameraModal" in html, "编辑弹窗 DOM 应留在首页"
    css = api_client.get("/static/style.css")
    js = api_client.get("/static/app.js")
    # 缓存防护：首页/入口/CSS 均 no-cache，且入口资源带 ?v=<mtime> 版本参数，
    # 避免浏览器缓存的脚本与 type=module 首页混用导致内联 onclick 失效。
    assert "no-cache" in html_resp.headers.get("cache-control", ""), "首页应 no-cache"
    assert "?v=" in html and "/static/app.js?v=" in html and "/static/style.css?v=" in html, \
        "入口资源应带版本参数"
    assert "no-cache" in css.headers.get("cache-control", ""), "style.css 应 no-cache"
    assert "no-cache" in js.headers.get("cache-control", ""), "app.js 应 no-cache"
    assert css.status_code == 200 and "text/css" in css.headers.get("content-type", "")
    assert js.status_code == 200 and "javascript" in js.headers.get("content-type", "")
    login_js = api_client.get("/static/login.js")
    assert login_js.status_code == 200 and "javascript" in login_js.headers.get("content-type", "")
    assert "no-cache" in login_js.headers.get("cache-control", ""), "login.js 应 no-cache"
    assert "authOverlay" not in html, "登录已独立为 /login 页，首页不应再有登录遮罩"
    # 入口为 ES module，按职责加载 static/modules/*.js；逐个验证可加载 + 关键脚本齐全
    assert 'type="module"' in html, "app.js 应以 type=module 加载"
    module_names = (
        "core", "auth", "media", "dashboard", "routing", "status", "spaces",
        "cameras", "pets", "zones", "sensors", "onvif", "rules", "incidents", "faces",
        "evaluation",
    )
    bundle = js.text
    for name in module_names:
        resp = api_client.get(f"/static/modules/{name}.js")
        assert resp.status_code == 200, f"模块加载失败: {name}.js"
        assert "javascript" in resp.headers.get("content-type", ""), f"模块 MIME 不对: {name}.js"
        assert f"./modules/{name}.js" in js.text, f"入口未装配模块: {name}.js"
        bundle += "\n" + resp.text
    for token in ("function editCam", "tickCooldowns", "reloadAll", "reset-cooldown"):
        assert token in bundle, f"前端脚本缺少关键函数: {token}"
    # 规则字段元数据统一来自 /api/schema/rules，前端不另存字段表
    rules_js = api_client.get("/static/modules/rules.js").text
    assert "/api/schema/rules" in rules_js and "applyRuleSchema" in rules_js, \
        "rules.js 应从 /api/schema/rules 派生字段元数据"
    assert "const RULE_FIELDS = [" not in rules_js, "rules.js 不应再硬编码 RULE_FIELDS"
    assert "const RULE_FIELD_LIMITS = {" not in rules_js, "rules.js 不应再硬编码 RULE_FIELD_LIMITS"
    # 交互组件契约（统一确认/输入弹窗、防重复提交、懒加载、弹窗 a11y）
    core_js = api_client.get("/static/modules/core.js").text
    assert 'id="confirmModal"' in html, "缺少统一确认弹窗 DOM"
    # 编辑/确认类弹窗为严格模态（点击遮罩不关闭），查看类弹窗保留点击遮罩关闭
    strict_modals = {"cameraModal", "annModal", "ruleModal", "dashPickerModal", "confirmModal"}
    for line in html.splitlines():
        if 'class="modal"' not in line:
            continue
        modal_id = line.split('id="')[1].split('"')[0]
        assert ("event.target===this" in line) != (modal_id in strict_modals), \
            f"弹窗 {modal_id} 的遮罩关闭行为不符"
    for token in ("uiConfirm", "uiPrompt", "wrapBusy", "lazyLoadImages", "installModalA11y"):
        assert token in core_js, f"core.js 缺少交互组件: {token}"
    assert "BUSY_ACTIONS" in js.text and "installModalA11y" in js.text, "入口应装配 busy 包装与弹窗可访问性"
    assert ".btn.busy" in css.text, "缺少按钮忙碌态样式"
    # 原生 confirm()/prompt() 不应再出现在业务模块（仅 core 的 DOM 缺失兜底允许）
    for name in module_names:
        if name == "core":
            continue
        mod_text = api_client.get(f"/static/modules/{name}.js").text
        assert "confirm(" not in mod_text.replace("uiConfirm(", ""), f"{name}.js 仍有原生 confirm"
        assert "window.prompt(" not in mod_text, f"{name}.js 仍有原生 prompt"
    # 移动端宽表不外泄：容器横向滚动 + 网格项 min-width:0
    assert "min-width:0" in css.text and "#camBody,#ruleBody" in css.text, "缺少移动端宽表约束样式"
    # 模块路由只接受单层固定文件名：不存在/非法名称必须 404
    assert api_client.get("/static/modules/nope.js").status_code == 404
    assert api_client.get("/static/modules/..%2Findex.html").status_code == 404
    # 响应式断点存在（移动端 767px 卡片式 + 中屏 1024px 两列）
    assert "@media (max-width: 767px)" in css.text, "缺少移动端断点"
    assert "@media (min-width: 768px) and (max-width: 1024px)" in css.text, "缺少中屏断点"


def test_onvif_device_info_and_discover_enrichment(api_client: Any) -> None:
    """已添加摄像头可带鉴权读设备信息；ONVIF 发现结果回填已缓存的设备信息。"""
    space = api_client.post("/api/spaces", json={"name": "客厅"}).json()
    cam = api_client.post("/api/cameras", json={
        "name": "电视柜",
        "space_id": space["id"],
        "source_type": "direct",
        "pull_url": "rtsp://admin:pwd@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
    }).json()
    r = api_client.post("/api/onvif/device-info", json={"camera_id": cam["id"]})
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert r.json()["info"]["manufacturer"] == "Demo"
    assert r.json()["info"]["fetched_at"]
    # 摄像头列表带 onvif_info 缓存，供列表页展示
    listed = api_client.get("/api/cameras").json()
    assert next(c for c in listed if c["id"] == cam["id"])["onvif_info"]["manufacturer"] == "Demo"
    # 发现结果里已添加设备回填设备信息
    d = api_client.post("/api/onvif/discover", json={"network": "192.168.50.0/24"}).json()
    dev = d["devices"][0]
    assert dev["already_added"] is True
    assert dev["camera_name"] == "电视柜"
    assert dev["manufacturer"] == "Demo" and dev["serial_number"] == "DEMO0001"
    # 不存在的摄像头返回 404
    assert api_client.post("/api/onvif/device-info", json={"camera_id": "ghost"}).status_code == 404


def test_onvif_device_info_authenticated_real_path(api_client: Any, monkeypatch: Any) -> None:
    """非 stub 路径：匿名 GetDeviceInformation 得 401，带凭据读取成功并回填发现列表。"""
    import httpx

    from camwatch.api.deps import get_state
    from camwatch import discovery as d

    get_state().stub = False
    services_xml = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>
<tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Service><tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
<tds:XAddr>http://192.168.50.154/onvif/device_service</tds:XAddr></tds:Service>
</tds:GetServicesResponse></s:Body></s:Envelope>"""
    info_xml = """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>
<tds:GetDeviceInformationResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Manufacturer>Dahua</tds:Manufacturer><tds:Model>IPC-HFW1234T</tds:Model>
<tds:SerialNumber>DS2A1B2C3D</tds:SerialNumber><tds:FirmwareVersion>V2.620</tds:FirmwareVersion>
</tds:GetDeviceInformationResponse></s:Body></s:Envelope>"""

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "GetServices" in body:
            return httpx.Response(200, text=services_xml)
        if "GetDeviceInformation" in body:
            if "UsernameToken" not in body:
                return httpx.Response(401, text="HTTP Unauthorized")
            return httpx.Response(200, text=info_xml)
        return httpx.Response(404, text="not found")

    real_client = httpx.Client
    monkeypatch.setattr(
        d.httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), trust_env=False),
    )
    space = api_client.post("/api/spaces", json={"name": "客厅"}).json()
    cam = api_client.post("/api/cameras", json={
        "name": "电视柜", "space_id": space["id"], "source_type": "direct",
        "pull_url": "rtsp://admin:p%40ss@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
    }).json()
    r = api_client.post("/api/onvif/device-info", json={"camera_id": cam["id"]})
    assert r.status_code == 200 and r.json()["ok"], r.text
    info = r.json()["info"]
    assert info["manufacturer"] == "Dahua" and info["model"] == "IPC-HFW1234T"
    assert info["serial_number"] == "DS2A1B2C3D" and info["firmware_version"] == "V2.620"
    assert info["xaddr"] == "http://192.168.50.154/onvif/device_service"
    dres = api_client.post("/api/onvif/discover", json={"network": "192.168.50.154"}).json()
    assert len(dres["devices"]) == 1
    dev = dres["devices"][0]
    assert dev["already_added"] is True
    # 匿名发现本身仍是 401 → 字段为空；回填来自已缓存的鉴权结果
    assert dev["manufacturer"] == "Dahua" and dev["serial_number"] == "DS2A1B2C3D"
