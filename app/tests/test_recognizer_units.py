"""InsightFaceRecognizer 单元测试：模型懒加载、家人库扫描/增删改、ROI 预处理与逐脸比对分支。

全部使用假 insightface 模块与假 cv2 读写，不加载真实模型、不读写真实家人照片。
"""
from __future__ import annotations

import logging
import shutil
import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pytest

from camwatch.vision.face import recognizer as rec_mod
from camwatch.vision.face.recognizer import InsightFaceRecognizer, _face_quality, _face_score, _face_side


class _Face:
    def __init__(
        self, *, side: float = 200.0, score: float = 0.9, emb: list[float] | tuple[float, ...] | None = None,
        x: float = 10.0, y: float = 10.0,
    ) -> None:
        self.bbox = (x, y, x + side, y + side)
        self.det_score = score
        self.normed_embedding = np.asarray(emb if emb is not None else [1.0, 0.0, 0.0, 0.0], dtype="float32")


def _install_fake_insightface(monkeypatch: pytest.MonkeyPatch, get_fn: Callable[[Any, Any], Any]) -> list[Any]:
    instances: list[Any] = []

    class FaceAnalysis:
        def __init__(self, name: str, providers: list[str] | None = None) -> None:
            self.name = name
            self.providers = providers
            self.prepared: dict[str, Any] | None = None
            instances.append(self)

        def prepare(self, **kwargs: Any) -> None:
            self.prepared = kwargs

        def get(self, img: Any) -> Any:
            return get_fn(self, img)

    app_mod = types.ModuleType("insightface.app")
    app_mod.FaceAnalysis = FaceAnalysis  # type: ignore[attr-defined]
    mod = types.ModuleType("insightface")
    mod.app = app_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "insightface", mod)
    monkeypatch.setitem(sys.modules, "insightface.app", app_mod)
    return instances


