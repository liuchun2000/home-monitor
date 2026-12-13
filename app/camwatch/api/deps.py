"""应用装配：把配置、存储、视觉组件、管道管理器组装成全局状态。

CAMWATCH_STUB=1 时使用合成视频源 + stub 检测器/姿态/人脸/VLM，
无摄像头、无模型、无 insightface 也能演示整条链路。

P1 之后多了两个可注入组件：
  pose  姿态估计（摔倒初筛）——CAMWATCH_POSE_ENABLED=0 时关闭
  face  人脸比对（陌生人初筛）——CAMWATCH_FACE_ENABLED=0 时关闭
两者都传 None 时，规则里的 use_pose / use_face 会自动退回 P0 行为（只用 YOLO 命中）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Settings
from ..db import Database
from ..notify import Notifier, build_notifier
from ..pipeline.supervisor import Supervisor
from ..streaming.synthetic import SyntheticStream
from ..vision.detector import Detector, StubDetector, YoloDetector
from ..vision.face import StubFaceRecognizer
from ..vision.pose import StubPoseEstimator
from ..vision.vlm import StubVlm, VlmAnalyzer, VlmClient


@dataclass
class AppState:
    settings: Settings
    db: Database
    detector: Detector | None
    vlm: VlmAnalyzer
    supervisor: Supervisor
    stub: bool = False
    pose: Any = None
    face: Any = None
    notifier: Notifier | None = None

    def shutdown(self) -> None:
        self.supervisor.stop_all()
        if self.notifier is not None:
            self.notifier.close()
        self.db.close()


_state: AppState | None = None


def build_state(settings: Settings | None = None) -> AppState:
    s = settings or Settings.load()
    db = Database(s.db_path)
    stub = os.getenv("CAMWATCH_STUB", "0") == "1"

    stream_factory: Callable[[], Any] | None = None
    pose: Any = None
    face: Any = None

    if stub:
        # 第一帧空、之后一直"有人"：演示时能稳定走到姿态确认 → 加密采样 → VLM
        detector: Detector | None = StubDetector([[], ["person"]])
        vlm: VlmAnalyzer = StubVlm(
            [{
                "is_event": True,
                "confidence": 0.92,
                "reason": "演示模式：VLM 判定命中",
                "description": "合成画面",
            }]
        )
        # 演示模式下姿态默认"确认倒地"、人脸默认"不认识"，摔倒与陌生人两条链路都能跑通
        pose = StubPoseEstimator([{"is_fall": True, "score": 0.85}])
        face = StubFaceRecognizer([{"known": False, "similarity": 0.18}])
        stream_factory = lambda: SyntheticStream()
    else:
        detector = YoloDetector(s.yolo_model, s.yolo_conf, s.yolo_iou, s.yolo_device)
        vlm = VlmClient(
            s.vlm_base_url, s.vlm_api_key, s.vlm_model, s.vlm_timeout_s, s.jpeg_quality
        )
        if s.pose_enabled:
            from ..vision.pose import YoloPoseEstimator

            pose = YoloPoseEstimator(
                s.pose_model,
                s.pose_conf,
                s.pose_device,
                fall_threshold=s.pose_fall_threshold,
                use_roi=s.roi_enabled,
                roi_pad=s.roi_pad,
                roi_min_gain_ratio=s.roi_min_gain_ratio,
            )
        if s.face_enabled:
            from ..vision.face import InsightFaceRecognizer

            face = InsightFaceRecognizer(
                s.face_dir,
                threshold=s.face_threshold,
                model_name=s.face_model,
                det_size=s.face_det_size,
                min_face_px=s.face_min_px,
                use_roi=s.roi_enabled,
                roi_pad=s.roi_pad,
                roi_min_gain_ratio=s.roi_min_gain_ratio,
            )

    # P2：MQTT 通知。on_incident 在事件落库后被调用，把事件发布到 emqx 等总线。
    # 演示模式默认不发到真实 broker，除非显式开启 CAMWATCH_MQTT_ENABLED=1。
    notifier = build_notifier(s)
    on_incident = notifier.publish if notifier is not None else None

    supervisor = Supervisor(
        s, db, detector, vlm, stream_factory=stream_factory, pose=pose, face=face,
        on_incident=on_incident,
    )
    return AppState(s, db, detector, vlm, supervisor, stub, pose, face, notifier)


def get_state() -> AppState:
    global _state
    if _state is None:
        _state = build_state()
    return _state


def set_state(state: AppState | None) -> None:
    global _state
    _state = state
