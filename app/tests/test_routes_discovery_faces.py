"""ONVIF 发现/设备信息/流地址与家人库管理路由验收（routes/discovery、routes/faces）。

覆盖演示模式与真实模式分支：
  - discovery：stub 发现结果与已添加设备回填、端口解析、非法网段 400、发现异常 400、
    设备信息 404/鉴权失败/多候选地址回退/全部失败/缓存回填、流地址各异常分类；
  - faces：演示模式 400、未启用/装配失败/仅实现识别（501）前置校验、家人库列表与照片读取、
    目录穿越/非法文件名校验、批量录入上限/总大小/base64 非法/解码失败/无脸/单张异常、
    局部成功与全失败文案、重载/改名/删除与失败处理。
"""
from __future__ import annotations

import base64
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.routes import discovery as disc  # noqa: E402
from camwatch.api.routes import faces as faces_mod  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.models import Camera, OnvifDeviceInfo, Space  # noqa: E402


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "routes.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        clips_enabled=False,
        face_enabled=False,
        pose_enabled=False,
        mqtt_enabled=False,
        auto_start=False,
        stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.fixture()
def ctx(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-routes2-"))
    settings = _settings(tmp)
    state = build_state(settings)
    state.db.save_space(Space(id="s1", name="默认空间"))
    set_state(state)
    client = TestClient(create_app(settings))
    try:
        yield client, state, settings, tmp
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


def _camera(cam_id: str = "cam1", pull_url: str = "rtsp://u:p@192.168.1.10:554/stream", **kw: Any) -> Camera:
    return Camera(id=cam_id, name=kw.pop("name", cam_id), space_id=kw.pop("space_id", "s1"), pull_url=pull_url, **kw)


def _png_b64() -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 128, 255)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


# --------------------------------------------------------------------------- discovery
def test_parse_ports_and_existing_cameras(ctx: Any) -> None:
    _client, state, _settings_, _tmp = ctx
    assert disc._parse_ports("80,abc,70000,-1, 8080,,443") == [80, 8080, 443]
    assert disc._parse_ports("") == list(disc.ONVIF_DEFAULT_PORTS)
    assert disc._parse_ports(" , bad ") == list(disc.ONVIF_DEFAULT_PORTS)

    state.db.save_camera(_camera("a", "rtsp://u:p@10.0.0.1:554/s"))
    state.db.save_camera(_camera("b", "weird 10.0.0.5 here"))
    state.db.save_camera(_camera("c", "   "))
    by_ip = disc._existing_cameras_by_ip(state)
    assert by_ip["10.0.0.1"].id == "a"
    assert by_ip["10.0.0.5"].id == "b"
    assert "c" not in {c.id for c in by_ip.values()}


