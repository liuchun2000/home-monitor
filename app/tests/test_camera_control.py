"""摄像头控制插件扩展点验收：多品牌并发加载、按品牌/型号匹配、REST API 与大华 ONVIF 驱动。

运行：
    cd app && .venv/bin/python -m pytest tests/test_camera_control.py -q
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")

from camwatch.api.deps import build_state, set_state
from camwatch.api.main import create_app
from camwatch.camera_control import (
    CameraControlContext,
    CameraControlRegistry,
    split_entry_name,
)
from camwatch.config import Settings


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


def _driver_source(
    brand: str, models: list[str], *, capability_home: bool = False,
    contract: str = "1.5", default_only: bool = False,
) -> str:
    return f'''
CALLS = []
class Driver:
    def describe(self):
        return {{
            "brand": {brand!r}, "aliases": ["大华", "Dahua"], "models": {models!r},
            "label": "Fake {brand}",
            "capabilities": {{"pan_tilt": True, "stop": True, "status": True,
                              "presets": True, "home": {capability_home!r}, "zoom": False}},
        }}
    def supports(self, ctx):
        from camwatch.camera_control import normalize_key
        b = normalize_key(ctx.manufacturer)
        m = normalize_key(ctx.model)
        names = {{normalize_key(x) for x in ({brand!r}, "大华", "Dahua")}}
        if not {default_only!r} and m and m in {{normalize_key(x) for x in {models!r}}}:
            return 100
        if b and b in names:
            return 30
        if not b and "/cam/realmonitor" in (ctx.pull_url or "").lower() and {brand!r} == "dahua":
            return 20
        return 0
    def status(self, ctx):
        return {{"ok": True, "x": 0.0, "y": 0.0}}
    def move(self, ctx, pan, tilt, *, duration_s=0.0):
        CALLS.append(("move", ctx.camera_id, pan, tilt, duration_s))
        return {{"ok": True, "pan": pan, "tilt": tilt}}
    def stop(self, ctx):
        CALLS.append(("stop", ctx.camera_id))
        return {{"ok": True}}
    def presets(self, ctx):
        return {{"presets": [{{"token": "1", "name": "门口"}}]}}
    def preset(self, ctx, token):
        CALLS.append(("preset", ctx.camera_id, token))
        return {{"ok": True, "token": token}}
    def home(self, ctx):
        CALLS.append(("home", ctx.camera_id))
        return {{"ok": True}}
def build_driver(settings=None):
    return Driver()
build_driver.camwatch_contract = {contract!r}
'''


@pytest.fixture()
def fake_drivers(monkeypatch: pytest.MonkeyPatch):
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-control-drivers-"))
    monkeypatch.syspath_prepend(str(tmp))
    importlib.invalidate_caches()
    created: list[str] = []

    def _add(pkg: str, entry_name: str, source: str) -> None:
        (tmp / f"{pkg}.py").write_text(source, encoding="utf-8")
        dist = tmp / f"{pkg}_dist.dist-info"
        dist.mkdir(exist_ok=True)
        (dist / "entry_points.txt").write_text(
            f"[camwatch.camera_control]\n{entry_name} = {pkg}:build_driver\n", encoding="utf-8"
        )
        created.append(pkg)
        importlib.invalidate_caches()

    yield _add, tmp
    for pkg in created:
        sys.modules.pop(pkg, None)
    shutil.rmtree(tmp, ignore_errors=True)


def test_builtin_dahua_default_registered() -> None:
    reg = CameraControlRegistry()
    reg.discover()
    assert "dahua.default" in reg.drivers
    assert reg.errors == {}
    ctx = CameraControlContext("c1", manufacturer="大华", model="DH-E6A-5M Pro")
    assert reg.resolve(ctx)[0].entry_name == "dahua.default"
    assert "dahua.default" in [p["label"] for p in reg.probe()]
    reg.close()


def test_split_entry_name_and_default_score() -> None:
    assert split_entry_name("dahua.default") == ("dahua", "default")
    assert split_entry_name("dahua.sd6a") == ("dahua", "sd6a")
    assert split_entry_name("dh_camera_control") == ("dh_camera_control", "default")
    assert split_entry_name("../evil") == ("", "")
    assert split_entry_name("Dahua.Default") == ("dahua", "default")


def test_multiple_brand_drivers_load_and_resolve_simultaneously(fake_drivers: Any) -> None:
    add, _ = fake_drivers
    add("fake_dahua", "dahua.default", _driver_source("dahua", ["DH-E6A-5M Pro"], default_only=True))
    add("fake_hik", "hikvision.default", _driver_source("hikvision", ["DS-2CD"], default_only=True))
    add("fake_sd", "dahua.sd6a", _driver_source("dahua", ["SD6A"], capability_home=True))

    reg = CameraControlRegistry()
    reg.discover()
    assert set(reg.drivers) == {"dahua.default", "dahua.sd6a", "hikvision.default"}
    assert reg.errors == {}

    dahua = CameraControlContext("c1", manufacturer="大华", model="DH-E6A-5M Pro")
    hik = CameraControlContext("c2", manufacturer="Hikvision", model="DS-2CD")
    sd = CameraControlContext("c3", manufacturer="Dahua", model="SD6A")
    assert reg.resolve(dahua)[0].entry_name == "dahua.default"
    assert reg.resolve(hik)[0].entry_name == "hikvision.default"
    assert reg.resolve(sd)[0].entry_name == "dahua.sd6a"
    assert reg.resolve(sd)[1] > reg.resolve(dahua)[1]
    reg.close()


def test_single_segment_entry_name_supported(fake_drivers: Any) -> None:
    add, _ = fake_drivers
    add("hk_camera_control", "hk_camera_control", _driver_source("hikvision", ["DS-2CD"]))
    reg = CameraControlRegistry()
    reg.discover()
    assert "hk_camera_control" in reg.drivers
    ctx = CameraControlContext("c1", manufacturer="Hikvision", model="DS-2CD")
    assert reg.resolve(ctx)[0].entry_name == "hk_camera_control"
    assert "dahua.default" in reg.drivers  # 包内默认驱动与外部单段名插件共存
    reg.close()


def test_incompatible_contract_and_allowlist_isolation(
    fake_drivers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    add, _ = fake_drivers
    add("fake_dahua", "dahua.default", _driver_source("dahua", ["DH-E6A-5M Pro"]))
    add("fake_bad", "bad.default", _driver_source("bad", ["X"], contract="2.0"))
    add("fake_hik", "hikvision.default", _driver_source("hikvision", ["DS-2CD"]))

    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "dahua.*,bad.default")
    reg = CameraControlRegistry()
    reg.discover()
    assert set(reg.drivers) == {"dahua.default"}
    assert "bad.default" in reg.errors and "契约不兼容" in reg.errors["bad.default"]
    assert "hikvision.default" in reg.errors and "ALLOWLIST" in reg.errors["hikvision.default"]
    probes = {p["label"]: p for p in reg.probe()}
    assert probes["bad.default"]["compatible"] is False
    assert probes["dahua.default"]["compatible"] is True
    reg.close()


def test_api_camera_control_endpoints(fake_drivers: Any) -> None:
    add, _ = fake_drivers
    add("fake_dahua", "dahua.default", _driver_source("dahua", ["DH-E6A-5M Pro"]))

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-control-api-"))
    state = build_state(_settings(tmp))
    set_state(state)
    try:
        from fastapi.testclient import TestClient
        from camwatch.models import Camera, OnvifDeviceInfo

        cam = Camera(
            id="cam1", space_id="s1", name="客厅",
            pull_url="rtsp://admin:secret@192.168.50.20:554/cam/realmonitor?channel=1&subtype=0",
            onvif_info=OnvifDeviceInfo(manufacturer="大华", model="DH-E6A-5M Pro"),
        )
        cam2 = Camera(
            id="cam2", space_id="s1", name="其它",
            pull_url="rtsp://admin:secret@192.168.50.21:554/Streaming/Channels/101",
            onvif_info=OnvifDeviceInfo(manufacturer="Hikvision", model="DS-2CD"),
        )
        state.db.save_camera(cam)
        state.db.save_camera(cam2)
        client = TestClient(create_app(state.settings, db=state.db))

        drivers = client.get("/api/camera-control/drivers").json()
        assert [d["name"] for d in drivers["drivers"]] == ["dahua.default"]

        info = client.get("/api/camera-control/cameras/cam1")
        assert info.status_code == 200
        body = info.json()
        assert body["available"] is True
        assert body["capabilities"]["pan_tilt"] is True
        assert body["status"]["ok"] is True
        assert client.get("/api/camera-control/cameras/cam2").json()["available"] is False

        assert client.post("/api/camera-control/cameras/cam1/move", json={"pan": 0.3, "tilt": -0.2, "duration_s": 0.5}).json()["ok"] is True
        assert client.post("/api/camera-control/cameras/cam1/stop").json()["ok"] is True
        assert client.post("/api/camera-control/cameras/cam1/presets", json={"action": "list"}).json()["presets"][0]["token"] == "1"
        assert client.post("/api/camera-control/cameras/cam1/presets", json={"action": "goto", "token": "1"}).json()["token"] == "1"
        assert client.post("/api/camera-control/cameras/cam1/home").status_code == 501
        assert client.post("/api/camera-control/cameras/cam1/move", json={"pan": 1.5, "tilt": 0}).status_code == 422
        assert client.post("/api/camera-control/cameras/missing/stop").status_code == 404
        assert client.post("/api/camera-control/cameras/cam2/stop").status_code == 501
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_auto_device_info_on_camera_create_enables_model_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """新增摄像头后自动获取 ONVIF 设备信息入库，打开实时监控即可精确匹配型号。"""
    from types import SimpleNamespace
    from camwatch import discovery
    from camwatch.api.routes import cameras as cam_routes

    class SyncThread:
        def __init__(self, target: Any, **kw: Any) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    monkeypatch.setattr(cam_routes, "threading", SimpleNamespace(Thread=SyncThread))
    monkeypatch.setattr(
        discovery, "get_device_info",
        lambda xaddr, u, p, *, timeout_s=5.0: {
            "manufacturer": "大华", "model": "DH-E6A-5M Pro",
            "serial_number": "SN001", "firmware_version": "1.0", "hardware_id": "HW",
        },
    )
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-auto-info-"))
    state = build_state(_settings(tmp))
    set_state(state)
    try:
        from fastapi.testclient import TestClient

        client = TestClient(create_app(state.settings, db=state.db))
        space_id = client.post("/api/spaces", json={"name": "客厅"}).json()["id"]
        r = client.post("/api/cameras", json={
            "space_id": space_id, "name": "客厅",
            "pull_url": "rtsp://admin:secret@192.168.50.20:554/cam/realmonitor?channel=1&subtype=0",
        })
        assert r.status_code == 200, r.text
        cid = r.json()["id"]
        info = state.db.get_camera(cid).onvif_info
        assert info is not None and info.model == "DH-E6A-5M Pro"
        ctrl = client.get(f"/api/camera-control/cameras/{cid}").json()
        assert ctrl["available"] is True
        assert ctrl["driver"]["name"] == "dahua.default"
        assert ctrl["score"] == 100
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_open_live_detects_brand_and_caches_device_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """未缓存设备信息时，打开实时监控自动探测品牌/型号并入库、开放操作。"""
    from camwatch import discovery
    from camwatch.models import Camera

    monkeypatch.setattr(
        discovery, "get_device_info",
        lambda xaddr, u, p, *, timeout_s=5.0: {
            "manufacturer": "大华", "model": "DH-E6A-5M Pro",
            "serial_number": "SN002", "firmware_version": "1.0", "hardware_id": "HW",
        },
    )
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-live-detect-"))
    state = build_state(_settings(tmp))
    set_state(state)
    try:
        from fastapi.testclient import TestClient

        cam = Camera(
            id="cam1", space_id="s1", name="客厅",
            pull_url="rtsp://admin:secret@192.168.50.20:554/cam/realmonitor?channel=1&subtype=0",
        )
        state.db.save_camera(cam)
        client = TestClient(create_app(state.settings, db=state.db))
        info = client.get("/api/camera-control/cameras/cam1").json()
        assert info["available"] is True
        assert info["driver"]["name"] == "dahua.default"
        assert info["score"] == 100
        assert info["capabilities"]["pan_tilt"] is True
        assert state.db.get_camera("cam1").onvif_info.model == "DH-E6A-5M Pro"
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_check_reports_camera_control_drivers(fake_drivers: Any) -> None:
    add, _ = fake_drivers
    add("fake_dahua", "dahua.default", _driver_source("dahua", ["DH-E6A-5M Pro"]))
    from camwatch.cli import _check_camera_control

    lines: list[str] = []
    assert _check_camera_control(lines) is True
    assert any("dahua.default" in line and "契约 1.5" in line for line in lines)


def test_dahua_onvif_ptz_driver_soap_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证大华默认驱动真实 SOAP 流程：问路、ContinuousMove、Stop、状态与预置点。"""
    from camwatch.camera_control import dh_camera_control as mod

    requests: list[tuple[str, str]] = []

    def fake_post_soap(client: Any, url: str, xml: str, timeout: float) -> tuple[int, str]:
        requests.append((url, xml))
        if "GetServices" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
                '<tds:Service><tds:Namespace>http://www.onvif.org/ver20/ptz/wsdl</tds:Namespace>'
                "<tds:XAddr>http://192.168.50.20/onvif/ptz_service</tds:XAddr></tds:Service>"
                "</tds:GetServicesResponse></s:Body></s:Envelope>"
            )
        if "GetConfigurations" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetConfigurationsResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                '<tptz:PTZConfiguration token="PTZ000"/></tptz:GetConfigurationsResponse></s:Body></s:Envelope>'
            )
        if "GetStatus" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetStatusResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"><tptz:PTZStatus>'
                '<tt:Position xmlns:tt="http://www.onvif.org/ver10/schema">'
                '<tt:PanTilt x="0.12" y="-0.05" space="http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace"/>'
                "</tt:Position></tptz:PTZStatus></tptz:GetStatusResponse></s:Body></s:Envelope>"
            )
        if "GetPresets" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetPresetsResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                '<tptz:Preset token="1"><tt:Name xmlns:tt="http://www.onvif.org/ver10/schema">门口</tt:Name></tptz:Preset>'
                "</tptz:GetPresetsResponse></s:Body></s:Envelope>"
            )
        return 200, "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\"><s:Body/></s:Envelope>"

    monkeypatch.setattr(mod, "post_soap", fake_post_soap)
    monkeypatch.setenv("CAMWATCH_PLUGIN_DAHUA_INVERT_X", "1")
    from camwatch.models import Camera, OnvifDeviceInfo

    driver = mod.DahuaOnvifPtzDriver()
    ctx = CameraControlContext.from_camera(Camera(
        id="cam1", space_id="s1", name="客厅",
        pull_url="rtsp://admin:secret@192.168.50.20:554/cam/realmonitor?channel=1&subtype=0",
        onvif_info=OnvifDeviceInfo(manufacturer="大华", model="DH-E6A-5M Pro"),
    ))
    assert driver.supports(ctx) == 100
    assert driver.move(ctx, 0.4, 0.2)["action"] == "continuous"
    assert driver.stop(ctx)["ok"] is True
    assert driver.status(ctx) == {
        "ok": True, "x": 0.12, "y": -0.05,
        "space": "http://www.onvif.org/ver10/tptz/PanTiltSpaces/PositionGenericSpace",
    }
    assert driver.presets(ctx)["presets"] == [{"token": "1", "name": "门口"}]
    assert driver.preset(ctx, "1")["token"] == "1"
    assert driver.move(ctx, 0.4, 0.2, duration_s=0.5)["action"] == "relative"
    assert all("secret" not in xml for _, xml in requests)
    continuous = next(xml for _, xml in requests if "ContinuousMove" in xml)
    # invert_x=1 时 pan 取反，速度按 speed(0.25) 缩放
    assert 'x="-0.1000" y="0.0500"' in continuous
    relative = next(xml for _, xml in requests if "RelativeMove" in xml)
    assert 'x="-0.1000" y="0.0500"' in relative
    driver.close()


