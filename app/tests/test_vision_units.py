"""视觉组件单元测试：YoloDetector / YoloPoseEstimator / assess_pose / roi 工具 / skimage 补丁。

全部用假 ultralytics / 假 skimage 模块与 numpy 合成帧，不加载真实模型、不联网。
"""
from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from camwatch.contracts import Detection, FallAssessment
from camwatch.vision.detector import StubDetector, YoloDetector
from camwatch.vision.face import skimage_compat
from camwatch.vision.pose import (
    StubPoseEstimator,
    YoloPoseEstimator,
    _midpoint,
    _to_pairs,
    assess_pose,
)
from camwatch.vision import roi


# --------------------------------------------------------------------------- detector
class _Item:
    def __init__(self, value: Any) -> None:
        self.v = value

    def item(self) -> Any:
        return self.v

    def tolist(self) -> list[Any]:
        return list(self.v) if isinstance(self.v, (list, tuple)) else [self.v]


class _Box:
    def __init__(self, cls_id: int, conf: float, xyxy: list[float], track_id: Any = None) -> None:
        self.cls = _Item(cls_id)
        self.conf = _Item(conf)
        self.xyxy = [_Item(xyxy)]
        if track_id is not None:
            self.track_id = track_id

    def __repr__(self) -> str:
        return f"<Box cls={self.cls.v} conf={self.conf.v}>"


class _BrokenBox:
    def __init__(self) -> None:
        self.cls = _Item(0)
        self.conf = _Item(0.9)
        self.xyxy = _Item(())

    @property
    def cls(self) -> Any:
        return _Item(0)

    def __getitem__(self, _key: Any) -> Any:
        raise RuntimeError("bad xyxy shape")


def _fake_yolo_module(created: list[Any], results: list[Any], *, fail_to: bool = False) -> types.ModuleType:
    class _Model:
        def __init__(self, name: str) -> None:
            self.name = name
            self.to_calls: list[str] = []
            self.track_calls: list[dict[str, Any]] = []

        def to(self, device: str) -> "_Model":
            self.to_calls.append(device)
            if fail_to:
                raise RuntimeError("backend does not support .to()")
            return self

        def __call__(self, frame: Any, **kwargs: Any) -> list[Any]:
            return results

        def track(self, frame: Any, **kwargs: Any) -> list[Any]:
            self.track_calls.append(kwargs)
            return results

    module = types.ModuleType("ultralytics")

    def _factory(name: str) -> Any:
        model = _Model(name)
        created.append(model)
        return model

    module.YOLO = _factory  # type: ignore[attr-defined]
    return module


def test_yolo_detector_detect_track_and_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    boxes = [
        _Box(0, 0.9, [10.0, 20.0, 30.0, 40.0]),
        _Box(2, 0.4, [1.0, 2.0, 3.0, 4.0]),
    ]
    result = SimpleNamespace(names={0: "person", 2: "car"}, boxes=boxes)
    created: list[Any] = []
    monkeypatch.setitem(sys.modules, "ultralytics", _fake_yolo_module(created, [result]))

    det = YoloDetector("fake.pt", conf=0.3, device="cpu")
    assert det.loaded is False
    out = det.detect(np.zeros((8, 8, 3), dtype=np.uint8))
    assert det.loaded is True
    assert [(d.class_name, d.confidence, d.track_id) for d in out] == [
        ("person", 0.9, -1), ("car", 0.4, -1),
    ]
    assert out[0].bbox == (10.0, 20.0, 30.0, 40.0)
    # 二次调用复用已加载模型（不重复创建）
    det.detect(np.zeros((8, 8, 3), dtype=np.uint8))
    assert len(created) == 1 and created[0].to_calls == ["cpu"]

    # track：读取 box.track_id（含 .item() 与裸值两种形态），并透传 persist/tracker
    tracked_boxes = [
        _Box(0, 0.95, [0.0, 0.0, 50.0, 50.0], track_id=_Item(7)),
        _Box(0, 0.90, [5.0, 5.0, 20.0, 20.0], track_id=9),
        _Box(0, 0.80, [1.0, 1.0, 2.0, 2.0], track_id=_Item("bad")),
    ]
    created.clear()
    result2 = SimpleNamespace(names={0: "person"}, boxes=tracked_boxes)
    monkeypatch.setitem(sys.modules, "ultralytics", _fake_yolo_module(created, [result2]))
    det2 = YoloDetector("fake2.pt")
    tracked = det2.track(np.zeros((4, 4, 3), dtype=np.uint8), persist=False, tracker="bytetrack.yaml")
    assert [d.track_id for d in tracked] == [7, 9, -1]
    assert created[0].track_calls[0]["persist"] is False
    assert created[0].track_calls[0]["tracker"] == "bytetrack.yaml"

    # has_class：空列表短路；按类别与置信度过滤
    assert det2.has_class(np.zeros((4, 4, 3), dtype=np.uint8), []) == []
    hits = det2.has_class(np.zeros((4, 4, 3), dtype=np.uint8), ["person"], min_confidence=0.85)
    assert all(d.class_name == "person" and d.confidence >= 0.85 for d in hits)


