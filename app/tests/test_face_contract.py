"""人脸契约 P0-1 验收：FaceRecognizer 精确签名 + 可选 FaceLibrary 能力 + 路由 501 语义。

覆盖：
  1. 内置 InsightFaceRecognizer / StubFaceRecognizer 与协议签名逐参数一致；
  2. 只实现 recognize 的第三方 face 插件：装配成功、管道热路径可调用（首段完整 kwargs 命中），
     家人库写接口返回 501（含 FaceLibrary 提示）、照片删除仍可用；
  3. 实现 FaceLibrary 五个方法的插件：家人库管理接口与内置实现等价；
  4. 未启用人脸时仍为 400（不被能力探测改写成 501）。

运行：
    cd app && .venv/bin/python -m pytest tests/test_face_contract.py -q
"""
from __future__ import annotations

import base64
import inspect
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权

from camwatch import registry
from camwatch.api.deps import build_state, set_state
from camwatch.api.main import create_app
from camwatch.config import Settings
from camwatch.plugins import FaceLibrary, FaceRecognizer, supports_face_library
from camwatch.vision.face import FaceAssessment, InsightFaceRecognizer, StubFaceRecognizer

passed: list[str] = []


class RecognizeOnlyFace:
    """只实现管道所需 FaceRecognizer 的最小第三方插件。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.closed = 0

    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
        self.calls.append({
            "boxes": boxes, "threshold": threshold,
            "reference_top_k": reference_top_k, "min_face_px": min_face_px,
        })
        return FaceAssessment(faces=1, gallery_size=1, reason="plugin")

    def close(self) -> None:
        self.closed += 1


class InMemoryFaceLibrary(RecognizeOnlyFace):
    """RecognizeOnlyFace + FaceLibrary 五个管理方法的内存实现。"""

    def __init__(self) -> None:
        super().__init__()
        self.people: dict[str, int] = {}

    def list_people(self) -> dict[str, int]:
        return dict(self.people)

    def add_person(self, name: str, image: Any, save: bool = True) -> bool:
        self.people[name] = self.people.get(name, 0) + 1
        return True

    def reload_gallery(self) -> dict[str, int]:
        return dict(self.people)

    def rename_person(self, old_name: str, new_name: str) -> dict[str, int]:
        if old_name not in self.people:
            raise ValueError(f"家人「{old_name}」不存在")
        self.people[new_name] = self.people.pop(old_name)
        return dict(self.people)

    def delete_person(self, name: str) -> dict[str, int]:
        if name not in self.people:
            raise ValueError(f"家人「{name}」不存在")
        self.people.pop(name)
        return dict(self.people)


def _sig(fn: Any) -> list[tuple[str, str, Any]]:
    return [(p.name, p.kind.name, p.default) for p in inspect.signature(fn).parameters.values()]


def _png_data_url() -> str:
    import cv2
    import numpy as np

    ok, buf = cv2.imencode(".png", np.full((48, 48, 3), 200, dtype=np.uint8))
    assert ok
    return "data:image/png;base64," + base64.b64encode(buf.tobytes()).decode()


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=True, pose_enabled=False,
        auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture()
def face_impl(monkeypatch: pytest.MonkeyPatch):
    """注册一个第三方 face 插件并返回清理函数。"""
    names: list[str] = []

    def _use(name: str, factory: Any) -> str:
        registry.register("face", name, factory)
        names.append(name)
        monkeypatch.setenv("CAMWATCH_FACE_IMPL", name)
        monkeypatch.delenv("CAMWATCH_STUB", raising=False)
        return name

    yield _use
    for n in names:
        registry._BUILTIN.get("face", {}).pop(n, None)


def test_builtin_recognizers_match_protocol_signature() -> None:
    """内置识别器 / Stub 与公开协议 FaceRecognizer.recognize 逐参数一致。"""
    proto = _sig(FaceRecognizer.recognize)
    assert _sig(InsightFaceRecognizer.recognize) == proto
    assert _sig(StubFaceRecognizer.recognize) == proto
    # kw-only 参数必须存在且为关键字参数
    kw = {name for name, kind, _ in proto if kind == "KEYWORD_ONLY"}
    assert kw == {"threshold", "reference_top_k", "min_face_px"}
    passed.append("内置识别器与 FaceRecognizer 协议签名一致")


def test_stub_accepts_full_signature() -> None:
    stub = StubFaceRecognizer([{"known": True, "similarity": 0.9}])
    a = stub.recognize(None, None, threshold=0.5, reference_top_k=2, min_face_px=32)
    assert a.known is True
    passed.append("StubFaceRecognizer 接受完整关键字签名")


def test_supports_face_library_detection() -> None:
    assert supports_face_library(None) is False
    assert supports_face_library(StubFaceRecognizer()) is False
    assert supports_face_library(RecognizeOnlyFace()) is False
    assert supports_face_library(InMemoryFaceLibrary()) is True
    # runtime_checkable：只实现 recognize 即满足 FaceRecognizer；五个方法齐全才满足 FaceLibrary
    assert isinstance(StubFaceRecognizer(), FaceRecognizer)
    assert isinstance(InMemoryFaceLibrary(), FaceLibrary)
    assert not isinstance(RecognizeOnlyFace(), FaceLibrary)
    passed.append("supports_face_library 能力探测")


def test_recognize_only_plugin_routes_return_501(
    face_impl: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只实现识别的插件：GET 可见但 library_capable=false，写接口 501，照片删除不受影响。"""
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-face-501-"))
    face_impl("recognize_only", lambda s: RecognizeOnlyFace())
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        assert "face" not in state.component_errors, state.component_errors
        assert type(state.face.inner).__name__ == "RecognizeOnlyFace"
        client = TestClient(create_app(s))

        r = client.get("/api/faces")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["enabled"] is True and body["library_capable"] is False
        assert body["backend"] == "RecognizeOnlyFace"
        assert body["error"] == ""

        for method, url, payload in (
            ("POST", "/api/faces", {"name": "爸爸", "image_b64": _png_data_url()}),
            ("PUT", "/api/faces/rename", {"old_name": "爸爸", "new_name": "妈妈"}),
            ("DELETE", "/api/faces/person/爸爸", None),
            ("POST", "/api/faces/reload", None),
        ):
            r = client.request(method, url, json=payload)
            assert r.status_code == 501, f"{method} {url} → {r.status_code} {r.text}"
            detail = r.json()["detail"]
            assert "FaceLibrary" in detail and "RecognizeOnlyFace" in detail, detail
            # 不再出现被吞成「图片解码失败」或 AttributeError 的旧行为
            assert "has no attribute" not in detail and "解码失败" not in detail

        # 组件能力在 /api/health 可见
        comp = client.get("/api/health").json()["components"]
        assert comp["capabilities"]["face_library"] is False
        assert comp["contract_version"] == "1.5"

        # 删照片只删文件 + 目录统计，不要求 FaceLibrary
        photo = tmp / "faces" / "爸爸" / "1.jpg"
        photo.parent.mkdir(parents=True, exist_ok=True)
        photo.write_bytes(b"fake")
        r = client.delete("/api/faces/photo/爸爸/1.jpg")
        assert r.status_code == 200, r.text
        assert not photo.exists()
        assert r.json()["people"] == {}
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
    passed.append("仅识别插件写接口 501、读接口与删照片可用")