def test_dahua_ptz_soap_fault_exposes_reason_and_token_variants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 200 的业务 Fault 透出真实原因，且兼容子元素 token 返回。"""
    from camwatch.camera_control import dh_camera_control as mod
    from camwatch.models import Camera, OnvifDeviceInfo

    ctx = CameraControlContext.from_camera(Camera(
        id="cam1", space_id="s1", name="客厅",
        pull_url="rtsp://admin:secret@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
        onvif_info=OnvifDeviceInfo(manufacturer="Dahua", model="DH-E6A-5M PRO"),
    ))
    requests: list[str] = []
    status_calls = [0]

    def fake_post_soap(client: Any, url: str, xml: str, timeout: float) -> tuple[int, str]:
        requests.append(xml)
        if "GetStatus" in xml:
            status_calls[0] += 1
            if status_calls[0] > 1:
                return 401, "HTTP Unauthorized"
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetStatusResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"/>'
                "</s:Body></s:Envelope>"
            )
        if "GetServices" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
                '<tds:Service><tds:Namespace>http://www.onvif.org/ver20/ptz/wsdl</tds:Namespace>'
                "<tds:XAddr>http://192.168.50.154/onvif/ptz_service</tds:XAddr></tds:Service>"
                "</tds:GetServicesResponse></s:Body></s:Envelope>"
            )
        if "GetConfigurations" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetConfigurationsResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                "<tptz:PTZConfiguration><token>Profile_1</token></tptz:PTZConfiguration>"
                "</tptz:GetConfigurationsResponse></s:Body></s:Envelope>"
            )
        return 200, (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
            '<s:Fault><s:Code><s:Value>s:Sender</s:Value>'
            "<s:Subcode><s:Value>ter:InvalidArgVal</s:Value></s:Subcode></s:Code>"
            "<s:Reason><s:Text>Invalid profile token</s:Text></s:Reason></s:Fault>"
            "</s:Body></s:Envelope>"
        )

    monkeypatch.setattr(mod, "post_soap", fake_post_soap)
    driver = mod.DahuaOnvifPtzDriver()
    with pytest.raises(RuntimeError, match="Invalid profile token") as exc:
        driver.move(ctx, 0.2, 0)
    assert "ter:InvalidArgVal" in str(exc.value)
    assert "鉴权失败" not in str(exc.value)
    continuous = next(xml for xml in requests if "ContinuousMove" in xml)
    assert "<tptz:ProfileToken>Profile_1</tptz:ProfileToken>" in continuous
    with pytest.raises(PermissionError, match="鉴权失败"):
        driver.status(ctx)
    driver.close()


def test_dahua_ptz_uses_media_profile_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """PTZ 请求使用 media profile token，跳过只存在于 GetConfigurations 的 PTZConfiguration token。"""
    from camwatch.camera_control import dh_camera_control as mod
    from camwatch.models import Camera, OnvifDeviceInfo

    ctx = CameraControlContext.from_camera(Camera(
        id="cam1", space_id="s1", name="电视柜",
        pull_url="rtsp://admin:secret@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
        onvif_info=OnvifDeviceInfo(manufacturer="Dahua", model="DH-E6A-5M PRO"),
    ))
    requests: list[tuple[str, str]] = []

    def fake_post_soap(client: Any, url: str, xml: str, timeout: float) -> tuple[int, str]:
        requests.append((url, xml))
        if "GetServices" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
                '<tds:Service><tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>'
                "<tds:XAddr>http://192.168.50.154/onvif/media_service</tds:XAddr></tds:Service>"
                '<tds:Service><tds:Namespace>http://www.onvif.org/ver20/ptz/wsdl</tds:Namespace>'
                "<tds:XAddr>http://192.168.50.154/onvif/ptz_service</tds:XAddr></tds:Service>"
                "</tds:GetServicesResponse></s:Body></s:Envelope>"
            )
        if "GetProfiles" in xml:
            assert url == "http://192.168.50.154/onvif/media_service"
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<trt:GetProfilesResponse xmlns:trt="http://www.onvif.org/ver10/media/wsdl">'
                '<trt:Profiles token="Profile_1"><tt:Name xmlns:tt="http://www.onvif.org/ver10/schema">main</tt:Name>'
                "</trt:Profiles></trt:GetProfilesResponse></s:Body></s:Envelope>"
            )
        if "GetConfigurations" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetConfigurationsResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl">'
                '<tptz:PTZConfiguration token="PTZ000"/></tptz:GetConfigurationsResponse></s:Body></s:Envelope>'
            )
        if "GetStatus" in xml and "PTZ000" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<s:Fault><s:Code><s:Value>s:Sender</s:Value>'
                "<s:Subcode><s:Value>ter:InvalidArgVal</s:Value></s:Subcode></s:Code>"
                "<s:Reason><s:Text>Profile token does not exist</s:Text></s:Reason></s:Fault>"
                "</s:Body></s:Envelope>"
            )
        if "GetStatus" in xml:
            return 200, (
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<tptz:GetStatusResponse xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"><tptz:PTZStatus/></tptz:GetStatusResponse>'
                "</s:Body></s:Envelope>"
            )
        return 200, '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body/></s:Envelope>'

    monkeypatch.setattr(mod, "post_soap", fake_post_soap)
    driver = mod.DahuaOnvifPtzDriver()
    assert driver.move(ctx, 0.2, 0)["action"] == "continuous"
    assert driver.stop(ctx)["ok"] is True
    assert driver.presets(ctx) == {"presets": []}
    continuous = next(xml for _, xml in requests if "ContinuousMove" in xml)
    stop = next(xml for _, xml in requests if "<tptz:Stop" in xml)
    presets = next(xml for _, xml in requests if "GetPresets" in xml)
    assert "<tptz:ProfileToken>Profile_1</tptz:ProfileToken>" in continuous
    assert "<tptz:ProfileToken>Profile_1</tptz:ProfileToken>" in stop
    assert "<tptz:ProfileToken>Profile_1</tptz:ProfileToken>" in presets
    assert all("secret" not in xml for _, xml in requests)
    driver.close()