def test_yolo_detector_parse_edge_cases_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    det = YoloDetector()
    # results 为空 / boxes 缺失 / 解析异常跳过 / names 缺类别时用数字串
    assert det._parse_results([], with_track_id=False) == []
    assert det._parse_results([SimpleNamespace(names={}, boxes=None)], with_track_id=False) == []
    r_empty = SimpleNamespace(names={}, boxes=[])
    assert det._parse_results([r_empty], with_track_id=False) == []

    class _ExplodingBox:
        def __init__(self) -> None:
            self.cls = _Item(0)
            self.conf = _Item(0.9)

        @property
        def xyxy(self) -> Any:
            raise RuntimeError("bad box")

    boxes = [_ExplodingBox(), _Box(5, 0.5, [1.0, 1.0, 2.0, 2.0])]
    parsed = det._parse_results([SimpleNamespace(names={}, boxes=boxes)], with_track_id=False)
    assert len(parsed) == 1 and parsed[0].class_name == "5"

    # 模型 .to() 失败被吞掉（仍可用）
    created: list[Any] = []
    monkeypatch.setitem(sys.modules, "ultralytics", _fake_yolo_module(created, [], fail_to=True))
    det2 = YoloDetector(device="cuda:0")
    assert det2._ensure_model() is not None

    # 未安装 ultralytics → RuntimeError 且记录错误
    monkeypatch.setitem(sys.modules, "ultralytics", None)
    det3 = YoloDetector()
    with pytest.raises(RuntimeError, match="未安装 ultralytics"):
        det3._ensure_model()
    assert "未安装 ultralytics" in det3._load_error


def test_stub_detector_scripts_and_track() -> None:
    stub = StubDetector([["person"], [], [Detection("cat", 0.8, (0.0, 0.0, 1.0, 1.0))]])
    assert [d.class_name for d in stub.detect("f1")] == ["person"]
    assert stub.detect("f2") == []
    last = stub.detect("f3")
    assert [d.class_name for d in last] == ["cat"]
    # 超出脚本长度重复最后一项
    assert [d.class_name for d in stub.detect("f4")] == ["cat"]
    assert stub.track("f5")[0].class_name == "cat"
    assert StubDetector().detect("f") == []


# --------------------------------------------------------------------------- assess_pose / helpers
def test_to_pairs_and_midpoint_branches() -> None:
    pairs = _to_pairs([[1, 2, 0.9], ["bad", 2, 0.5], [3, 4]])
    assert pairs[0] == (1.0, 2.0, 0.9)
    assert pairs[1] == (0.0, 0.0, 0.0)
    assert pairs[2] == (3.0, 4.0, 1.0)

    kpts = [(0.0, 0.0, 0.0)] * 17
    assert _midpoint(kpts, 5, 6, 0.3) is None
    assert _midpoint(kpts, 100, 6, 0.3) is None
    only_one = [(0.0, 0.0, 0.0)] * 17
    only_one[5] = (10.0, 20.0, 0.9)
    assert _midpoint(only_one, 5, 6, 0.3) == (10.0, 20.0)
    only_right = [(0.0, 0.0, 0.0)] * 17
    only_right[6] = (30.0, 40.0, 0.9)
    assert _midpoint(only_right, 5, 6, 0.3) == (30.0, 40.0)
    both = [(0.0, 0.0, 0.0)] * 17
    both[5] = (10.0, 20.0, 0.9)
    both[6] = (30.0, 40.0, 0.9)
    assert _midpoint(both, 5, 6, 0.3) == (20.0, 30.0)