@pytest.fixture()
def tmp(monkeypatch: pytest.MonkeyPatch) -> Path:
    d = Path(tempfile.mkdtemp(prefix="camwatch-rec-"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def fake_cv2(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import cv2

    state: dict[str, Any] = {"read": {}, "writes": [], "write_result": True}

    def _imread(path: str, *a: Any, **k: Any) -> Any:
        return state["read"].get(Path(path).name)

    def _imwrite(path: str, img: Any) -> bool:
        state["writes"].append(Path(path).name)
        return bool(state["write_result"])

    monkeypatch.setattr(cv2, "imread", _imread)
    monkeypatch.setattr(cv2, "imwrite", _imwrite)
    return state


def _make_rec(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, get_fn: Callable[[Any, Any], Any], **kwargs: Any
) -> tuple[InsightFaceRecognizer, list[Any]]:
    instances = _install_fake_insightface(monkeypatch, get_fn)
    known = tmp / "known"
    known.mkdir(parents=True, exist_ok=True)
    rec = InsightFaceRecognizer(known_dir=str(known), **kwargs)
    return rec, instances


def test_ensure_app_and_reload_without_model(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
    rec, instances = _make_rec(monkeypatch, tmp, lambda app, img: [], det_size=320)
    app = rec._ensure_app()
    assert app is instances[0] and len(instances) == 1
    assert app.name == "buffalo_l" and app.providers == ["CPUExecutionProvider"]
    assert app.prepared == {"ctx_id": 0, "det_size": (320, 320)}
    assert rec._ensure_app() is app and len(instances) == 1, "模型实例应缓存"

    # 未安装 insightface：构造不崩（reload 告警返回空库），显式调用 _ensure_app 抛 RuntimeError
    monkeypatch.setitem(sys.modules, "insightface", None)
    monkeypatch.setitem(sys.modules, "insightface.app", None)
    known2 = tmp / "known2"
    known2.mkdir()
    rec2 = InsightFaceRecognizer(known_dir=str(known2))
    assert rec2._gallery == {} and rec2._counts == {}
    with pytest.raises(RuntimeError, match="未安装 insightface"):
        rec2._ensure_app()
    assert "未安装 insightface" in rec2._load_error


def test_reload_gallery_scans_skips_bad_photos_and_normalizes(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, fake_cv2: dict[str, Any]
) -> None:
    known = tmp / "known"
    alice = known / "alice"
    bob = known / "bob"
    alice.mkdir(parents=True)
    bob.mkdir(parents=True)
    for name in ("1.jpg", "2.jpg", "bad.jpg", "raise.jpg", "note.txt"):
        (alice / name).write_text("x", encoding="utf-8")
    (bob / "noface.jpg").write_text("x", encoding="utf-8")
    fake_cv2["read"].update({
        "1.jpg": "img1", "2.jpg": "img2", "bad.jpg": None,
        "raise.jpg": "boom", "noface.jpg": "noface",
    })

    def get_fn(app: Any, img: Any) -> Any:
        if img == "img1":
            return [_Face(side=200, score=0.8, emb=[1, 0, 0, 0])]
        if img == "img2":
            return [
                _Face(side=150, score=0.5, emb=[0, 0, 1, 0]),
                _Face(side=200, score=0.95, emb=[0, 1, 0, 0]),
            ]
        if img == "boom":
            raise RuntimeError("extract failed")
        return []

    rec, _ = _make_rec(monkeypatch, tmp, get_fn)
    counts = rec.reload_gallery()
    assert counts == {"alice": 2}, counts
    assert rec.list_people() == {"alice": 2}
    entry = rec._gallery["alice"]
    mean = entry["mean"]
    assert mean[0] == pytest.approx(0.7071, abs=1e-3) and mean[1] == pytest.approx(0.7071, abs=1e-3)
    assert len(entry["photos"]) == 2 and entry["photos"][1]["det_score"] == pytest.approx(0.95)


def test_add_person_paths_ids_save_errors(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, fake_cv2: dict[str, Any]
) -> None:
    def get_fn(app: Any, img: Any) -> Any:
        if img == "ok":
            return [_Face(side=120, score=0.88, emb=[1, 0, 0, 0])]
        if img == "ok2":
            return [_Face(side=120, score=0.9, emb=[0, 1, 0, 0])]
        if img == "zeros":
            return [_Face(side=120, score=0.8, emb=[0, 0, 0, 0])]
        if img == "boom":
            raise RuntimeError("model down")
        return []

    rec, _ = _make_rec(monkeypatch, tmp, get_fn)
    assert rec.add_person("", "ok") is False
    assert rec.add_person("bob", None) is False
    assert rec.add_person("bob", "boom") is False
    assert rec.add_person("bob", "noface") is False

    # save=False 两次：新家人 → 追加更新均值与计数
    assert rec.add_person("alice", "ok", save=False) is True
    assert rec.list_people() == {"alice": 1}
    assert rec.add_person("alice", "ok2", save=False) is True
    assert rec.list_people() == {"alice": 2}
    assert len(rec._gallery["alice"]["photos"]) == 2
    mean = rec._gallery["alice"]["mean"]
    assert mean[0] == pytest.approx(0.7071, abs=1e-3) and mean[1] == pytest.approx(0.7071, abs=1e-3)

    # 零向量：范数为 0 时按 1.0 归一，不产生 NaN
    assert rec.add_person("zoe", "zeros", save=False) is True
    assert not np.isnan(rec._gallery["zoe"]["mean"]).any()

    # save=True：已存在 1.jpg 时取下一个未占用序号 2.jpg
    bob_dir = rec.known_dir / "bob"
    bob_dir.mkdir(parents=True, exist_ok=True)
    (bob_dir / "1.jpg").write_text("x", encoding="utf-8")
    assert rec.add_person("bob", "ok", save=True) is True
    assert "2.jpg" in fake_cv2["writes"]
    assert rec._gallery["bob"]["photos"][0]["path"].endswith("2.jpg")

    # imwrite 失败：索引仍更新但 saved_path 为空
    fake_cv2["write_result"] = False
    assert rec.add_person("carol", "ok", save=True) is True
    assert rec._gallery["carol"]["photos"][0]["path"] == ""
    fake_cv2["write_result"] = True

    # 目录创建失败（同名路径是普通文件）：只告警，仍更新索引
    blocked = rec.known_dir / "dave"
    blocked.write_text("file", encoding="utf-8")
    assert rec.add_person("dave", "ok", save=True) is True
    assert rec._gallery["dave"]["photos"][0]["path"] == ""


def test_rename_person_paths(monkeypatch: pytest.MonkeyPatch, tmp: Path, fake_cv2: dict[str, Any]) -> None:
    rec, _ = _make_rec(monkeypatch, tmp, lambda app, img: [_Face(side=120, emb=[1, 0, 0, 0])])
    rec.add_person("alice", "ok", save=True)
    rec.add_person("bob", "ok", save=False)

    with pytest.raises(ValueError, match="姓名非法"):
        rec.rename_person("", "x")
    with pytest.raises(ValueError, match="姓名非法"):
        rec.rename_person("alice", "../evil")
    assert rec.rename_person("alice", "alice") == rec.list_people()
    with pytest.raises(ValueError, match="不存在"):
        rec.rename_person("ghost", "new")
    with pytest.raises(ValueError, match="已被占用"):
        rec.rename_person("alice", "bob")

    # 目录重命名失败 → ValueError
    real_rename = Path.rename

    def _fail_rename(self: Path, target: Any) -> Any:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "rename", _fail_rename)
    with pytest.raises(ValueError, match="改名失败"):
        rec.rename_person("alice", "alicia")
    monkeypatch.setattr(Path, "rename", real_rename)

    # 成功：目录、索引 key、照片路径、计数一起迁移
    old_photo_path = rec._gallery["alice"]["photos"][0]["path"]
    assert old_photo_path.endswith("alice/1.jpg")
    counts = rec.rename_person("alice", "alicia")
    assert counts == {"bob": 1, "alicia": 1}
    assert not (rec.known_dir / "alice").exists() and (rec.known_dir / "alicia").is_dir()
    assert "alicia" in rec._gallery and "alice" not in rec._gallery
    new_path = rec._gallery["alicia"]["photos"][0]["path"]
    assert new_path.endswith("alicia/1.jpg") and "alice/" not in new_path.replace("alicia/", "")

    # 仅磁盘存在目录（无索引/计数）时也允许改名，返回计数不变
    only_dir = rec.known_dir / "ghost_dir"
    only_dir.mkdir()
    before = rec.list_people()
    assert rec.rename_person("ghost_dir", "ghost_dir2") == before
    assert (rec.known_dir / "ghost_dir2").is_dir()


def test_delete_person_paths(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, fake_cv2: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    rec, _ = _make_rec(monkeypatch, tmp, lambda app, img: [_Face(side=120, emb=[1, 0, 0, 0])])
    rec.add_person("alice", "ok", save=True)
    rec.add_person("bob", "ok", save=False)  # 只在索引、无目录

    with pytest.raises(ValueError, match="姓名非法"):
        rec.delete_person("")
    with pytest.raises(ValueError, match="不存在"):
        rec.delete_person("ghost")

    # 删除失败（rmtree 抛 OSError）→ ValueError，索引保留
    real_rmtree = shutil.rmtree

    def _fail_rmtree(path: Any, *a: Any, **k: Any) -> None:
        raise OSError("busy")

    monkeypatch.setattr(shutil, "rmtree", _fail_rmtree)
    with pytest.raises(ValueError, match="删除照片目录失败"):
        rec.delete_person("alice")
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)

    # 目录存在：删目录 + 清索引；仅索引：直接清
    rest = rec.delete_person("alice")
    assert rest == {"bob": 1} and not (rec.known_dir / "alice").exists()
    rest2 = rec.delete_person("bob")
    assert rest2 == {} and "bob" not in rec._gallery


def test_prepare_infer_frame_variants(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
    rec, _ = _make_rec(monkeypatch, tmp, lambda app, img: [])
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # 未启用 ROI：不裁剪
    rec.use_roi = False
    f0, roi0, off0, sc0 = rec._prepare_infer_frame(frame, [(20.0, 20.0, 80.0, 120.0)])
    assert f0 is frame and roi0 is None and off0 == (0, 0) and sc0 == 1.0

    rec.use_roi = True
    # 无框：不裁剪
    f1, roi1, off1, sc1 = rec._prepare_infer_frame(frame, None)
    assert f1 is frame and roi1 is None and sc1 == 1.0
    # 大框（占画面比例高）：不裁剪
    f2, roi2, _, _ = rec._prepare_infer_frame(frame, [(0.0, 0.0, 620.0, 460.0)])
    assert f2 is frame and roi2 is None
    # 小框：裁剪放大
    f3, roi3, off3, sc3 = rec._prepare_infer_frame(frame, [(20.0, 20.0, 80.0, 120.0)])
    assert roi3 is not None and roi3["applied"] is True and sc3 > 1.0 and off3[0] >= 0
    assert f3 is not frame


def test_recognize_error_and_empty_paths(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
    state = {"mode": "raise"}

    def get_fn(app: Any, img: Any) -> Any:
        mode = state["mode"]
        if mode == "raise":
            raise RuntimeError("inference failed")
        if mode == "empty":
            return []
        return [_Face(side=200, score=0.95, emb=[1, 0, 0, 0])]

    rec, _ = _make_rec(monkeypatch, tmp, get_fn)
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    failed = rec.recognize(frame)
    assert failed.faces == 0 and "人脸检测失败" in failed.reason and failed.gallery_size == 0

    state["mode"] = "empty"
    none_found = rec.recognize(frame)
    assert none_found.faces == 0 and none_found.reason == "未检出人脸"

    # 空家人库 + 可用人脸，带 ROI 框：走 ROI 预处理（base_transforms）与空库分支
    state["mode"] = "ok"
    with_roi = rec.recognize(frame, boxes=[(20.0, 20.0, 80.0, 120.0)])
    assert with_roi.gallery_size == 0 and with_roi.known is False
    assert "家人库为空" in with_roi.reason and with_roi.roi is not None
    assert with_roi.faces == 1 and with_roi.bbox is not None
    assert with_roi.embeddings and len(with_roi.embeddings) == 1

    no_roi = rec.recognize(frame)
    assert no_roi.gallery_size == 0 and no_roi.roi is None and "家人库为空" in no_roi.reason


def test_recognize_known_stranger_multi_face_and_low_sim_drop(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, fake_cv2: dict[str, Any]
) -> None:
    get_responses: list[Any] = []

    def get_fn(app: Any, img: Any) -> Any:
        return get_responses.pop(0) if get_responses else []

    rec, _ = _make_rec(monkeypatch, tmp, get_fn)
    # 手工建立家人库（均值 [1,0,0,0]）
    rec._gallery = {"alice": {"mean": np.asarray([1.0, 0, 0, 0], dtype="float32"),
                              "photos": [{"path": "p.jpg", "emb": np.asarray([1.0, 0, 0, 0], dtype="float32"),
                                          "det_score": 0.9}]}}
    rec._counts = {"alice": 1}
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # 已知家人命中（同时验证 reference_photos 生成）
    get_responses.append([_Face(side=200, score=0.95, emb=[1, 0, 0, 0])])
    known = rec.recognize(frame, reference_top_k=1)
    assert known.known is True and known.unknown is False and known.best_name == "alice"
    assert known.gallery_size == 1 and known.similarity == pytest.approx(1.0)
    assert "最像家人的脸匹配 alice" in known.reason
    assert isinstance(known.reference_photos, list)

    # 陌生人（相似度 0 但原帧尺寸 >= min_face_px，不被地板丢弃）
    get_responses.append([_Face(side=200, score=0.95, emb=[0, 1, 0, 0])])
    stranger = rec.recognize(frame)
    assert stranger.known is False and stranger.unknown is True
    assert "判为陌生人" in stranger.reason

    # 多人：一张家人 + 一张陌生人 → reason 带“另有 1 张脸低于阈值”，per_face 两张
    get_responses.append([
        _Face(side=200, score=0.95, emb=[1, 0, 0, 0]),
        _Face(side=180, score=0.90, emb=[0, 1, 0, 0]),
    ])
    mixed = rec.recognize(frame)
    assert mixed.known is True and mixed.unknown is True and mixed.faces == 2
    assert "另有 1 张脸低于阈值" in mixed.reason
    assert {p["known"] for p in mixed.per_face} == {True, False}

    # 相似度地板：二次放大成功后映射回原帧仍 < mpx 且相似度极低 → 判为非人脸纹理误检
    # 第一次检测给出 60px 小脸（< trigger 96，可进入二次放大；且 >= mpx=48 先算可用）
    # 二次放大后检测出 150px 脸（@放大图），映射回原帧约 47px < mpx=100（本次覆盖 mpx=100）
    rec._gallery = {"alice": {"mean": np.asarray([1.0, 0, 0, 0], dtype="float32"),
                              "photos": [{"path": "p.jpg", "emb": np.asarray([1.0, 0, 0, 0], dtype="float32"),
                                          "det_score": 0.9}]}}
    get_responses.append([_Face(side=60, score=0.95, emb=[1, 0, 0, 0])])
    get_responses.append([_Face(side=150, score=0.95, emb=[0, 1, 0, 0])])
    dropped = rec.recognize(frame, min_face_px=100)
    assert dropped.faces == 0 and "相似度均低于可信下限" in dropped.reason


def test_collect_usable_faces_boost_error_and_invalid(
    monkeypatch: pytest.MonkeyPatch, tmp: Path, caplog: pytest.LogCaptureFixture
) -> None:
    calls = {"n": 0}
    second_results: list[Any] = []

    def get_fn(app: Any, img: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            return [_Face(side=60, score=0.95, emb=[1, 0, 0, 0])]
        item = second_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    rec, _ = _make_rec(monkeypatch, tmp, get_fn)
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    # 二次放大调用抛异常 → 跳过该脸，保留原检测结果
    second_results.append(RuntimeError("boost failed"))
    faces = get_fn(None, frame)
    with caplog.at_level(logging.WARNING, logger="camwatch.vision.face"):
        usable, attempted, after_side = rec._collect_usable_faces(faces, frame, rec._ensure_app(), 48, [])
    assert len(usable) == 1 and attempted == 1 and after_side == 0.0
    assert "二次放大后检测失败" in caplog.text

    # 二次放大返回的脸仍太小/分不够 → 不加进 boosted，原脸保留（分支 374->372）
    calls["n"] = 0
    second_results.append([_Face(side=10, score=0.2, emb=[0, 1, 0, 0])])
    faces2 = get_fn(None, frame)
    usable2, attempted2, after_side2 = rec._collect_usable_faces(faces2, frame, rec._ensure_app(), 48, [])
    assert len(usable2) == 1 and attempted2 == 1 and after_side2 == 10.0
    assert usable2[0][3]["boosted"] is False


def test_face_quality_helpers() -> None:
    f = _Face(side=77, score=0.81)
    assert _face_side(f) == 77.0 and _face_score(f) == pytest.approx(0.81)
    assert _face_quality(f, True) == {"face_px": 77.0, "det_score": 0.81, "boosted": True}
    assert rec_mod._face_score(object()) == 1.0