def test_existing_cameras_by_ip_parse_error_fallback(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _client, state, _settings_, _tmp = ctx
    state.db.save_camera(_camera("a", "rtsp://10.0.0.9:554/s"))
    import urllib.parse

    monkeypatch.setattr(urllib.parse, "urlparse", lambda u: (_ for _ in ()).throw(ValueError("boom")))
    by_ip = disc._existing_cameras_by_ip(state)
    assert by_ip["10.0.0.9"].id == "a"


def test_enrich_existing_device_variants() -> None:
    device: dict[str, Any] = {"ip": "1.2.3.4"}
    disc._enrich_existing_device(device, None)
    assert device == {"ip": "1.2.3.4", "already_added": False}

    cam = _camera("c1")
    cam.onvif_info = None
    device = {"ip": "1.2.3.4"}
    disc._enrich_existing_device(device, cam)
    assert device == {"ip": "1.2.3.4", "already_added": True, "camera_name": "c1"}

    cam.onvif_info = OnvifDeviceInfo(
        manufacturer="M", model="X", serial_number="S", firmware_version="F",
        xaddr="http://1.2.3.4/onvif", fetched_at="2026-12-14T10:00:00+08:00",
    )
    device = {"ip": "1.2.3.4"}
    disc._enrich_existing_device(device, cam)
    assert device["manufacturer"] == "M"
    assert device["device_info_xaddr"] == "http://1.2.3.4/onvif"
    assert device["device_info_fetched_at"] == "2026-12-14T10:00:00+08:00"
    assert "hardware_id" not in device  # 空值不回填


def test_discover_stub_enriches_added_camera(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    cam = _camera("demo", "rtsp://admin:pw@192.168.50.154:554/cam")
    cam.onvif_info = OnvifDeviceInfo(
        manufacturer="Acme", model="IPC-9", xaddr="http://192.168.50.154/onvif/device_service",
        fetched_at="2026-12-14T10:00:00+08:00",
    )
    state.db.save_camera(cam)
    resp = client.post("/api/onvif/discover", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["stub"] is True
    dev = data["devices"][0]
    assert dev["already_added"] is True
    assert dev["camera_name"] == "demo"
    assert dev["manufacturer"] == "Acme"
    assert dev["model"] == "IPC-9"


def test_discover_real_mode_validation_and_success(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, settings, _tmp = ctx
    state.stub = False
    settings.onvif_network = ""
    resp = client.post("/api/onvif/discover", json={"network": "  "})
    assert resp.status_code == 400
    assert "网段" in resp.json()["detail"]

    def boom(*a: Any, **k: Any) -> Any:
        raise ValueError("非法网段")

    monkeypatch.setattr(disc, "onvif_discover", boom)
    resp = client.post("/api/onvif/discover", json={"network": "192.168.1.0/24"})
    assert resp.status_code == 400

    calls: dict[str, Any] = {}

    class FakeResult:
        def to_dict(self) -> dict[str, Any]:
            return {"devices": [{"ip": "10.9.9.9", "port": 80}], "scanned": 1, "elapsed_s": 0.1}

    def fake_discover(network: str, **kwargs: Any) -> FakeResult:
        calls["network"] = network
        calls.update(kwargs)
        return FakeResult()

    monkeypatch.setattr(disc, "onvif_discover", fake_discover)
    state.db.save_camera(_camera("n", "rtsp://u:p@10.9.9.9:554/s"))
    resp = client.post(
        "/api/onvif/discover",
        json={"network": "10.9.9.0/24", "ports": [80, 8080], "timeout_s": 0.01, "concurrency": 0},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["devices"][0]["already_added"] is True
    assert calls["network"] == "10.9.9.0/24"
    assert calls["ports"] == [80, 8080]
    assert calls["timeout_s"] == pytest.approx(0.2)  # 下限钳制
    assert calls["concurrency"] == 1
    assert calls["max_hosts"] == settings.onvif_max_hosts

    # 不传 ports/timeout/concurrency 时取 settings 默认
    calls.clear()
    resp = client.post("/api/onvif/discover", json={"network": "10.9.9.0/24"})
    assert resp.status_code == 200
    assert calls["ports"] == disc._parse_ports(settings.onvif_ports)
    assert calls["timeout_s"] == pytest.approx(max(0.2, settings.onvif_timeout_s))
    assert calls["concurrency"] == max(1, settings.onvif_concurrency)


def test_device_info_route_stub_and_missing(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    assert client.post("/api/onvif/device-info", json={"camera_id": "nope"}).status_code == 404

    cam = _camera("demo", "rtsp://admin:pw@192.168.50.154:554/cam")
    state.db.save_camera(cam)
    resp = client.post("/api/onvif/device-info", json={"camera_id": "demo"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["info"]["manufacturer"] == "Demo"
    assert data["xaddr"].endswith("/onvif/device_service")
    saved = state.db.get_camera("demo")
    assert saved is not None and saved.onvif_info is not None


def test_device_info_route_real_branches(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, settings, _tmp = ctx
    state.stub = False
    cam = _camera("c1", "rtsp://admin:pw@192.168.1.10:554/stream")
    cam.onvif_info = OnvifDeviceInfo(manufacturer="Cached", xaddr="http://old/onvif", fetched_at="t0")
    state.db.save_camera(cam)

    # 1) pull_url 无法解析 → 返回缓存信息
    monkeypatch.setattr(disc, "onvif_targets_from_pull_url", lambda url: (_ for _ in ()).throw(ValueError("无法解析拉流地址")))
    resp = client.post("/api/onvif/device-info", json={"camera_id": "c1"})
    assert resp.json()["ok"] is False
    assert resp.json()["info"]["manufacturer"] == "Cached"
    assert "无法解析" in resp.json()["message"]

    # 2) 鉴权失败直接返回
    monkeypatch.setattr(disc, "onvif_targets_from_pull_url", lambda url: (["http://a/onvif", "http://b/onvif"], "u", "p"))

    def perm(*a: Any, **k: Any) -> dict[str, Any]:
        raise PermissionError("凭据错误")

    monkeypatch.setattr(disc, "onvif_get_device_info", perm)
    resp = client.post("/api/onvif/device-info", json={"camera_id": "c1"})
    assert resp.json() == {"ok": False, "info": {"manufacturer": "Cached", "model": "", "serial_number": "", "firmware_version": "", "hardware_id": "", "xaddr": "http://old/onvif", "fetched_at": "t0"}, "message": "凭据错误", "xaddr": "http://a/onvif"}

    # 3) 第一个候选地址连接失败，第二个成功并写回
    seen_timeouts: list[float] = []

    def flaky(xaddr: str, username: str, password: str, timeout_s: float = 0.0) -> dict[str, Any]:
        seen_timeouts.append(timeout_s)
        if xaddr.endswith("/a/onvif"):
            raise RuntimeError("连接超时")
        return {"manufacturer": "Acme", "model": "X1", "serial_number": "S1",
                "firmware_version": "1.2", "hardware_id": "H1"}

    monkeypatch.setattr(disc, "onvif_get_device_info", flaky)
    resp = client.post("/api/onvif/device-info", json={"camera_id": "c1", "timeout_s": 2.5})
    data = resp.json()
    assert data["ok"] is True
    assert data["xaddr"] == "http://b/onvif"
    assert data["info"]["manufacturer"] == "Acme"
    assert data["info"]["fetched_at"]
    assert seen_timeouts == [2.5, 2.5]
    saved = state.db.get_camera("c1")
    assert saved is not None and saved.onvif_info is not None and saved.onvif_info.model == "X1"

    # 4) 全部候选失败 → 返回最后异常与首个地址
    def all_bad(*a: Any, **k: Any) -> dict[str, Any]:
        raise ValueError("最后一次失败")

    monkeypatch.setattr(disc, "onvif_get_device_info", all_bad)
    resp = client.post("/api/onvif/device-info", json={"camera_id": "c1"})
    data = resp.json()
    assert data["ok"] is False
    assert data["xaddr"] == "http://a/onvif"
    assert data["message"] == "最后一次失败"

    # 5) 未传 timeout_s 时用 max(3.0, settings.onvif_timeout_s)
    defaults: list[float] = []
    monkeypatch.setattr(
        disc,
        "onvif_get_device_info",
        lambda xaddr, u, p, timeout_s=0.0: (defaults.append(timeout_s), {
            "manufacturer": "M", "model": "M", "serial_number": "", "firmware_version": "", "hardware_id": "",
        })[1],
    )
    resp = client.post("/api/onvif/device-info", json={"camera_id": "c1"})
    assert resp.json()["ok"] is True
    assert defaults and defaults[0] == pytest.approx(max(3.0, settings.onvif_timeout_s))


def test_stream_uri_route_stub_and_real(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, settings, _tmp = ctx
    resp = client.post("/api/onvif/stream-uri", json={"device": {"xaddr": "http://x"}, "username": "u", "password": "p"})
    data = resp.json()
    assert data["ok"] is True and len(data["streams"]) == 2

    state.stub = False
    seen: dict[str, Any] = {}

    class FakeStream:
        def __init__(self, token: str) -> None:
            self.token = token

        def to_dict(self) -> dict[str, Any]:
            return {"profile_token": self.token, "rtsp_url": f"rtsp://{self.token}"}

    def fake_uris(device: Any, username: str, password: str, timeout_s: float = 0.0) -> list[FakeStream]:
        seen.update(device=device, username=username, password=password, timeout_s=timeout_s)
        return [FakeStream("p1"), FakeStream("p2")]

    monkeypatch.setattr(disc, "onvif_get_stream_uris", fake_uris)
    resp = client.post(
        "/api/onvif/stream-uri",
        json={"device": {"xaddr": "http://x"}, "username": "u", "password": "p", "timeout_s": 1.5},
    )
    data = resp.json()
    assert data["ok"] is True
    assert [s["profile_token"] for s in data["streams"]] == ["p1", "p2"]
    assert "2" in data["message"]
    assert seen["timeout_s"] == 1.5 and seen["username"] == "u"

    for exc, expected in (
        (PermissionError("认证失败"), "认证失败"),
        (ValueError("设备不支持"), "设备不支持"),
        (RuntimeError("连接失败"), "连接失败"),
        (Exception("未知炸了"), "获取流地址失败: 未知炸了"),
    ):
        monkeypatch.setattr(disc, "onvif_get_stream_uris", lambda *a, _e=exc, **k: (_ for _ in ()).throw(_e))
        resp = client.post("/api/onvif/stream-uri", json={"device": {}, "username": "u", "password": "p"})
        data = resp.json()
        assert data["ok"] is False
        assert expected in data["message"]

    # 未传 timeout_s 时默认 max(3.0, settings.onvif_timeout_s)
    seen.clear()
    monkeypatch.setattr(disc, "onvif_get_stream_uris", lambda *a, **k: (seen.update(timeout_s=k.get("timeout_s")), [])[1])
    resp = client.post("/api/onvif/stream-uri", json={"device": {}, "username": "u", "password": "p"})
    assert resp.json()["ok"] is True
    assert seen["timeout_s"] == pytest.approx(max(3.0, settings.onvif_timeout_s))


# --------------------------------------------------------------------------- faces
class _FakeFace:
    """可控的家人库替身（5 个 FaceLibrary 方法全部可调用）。"""

    def __init__(self, **behaviors: Any) -> None:
        self.people: dict[str, int] = behaviors.pop("people", {"张三": 2})
        self.add_result: Any = behaviors.pop("add_result", True)
        self.add_error: Exception | None = behaviors.pop("add_error", None)
        self.list_error: Exception | None = behaviors.pop("list_error", None)
        self.reload_error: Exception | None = behaviors.pop("reload_error", None)
        self.reload_count: dict[str, int] = behaviors.pop("reload_count", {"张三": 1})
        self.rename_error: Exception | None = behaviors.pop("rename_error", None)
        self.delete_error: Exception | None = behaviors.pop("delete_error", None)
        self.added: list[tuple[str, Any]] = []
        self.renamed: list[tuple[str, str]] = []
        self.deleted: list[str] = []

    def list_people(self) -> dict[str, int]:
        if self.list_error is not None:
            raise self.list_error
        return self.people

    def add_person(self, name: str, img: Any) -> bool:
        self.added.append((name, img))
        if self.add_error is not None:
            raise self.add_error
        return self.add_result

    def reload_gallery(self) -> dict[str, int]:
        if self.reload_error is not None:
            raise self.reload_error
        return self.reload_count

    def rename_person(self, old: str, new: str) -> dict[str, int]:
        if self.rename_error is not None:
            raise self.rename_error
        self.renamed.append((old, new))
        return {new: 2}

    def delete_person(self, name: str) -> dict[str, int]:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(name)
        return {}


def test_faces_stub_and_validation_errors(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    assert client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()}).status_code == 400
    assert "演示模式" in client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()}).json()["detail"]
    assert client.post("/api/faces/reload").status_code == 400
    assert client.put("/api/faces/rename", json={"old_name": "a", "new_name": "b"}).status_code == 400
    assert client.delete("/api/faces/person/张三").status_code == 400
    data = client.get("/api/faces").json()
    assert data["enabled"] is True
    assert data["library_capable"] is False
    assert data["model_ready"] is False

    # 真实模式：未启用人脸 / 装配失败 / 仅实现识别
    state.stub = False
    state.face = None
    state.component_errors["face"] = "insightface 未安装"
    resp = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert resp.status_code == 400 and "insightface 未安装" in resp.json()["detail"]
    listing = client.get("/api/faces").json()
    assert listing["fallback"] is True
    assert "insightface 未安装" in listing["message"]

    state.component_errors.clear()
    resp = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert resp.status_code == 400 and "CAMWATCH_FACE_ENABLED=0" in resp.json()["detail"]
    listing = client.get("/api/faces").json()
    assert listing["fallback"] is True and listing["error"] == ""

    class RecognizerOnly:
        def recognize(self, frame: Any) -> Any:
            return []

    state.face = RecognizerOnly()
    resp = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert resp.status_code == 501
    assert "FaceLibrary" in resp.json()["detail"]
    listing = client.get("/api/faces").json()
    assert listing["enabled"] is True and listing["library_capable"] is False
    assert listing["backend"] == "RecognizerOnly"


def test_faces_list_and_photos(ctx: Any) -> None:
    client, state, settings, _tmp = ctx
    state.stub = False
    face_dir = Path(settings.face_dir)
    (face_dir / "张三").mkdir(parents=True)
    (face_dir / "张三" / "a.jpg").write_bytes(b"jpg")
    (face_dir / "张三" / "note.txt").write_bytes(b"txt")
    (face_dir / "空目录").mkdir()

    lib = _FakeFace(people={"张三": 2})
    state.face = lib
    data = client.get("/api/faces").json()
    assert data["library_capable"] is True
    assert data["people"] == {"张三": 2}
    assert [p["file"] for p in data["photos"]["张三"]] == ["a.jpg"]
    assert data["photos"]["张三"][0]["ts"]

    # list_people 异常 → 退回目录统计
    lib.list_error = RuntimeError("模型坏了")
    data = client.get("/api/faces").json()
    assert data["people"] == {"张三": 1}

    assert faces_mod.list_face_photos(str(face_dir / "missing")) == {}
    assert faces_mod.list_face_photos(str(face_dir))["张三"][0]["file"] == "a.jpg"


def test_face_photo_download_and_path_guard(ctx: Any) -> None:
    client, state, settings, _tmp = ctx
    state.stub = False
    face_dir = Path(settings.face_dir)
    (face_dir / "张三").mkdir(parents=True)
    photo = face_dir / "张三" / "a.jpg"
    photo.write_bytes(b"jpeg-bytes")

    resp = client.get("/api/faces/photo/张三/a.jpg")
    assert resp.status_code == 200
    assert resp.content == b"jpeg-bytes"
    assert resp.headers["content-type"] == "image/jpeg"

    assert client.get("/api/faces/photo/张三/missing.jpg").status_code == 404
    assert client.get("/api/faces/photo/张三/b.txt").status_code == 400
    assert client.get("/api/faces/photo/..%2Fetc/passwd.jpg").status_code in (400, 404)

    for name in ("", "..", "a/b", "a\\b"):
        with pytest.raises(HTTPException) as exc:
            faces_mod._face_photo_path(str(face_dir), name, "a.jpg")
        assert exc.value.status_code == 400
    for filename in ("", "..", "a/b", "a.txt"):
        with pytest.raises(HTTPException) as exc:
            faces_mod._face_photo_path(str(face_dir), "张三", filename)
        assert exc.value.status_code == 400


def test_faces_add_batch_and_failures(ctx: Any) -> None:
    client, state, _settings_, _tmp = ctx
    state.stub = False
    lib = _FakeFace(people={"张三": 1})
    state.face = lib

    assert client.post("/api/faces", json={"name": "张三"}).status_code == 400
    distinct = [base64.b64encode(f"img-{i}".encode()).decode() for i in range(11)]
    too_many = client.post("/api/faces", json={"name": "张三", "images_b64": distinct})
    assert too_many.status_code == 400 and "最多上传" in too_many.json()["detail"]
    too_big = client.post("/api/faces", json={"name": "张三", "images_b64": ["A" * 12_000_001]})
    assert too_big.status_code == 400 and "总大小超限" in too_big.json()["detail"]

    # 单张各种失败原因（全部失败时返回第一条）
    bad_b64 = client.post("/api/faces", json={"name": "张三", "image_b64": "a"})
    assert bad_b64.status_code == 400 and "base64" in bad_b64.json()["detail"]
    not_image = client.post("/api/faces", json={"name": "张三", "image_b64": base64.b64encode(b"123").decode()})
    assert not_image.status_code == 400 and "不是有效图片" in not_image.json()["detail"]

    lib.add_result = False
    no_face = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert no_face.status_code == 400 and "人脸" in no_face.json()["detail"]

    lib.add_result = True
    lib.add_error = ValueError("图片太模糊")
    val_err = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert val_err.status_code == 400 and "图片太模糊" in val_err.json()["detail"]

    lib.add_error = RuntimeError("磁盘满")
    rt_err = client.post("/api/faces", json={"name": "张三", "image_b64": _png_b64()})
    assert rt_err.status_code == 400 and "录入失败: 磁盘满" in rt_err.json()["detail"]

    # 多张全部失败 → 汇总文案
    lib.add_error = None
    lib.add_result = False
    both_bad = client.post(
        "/api/faces",
        json={"name": "张三", "images_b64": [base64.b64encode(b"123").decode(), _png_b64()]},
    )
    assert both_bad.status_code == 400
    assert both_bad.json()["detail"].startswith("全部 2 张录入失败：")

    # 局部成功：去重、单张失败不影响其余
    lib.add_result = True
    lib.added.clear()
    png = _png_b64()
    ok = client.post(
        "/api/faces",
        json={
            "name": "张三",
            "image_b64": png,
            "images_b64": [png, base64.b64encode(b"not-image").decode()],
        },
    )
    assert ok.status_code == 200
    data = ok.json()
    assert data["ok"] is True
    assert data["added"] == 1
    assert data["total"] == 2  # image_b64 与 images_b64 重复项去重
    assert len(data["failed"]) == 1 and data["failed"][0]["index"] == 1
    assert data["people"] == {"张三": 1}
    assert len(lib.added) == 1

    # data URL 前缀兼容
    ok2 = client.post(
        "/api/faces", json={"name": "张三", "image_b64": f"data:image/png;base64,{png}"}
    )
    assert ok2.status_code == 200 and ok2.json()["added"] == 1
    assert len(lib.added) == 2


def test_faces_reload_rename_delete_and_delete_photo(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, settings, _tmp = ctx
    state.stub = False
    lib = _FakeFace()
    state.face = lib

    data = client.post("/api/faces/reload").json()
    assert data == {"ok": True, "people": {"张三": 1}}

    data = client.put("/api/faces/rename", json={"old_name": "张三", "new_name": "李四"}).json()
    assert data["ok"] is True and data["people"] == {"李四": 2}
    assert lib.renamed == [("张三", "李四")]
    lib.rename_error = ValueError("新姓名已存在")
    resp = client.put("/api/faces/rename", json={"old_name": "a", "new_name": "b"})
    assert resp.status_code == 400 and "已存在" in resp.json()["detail"]

    data = client.delete("/api/faces/person/张三").json()
    assert data["ok"] is True and data["deleted"] == 2 and data["people"] == {}
    assert lib.deleted == ["张三"]
    lib.delete_error = ValueError("姓名非法")
    resp = client.delete("/api/faces/person/张三")
    assert resp.status_code == 400

    # 删除照片：成功重建索引 / 重建失败降级目录统计
    face_dir = Path(settings.face_dir)
    (face_dir / "张三").mkdir(parents=True)
    (face_dir / "张三" / "a.jpg").write_bytes(b"1")
    photo = face_dir / "张三" / "b.jpg"
    photo.write_bytes(b"2")
    lib.reload_count = {"张三": 1}
    data = client.delete("/api/faces/photo/张三/b.jpg").json()
    assert data["ok"] is True and data["people"] == {"张三": 1}
    assert not photo.exists()
    assert [p["file"] for p in data["photos"]["张三"]] == ["a.jpg"]

    (face_dir / "张三" / "c.jpg").write_bytes(b"3")
    lib.reload_error = RuntimeError("重建失败")
    data = client.delete("/api/faces/photo/张三/c.jpg").json()
    assert data["people"] == {"张三": 1}  # 回退目录统计

    # 无 FaceLibrary 时删除照片仍可用并回退目录统计
    class RecognizerOnly:
        def recognize(self, frame: Any) -> Any:
            return []

    state.face = RecognizerOnly()
    data = client.delete("/api/faces/photo/张三/a.jpg").json()
    assert data["ok"] is True and data["people"] == {}