def test_assess_pose_fall_and_degraded_inputs() -> None:
    # 站直 + 窄框：低分
    standing = [(0.0, 0.0, 0.0)] * 17
    for idx, y in ((5, 100), (6, 100)):
        standing[idx] = (200.0 if idx == 5 else 220.0, y, 0.9)
    for idx, y in ((11, 180), (12, 180)):
        standing[idx] = (200.0 if idx == 11 else 220.0, y, 0.9)
    stand = assess_pose(standing, (180.0, 80.0, 240.0, 400.0), (480, 640, 3))
    assert stand.is_fall is False and stand.angle_deg is not None and stand.angle_deg < 5
    assert "躯干" in stand.reason and "宽高比" in stand.reason

    # 横躺 + 宽框 + 髋部靠下：高分
    lying = [(0.0, 0.0, 0.0)] * 17
    lying[5] = (100.0, 300.0, 0.9)
    lying[6] = (100.0, 320.0, 0.9)
    lying[11] = (400.0, 310.0, 0.9)
    lying[12] = (400.0, 330.0, 0.9)
    fall = assess_pose(lying, (80.0, 250.0, 460.0, 500.0), (480, 640, 3))
    assert fall.is_fall is True and fall.score >= 0.6
    assert fall.angle_deg is not None and fall.angle_deg > 80

    # 无关键点：角度不可用，髋高回退用 bbox y2；frame_shape 缺维度时 hip_rel=0
    empty = assess_pose([], (0.0, 0.0, 100.0, 360.0), (480, 640, 3))
    assert empty.angle_deg is None and "躯干角度不可用" in empty.reason
    assert empty.hip_rel == pytest.approx(360.0 / 480.0)
    no_shape = assess_pose([], (0.0, 0.0, 100.0, 360.0), ())
    assert no_shape.hip_rel == 0.0

    # 肩髋重合（零向量）：不计算角度
    same = [(0.0, 0.0, 0.0)] * 17
    for idx in (5, 6, 11, 12):
        same[idx] = (50.0, 50.0, 0.9)
    overlap = assess_pose(same, (0.0, 0.0, 50.0, 50.0), (100, 100, 3))
    assert overlap.angle_deg is None


# --------------------------------------------------------------------------- YoloPoseEstimator
class _FakeKp:
    def __init__(self, rows: list[Any]) -> None:
        self.data = rows

    def __len__(self) -> int:
        return len(self.data)


def _fake_pose_results(rows: list[Any], box_rows: list[list[float]] | None = None) -> list[Any]:
    boxes = None
    if box_rows is not None:
        class _Boxes:
            xyxy = [_Item(r) for r in box_rows]

            def __len__(self) -> int:
                return len(self.xyxy)

        boxes = _Boxes()
    kp = _FakeKp(rows)
    return [SimpleNamespace(keypoints=kp, boxes=boxes)]


