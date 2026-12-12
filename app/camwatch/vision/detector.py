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


@runtime_checkable
class Detector(Protocol):
    def detect(self, frame: Any) -> list[Detection]:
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

    def detect(self, frame: Any) -> list[Detection]:
        model = self._ensure_model()
        with self._lock:
            results = model(frame, conf=self.conf, iou=self.iou, verbose=False)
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
            out.append(Detection(name, conf, xyxy))  # type: ignore[arg-type]
        return out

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