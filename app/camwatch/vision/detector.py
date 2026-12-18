"""YOLO 检测器：只负责回答"画面里有没有某类物"，不做事件判断。

YoloDetector 用 ultralytics；延迟加载避免没装依赖时导入失败。
Detector 是协议，StubDetector 用于无模型自测。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class Detection:
    class_name: str
    confidence: float
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)  # x1,y1,x2,y2
    # 阶段1：ByteTrack 分配的轨迹 id；-1 表示未跟踪（旧 detect() 路径或不参与跟踪的类别）。
    # 默认 -1 保证既有 Detection(name, conf, bbox) 三参构造完全兼容。
    track_id: int = -1


@runtime_checkable
class Detector(Protocol):
    def detect(self, frame: Any) -> list[Detection]:
        ...


class TrackableDetector(Protocol):
    """可选协议：支持跨帧跟踪的检测器（如 YoloDetector.track）。"""

    def track(self, frame: Any, *, persist: bool = True) -> list[Detection]:
        ...


class YoloDetector:
    """ultralytics YOLO 封装。模型按需加载，推理加锁（ YOLO 实例非线程安全）。"""

    def __init__(
        self,
        model_name: str = "yolov8n.pt",
        conf: float = 0.35,
        iou: float = 0.45,
        device: str = "cpu",
    ) -> None:
        self.model_name = model_name
        self.conf = conf
        self.iou = iou
        self.device = device
        self._model: Any = None
        self._lock = threading.Lock()
        self._load_error: str = ""

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                try:
                    from ultralytics import YOLO  # 延迟导入
                except ImportError as exc:
                    self._load_error = f"未安装 ultralytics: {exc}"
                    raise RuntimeError(self._load_error) from exc
                self._model = YOLO(self.model_name)
                try:
                    self._model.to(self.device)
                except Exception:  # noqa: BLE001 - 某些后端不支持 .to()
                    pass
            return self._model

    def _parse_results(self, results: Any, *, with_track_id: bool) -> list[Detection]:
        """解析 ultralytics results；with_track_id 时读取 box.track_id（阶段1）。

        与 detect() 共用同一套坐标/类别解析，避免两条路径漂移。track_id 读取失败
        （老版本 ultralytics、非跟踪结果）时回退 -1，不抛异常。
        """
        if not results:
            return []
        result = results[0]
        names = getattr(result, "names", {}) or {}
        boxes = getattr(result, "boxes", None)
        if boxes is None or len(boxes) == 0:
            return []
        out: list[Detection] = []
        for box in boxes:
            try:
                cls_id = int(box.cls.item())
                conf = float(box.conf.item())
                xyxy = tuple(float(v) for v in box.xyxy[0].tolist())
            except Exception:  # noqa: BLE001
                continue
            name = names.get(cls_id, str(cls_id))
            tid = -1
            if with_track_id:
                try:
                    raw_tid = getattr(box, "track_id", None)
                    if raw_tid is not None:
                        tid = int(raw_tid.item() if hasattr(raw_tid, "item") else raw_tid)
                except Exception:  # noqa: BLE001
                    tid = -1
            out.append(Detection(name, conf, xyxy, tid))  # type: ignore[arg-type]
        return out

    def detect(self, frame: Any) -> list[Detection]:
        model = self._ensure_model()
        with self._lock:
            results = model(frame, conf=self.conf, iou=self.iou, verbose=False)
        return self._parse_results(results, with_track_id=False)

    def track(
        self, frame: Any, *, persist: bool = True, tracker: str = "bytetrack.yaml"
    ) -> list[Detection]:
        """ByteTrack 跟踪：返回带 track_id 的检测框（阶段1）。

        - persist=True 跨帧保持 ID；tracker 默认用 ultralytics 内置 bytetrack.yaml。
        - ByteTrack 是跟踪算法而非独立模型，不增加模型加载；但要求连续高频调用
          （见方案 §2.4），5s 一帧的巡检节奏会让轨迹必断。调用方决定是否启用。
        - 失败时抛 RuntimeError，由调用方按 CAMWATCH_TRACK_ENABLED 决定是否回退 detect()。
        """
        model = self._ensure_model()
        with self._lock:
            results = model.track(
                frame,
                conf=self.conf,
                iou=self.iou,
                persist=persist,
                tracker=tracker,
                verbose=False,
            )
        return self._parse_results(results, with_track_id=True)

    def has_class(self, frame: Any, classes: list[str], min_confidence: float = 0.35) -> list[Detection]:
        """返回命中的关联物（class 名在 classes 且置信度达标）。无命中返回空列表。"""
        if not classes:
            return []
        wanted = set(classes)
        return [d for d in self.detect(frame) if d.class_name in wanted and d.confidence >= min_confidence]


class StubDetector:
    """按脚本顺序返回结果，用于无模型自测。

    script 的每一项可以是 class 名列表，也可以是 Detection 列表；
    超出长度后重复最后一项。
    """

    def __init__(self, script: list[list[str] | list[Detection]] | None = None) -> None:
        self.script = script or []
        self.calls = 0
        self.frames: list[Any] = []

    def detect(self, frame: Any) -> list[Detection]:
        self.calls += 1
        self.frames.append(frame)
        if not self.script:
            return []
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if not item:
            return []
        if isinstance(item[0], str):
            return [Detection(str(c), 0.9) for c in item]  # type: ignore[union-attr]
        return list(item)  # type: ignore[arg-type]

    def track(self, frame: Any, *, persist: bool = True, tracker: str = "bytetrack.yaml") -> list[Detection]:
        """测试桩：与 detect() 同脚本返回；脚本里带 track_id 的 Detection 原样透传。"""
        return self.detect(frame)