def test_yolo_pose_estimator_estimate_all_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    lying = [[0.0, 0.0, 0.0] for _ in range(17)]
    lying[5] = [100.0, 300.0, 0.9]
    lying[6] = [100.0, 320.0, 0.9]
    lying[11] = [400.0, 310.0, 0.9]
    lying[12] = [400.0, 330.0, 0.9]
    box_xyxy = [[80.0, 250.0, 460.0, 500.0]]
    frame = np.zeros((480, 640, 3), dtype=np.uint8)

    created: list[Any] = []
    results = _fake_pose_results([lying], box_xyxy)
    monkeypatch.setitem(sys.modules, "ultralytics", _fake_yolo_module(created, results))
    pose = YoloPoseEstimator(use_roi=False)
    assert pose.loaded is False
    out = pose.estimate_all(frame)
    assert pose.loaded is True and len(out) == 1
    assert out[0].is_fall is True and out[0].roi is None
    assert pose.estimate(frame).is_fall is True  # 兼容单值接口取最大面积

    # 空结果 / 无 keypoints / data 为空 → []
    for payload in ([], [SimpleNamespace(keypoints=None, boxes=None)],
                    [SimpleNamespace(keypoints=_FakeKp([]), boxes=None)]):
        created.clear()
        monkeypatch.setitem(sys.modules, "ultralytics", _fake_yolo_module(created, payload))
        assert YoloPoseEstimator(use_roi=False).estimate_all(frame) == []
        assert YoloPoseEstimator(use_roi=False).estimate(frame) is None

    # 非法行跳过；boxes 解析异常/缺失时回退关键点包围盒
    rows = [[1.0, 2.0]] + [lying] + [lying]  # 第一行 ndim==1 被跳过
    created.clear()
    monkeypatch.setitem(
        sys.modules, "ultralytics",
        _fake_yolo_module(created, _fake_pose_results(rows, None)),
    )
    res = YoloPoseEstimator(use_roi=False).estimate_all(frame)
    assert len(res) == 2 and all(a.bbox != (0.0, 0.0, 0.0, 0.0) for a in res)

    class _BadBoxes:
        xyxy = object()  # 取 boxes.xyxy[i].tolist() 触发异常 → 回退 _bbox_from_kpts

        def __len__(self) -> int:
            return 1

    bad_boxes = _BadBoxes()
    rows_only = [lying]
    kp = _FakeKp(rows_only)
    created.clear()
    monkeypatch.setitem(
        sys.modules, "ultralytics",
        _fake_yolo_module(created, [SimpleNamespace(keypoints=kp, boxes=bad_boxes)]),
    )
    res2 = YoloPoseEstimator(use_roi=False).estimate_all(frame)
    assert len(res2) == 1 and res2[0].bbox[0] <= 400.0
    assert YoloPoseEstimator._bbox_from_kpts([["bad"]]) == (0.0, 0.0, 0.0, 0.0)

    # ROI 分支：小框 → 裁剪放大推理，并把关键点/框映射回原帧、附带 roi 信息
    roi_frame = np.zeros((480, 640, 3), dtype=np.uint8)
    small_box = [[20.0, 20.0, 80.0, 120.0]]
    created.clear()
    monkeypatch.setitem(
        sys.modules, "ultralytics",
        _fake_yolo_module(created, _fake_pose_results([lying], small_box)),
    )
    with_roi = YoloPoseEstimator(use_roi=True, roi_min_side=256)
    roi_out = with_roi.estimate_all(roi_frame, boxes=[Detection("person", 0.9, (20.0, 20.0, 80.0, 120.0))])
    assert len(roi_out) == 1 and roi_out[0].roi is not None
    assert roi_out[0].roi["applied"] is True

    # 未安装 ultralytics → RuntimeError
    monkeypatch.setitem(sys.modules, "ultralytics", None)
    with pytest.raises(RuntimeError, match="未安装 ultralytics"):
        YoloPoseEstimator(use_roi=False).estimate_all(frame)


def test_stub_pose_estimator_scripts() -> None:
    assert StubPoseEstimator().estimate(None).is_fall is True

    as_obj = FallAssessment(score=0.7, is_fall=True, angle_deg=80.0, aspect=1.4, hip_rel=0.8, keypoints_ok=17, reason="x")
    multi = StubPoseEstimator([as_obj, True, False, None, {"is_fall": False, "score": 0.2}])
    assert multi.estimate(None) is as_obj
    assert multi.estimate(None).is_fall is True
    f = multi.estimate(None)
    assert f.is_fall is False and f.score == 0.1
    assert multi.estimate(None) is None
    low = multi.estimate(None)
    assert low.is_fall is False and low.score == 0.2

    # script 为列表项 → estimate_all 逐人返回多个评估
    grouping = StubPoseEstimator([[{"is_fall": True}, {"is_fall": False}]])
    items = grouping.estimate_all(None)
    assert len(items) == 2 and [a.is_fall for a in items] == [True, False]

    none_stub = StubPoseEstimator([])
    assert none_stub.estimate(None) is None
    assert none_stub.estimate_all(None) == []