def test_face_library_plugin_management_routes(
    face_impl: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实现 FaceLibrary 五方法的插件：管理接口与内置实现等价。"""
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-face-lib-"))
    face_impl("in_memory_lib", lambda s: InMemoryFaceLibrary())
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    try:
        client = TestClient(create_app(s))
        body = client.get("/api/faces").json()
        assert body["library_capable"] is True and body["backend"] == "InMemoryFaceLibrary"
        assert client.get("/api/health").json()["components"]["capabilities"]["face_library"] is True

        r = client.post("/api/faces", json={"name": "爸爸", "image_b64": _png_data_url()})
        assert r.status_code == 200, r.text
        assert r.json()["added"] == 1 and r.json()["people"] == {"爸爸": 1}

        r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "妈妈"})
        assert r.status_code == 200, r.text
        assert r.json()["people"] == {"妈妈": 1}

        r = client.post("/api/faces/reload")
        assert r.status_code == 200 and r.json()["people"] == {"妈妈": 1}

        r = client.delete("/api/faces/person/妈妈")
        assert r.status_code == 200, r.text
        assert r.json()["deleted"] == 1 and r.json()["people"] == {}
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
    passed.append("FaceLibrary 插件管理接口等价于内置实现")


def test_recognize_only_plugin_used_by_pipeline(face_impl: Any) -> None:
    """管道按 1.1 完整签名调用插件（首段 kwargs 命中，不依赖降级回退）。"""
    from camwatch.db import Database
    from camwatch.models import Camera, EventRule
    from camwatch.pipeline.sampler import CameraWorker
    from camwatch.streaming.synthetic import SyntheticStream
    from camwatch.vision.vlm import StubVlm

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-face-pipe-"))
    db = Database(str(tmp / "t.db"))
    s = _settings(tmp, face_enabled=True)
    plugin = RecognizeOnlyFace()
    cam = Camera(space_id="s1", name="客厅", pull_url="synthetic://")
    rule = EventRule(id="r1", name="陌生人")
    try:
        w = CameraWorker(
            cam, [rule], s, db, None, StubVlm([]),
            stream_factory=lambda: SyntheticStream(fps=60), face=plugin,
        )
        a = w._recognize_face(None, [], 0.33, min_face_px=40)
        assert isinstance(a, FaceAssessment)
        assert plugin.calls == [
            {"boxes": [], "threshold": 0.33, "reference_top_k": 2, "min_face_px": 40}
        ]
        w.stop()
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)
    passed.append("管道按完整签名调用第三方 face 插件")


def test_face_disabled_stays_400(monkeypatch: pytest.MonkeyPatch) -> None:
    """未启用人脸（face is None）仍返回 400 说明原因，不被能力探测改写成 501。"""
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp(prefix="camwatch-face-off-"))
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    monkeypatch.delenv("CAMWATCH_FACE_IMPL", raising=False)
    s = _settings(tmp, face_enabled=False)
    state = build_state(s)
    set_state(state)
    try:
        client = TestClient(create_app(s))
        assert state.face is None
        body = client.get("/api/faces").json()
        assert body["enabled"] is False and body["library_capable"] is False
        r = client.post("/api/faces", json={"name": "爸爸", "image_b64": "AAAA"})
        assert r.status_code == 400 and "未启用人脸比对" in r.json()["detail"]
        r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "妈妈"})
        assert r.status_code == 400 and "未启用人脸比对" in r.json()["detail"]
    finally:
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
    passed.append("未启用人脸仍为 400")


def main() -> None:
    test_builtin_recognizers_match_protocol_signature()
    test_stub_accepts_full_signature()
    test_supports_face_library_detection()
    print("ALL PASS: 人脸契约（需 pytest 跑装配/路由用例）")


if __name__ == "__main__":
    main()