# --------------------------------------------------------------------------- roi helpers
def test_roi_basic_helpers_and_edges() -> None:
    det = Detection("person", 0.9, (10.0, 20.0, 110.0, 220.0))
    assert roi.to_xyxy(det) == (10.0, 20.0, 110.0, 220.0)
    assert roi.to_xyxy((1, 2, 3, 4)) == (1.0, 2.0, 3.0, 4.0)
    assert roi.box_area((0.0, 0.0, 10.0, 20.0)) == 200.0
    assert roi.box_area((10.0, 0.0, 0.0, 20.0)) == 0.0

    # largest_box：空 / 非法项跳过 / 低于 min_area 忽略 / 取最大
    assert roi.largest_box([]) is None
    assert roi.largest_box(["bad", (0.0, 0.0, 0.1, 0.1)]) is None
    best = roi.largest_box([(0.0, 0.0, 10.0, 10.0), (0.0, 0.0, 50.0, 50.0), "bad"])
    assert best == (0.0, 0.0, 50.0, 50.0)

    # area_ratio 边界
    assert roi.area_ratio((0.0, 0.0, 10.0, 10.0), (480,)) == 0.0
    assert roi.area_ratio((0.0, 0.0, 10.0, 10.0), (0, 640)) == 0.0
    assert roi.area_ratio((0.0, 0.0, 100.0, 50.0), (100, 200)) == pytest.approx(0.25)

    # _clamp：反转坐标被修正到至少 1px
    x1, y1, x2, y2 = roi._clamp((50.0, 50.0, 10.0, 10.0), 100, 80)
    assert (x1, y1, x2, y2) == (50.0, 50.0, 51.0, 51.0)

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    expanded = roi.expand_box((10.0, 10.0, 50.0, 50.0), (100, 200), pad=1.2)
    assert expanded[0] < 10.0 and expanded[2] > 50.0

    # crop：越界负值框被钳到 1px 子图并返回 offset
    sub, offset = roi.crop(frame, (-5.0, -5.0, -5.0, -5.0))
    assert sub.shape[:2] == (1, 1) and offset == (0, 0)
    sub2, off2 = roi.crop(frame, (10, 20, 110, 120))
    assert sub2.shape[:2] == (80, 100) and off2 == (10, 20)  # y2=120 被画面高 100 裁剪

    # map_points / map_box：短行不加偏移
    mapped = roi.map_points([[1, 2, 0.9], [7]], (10, 20))
    assert mapped == [[11.0, 22.0, 0.9], [7.0]]
    assert roi.map_box((1.0, 2.0, 3.0, 4.0), (10, 20)) == (11.0, 22.0, 13.0, 24.0)

    # map_points_scaled / map_box_scaled：scale<=0 时按 1.0
    assert roi.map_points_scaled([[2, 4]], (5, 6), 0.0) == [[7.0, 10.0]]
    assert roi.map_points_scaled([[2, 4, 0.5]], (5, 6), 2.0) == [[6.0, 8.0, 0.5]]
    assert roi.map_box_scaled((2.0, 4.0, 8.0, 10.0), (1, 2), 0.0) == (3.0, 6.0, 9.0, 12.0)
    assert roi.map_box_scaled((2.0, 4.0, 8.0, 10.0), (1, 2), 2.0) == (2.0, 4.0, 5.0, 7.0)


def test_roi_resize_select_and_prepare(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = np.arange(100 * 200 * 3, dtype=np.uint8).reshape(100, 200, 3)
    same = roi._resize(frame, 1.0)
    assert same is frame

    # 有 cv2 时走 cv2.resize
    try:
        import cv2  # noqa: F401
        up = roi._resize(frame, 2.0)
        assert up.shape[:2] == (200, 400)
    except ImportError:
        pass

    # 无 cv2 时回退 numpy 最近邻（放大）
    monkeypatch.setitem(sys.modules, "cv2", None)
    up_np = roi._resize(frame, 2.0)
    assert up_np.shape[:2] == (200, 400)
    same_np = roi._resize(frame, 1.0)
    assert same_np is frame
    monkeypatch.undo()

    # select_roi：空 / 非法框 / 并集过大不裁 / 正常裁剪
    none_box, info0 = roi.select_roi([], (100, 200))
    assert none_box is None and info0["applied"] is False
    none_box2, info1 = roi.select_roi(["bad"], (100, 200))
    assert none_box2 is None and info1["applied"] is False
    large_box, info2 = roi.select_roi([(0.0, 0.0, 190.0, 95.0)], (100, 200), min_gain_ratio=0.5)
    assert large_box is None and "跳过裁剪" in info2["reason"]

    sel, info3 = roi.select_roi(
        [(10.0, 10.0, 30.0, 30.0), "bad", (20.0, 20.0, 40.0, 40.0)], (100, 200)
    )
    assert sel is not None and info3["boxes_merged"] == 2
    assert sel[0] <= 10.0 and sel[2] >= 40.0

    # prepare_roi：无框/大框返回 None；小框裁剪放大并给出 info
    assert roi.prepare_roi(frame, []) is None
    assert roi.prepare_roi(frame, ["bad"]) is None
    assert roi.prepare_roi(frame, [(0.0, 0.0, 190.0, 95.0)]) is None
    prep = roi.prepare_roi(frame, [(20.0, 20.0, 60.0, 60.0)], min_side=256)
    assert prep is not None
    roi_img, offset, scale, info = prep
    assert info["applied"] is True and scale > 1.0 and offset[0] >= 0 and offset[1] >= 0
    assert roi_img.ndim == 3


# --------------------------------------------------------------------------- skimage patch
def test_skimage_patch_applies_idempotent_and_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    class _Result:
        def __init__(self, ok: bool) -> None:
            self.ok = ok
            self.params = np.eye(3)

        def __bool__(self) -> bool:
            return self.ok

    class _SimilarityTransform:
        params: Any = None

        @staticmethod
        def estimate(src: Any, dst: Any) -> bool:  # 旧弃用方法（会被替换）
            return False

        @staticmethod
        def from_estimate(src: Any, dst: Any, *args: Any, **kwargs: Any) -> _Result:
            calls.append((src, dst, args, kwargs))
            return _Result(ok=bool(src))

    tr = types.ModuleType("skimage.transform")
    tr.SimilarityTransform = _SimilarityTransform  # type: ignore[attr-defined]
    sk = types.ModuleType("skimage")
    sk.transform = tr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "skimage", sk)
    monkeypatch.setitem(sys.modules, "skimage.transform", tr)

    skimage_compat._patch_skimage_similarity_estimate()
    patched = _SimilarityTransform.estimate
    assert getattr(patched, "_camwatch_patched", False) is True

    # 成功：写回 params 并返回 True
    inst = _SimilarityTransform()
    assert inst.estimate([1, 2], [3, 4]) is True  # type: ignore[call-arg]
    assert inst.params is not None and calls[-1][0] == [1, 2]

    # from_estimate 失败（falsy）：返回 False 且不改 params
    calls.clear()
    inst2 = _SimilarityTransform()
    inst2.params = "keep"
    assert inst2.estimate([], []) is False  # type: ignore[call-arg]
    assert inst2.params == "keep"

    # 幂等：再次打补丁不重复包裹
    skimage_compat._patch_skimage_similarity_estimate()
    assert _SimilarityTransform.estimate is patched


def test_skimage_patch_skips_when_methods_missing_or_import_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoFromEstimate:
        @staticmethod
        def estimate(src: Any, dst: Any) -> bool:
            return True

    tr = types.ModuleType("skimage.transform")
    tr.SimilarityTransform = _NoFromEstimate  # type: ignore[attr-defined]
    sk = types.ModuleType("skimage")
    sk.transform = tr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "skimage", sk)
    monkeypatch.setitem(sys.modules, "skimage.transform", tr)
    skimage_compat._patch_skimage_similarity_estimate()
    assert not getattr(_NoFromEstimate.estimate, "_camwatch_patched", False)

    # skimage 无法导入（缺模块/缺类）时不抛异常
    monkeypatch.setitem(sys.modules, "skimage", None)
    monkeypatch.setitem(sys.modules, "skimage.transform", None)
    skimage_compat._patch_skimage_similarity_estimate()
    empty_tr = types.ModuleType("skimage.transform")
    empty_sk = types.ModuleType("skimage")
    empty_sk.transform = empty_tr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "skimage", empty_sk)
    monkeypatch.setitem(sys.modules, "skimage.transform", empty_tr)
    skimage_compat._patch_skimage_similarity_estimate()
