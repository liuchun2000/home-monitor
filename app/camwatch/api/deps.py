"""应用装配：把配置、存储、视觉组件、管道管理器组装成全局状态。

CAMWATCH_STUB=1 时使用合成视频源 + stub 检测器/姿态/人脸/VLM，
无摄像头、无模型、无 insightface 也能演示整条链路。

P1 之后多了两个可注入组件：
  pose  姿态估计（摔倒初筛）——CAMWATCH_POSE_ENABLED=0 时关闭
  face  人脸比对（陌生人初筛）——CAMWATCH_FACE_ENABLED=0 时关闭
两者都传 None 时，规则里的 use_pose / use_face 会自动退回 P0 行为（只用 YOLO 命中）。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import Settings
from ..db import Database
from ..health import HealthMonitor
from ..models import NotificationPolicy
from ..notify import Notifier, PolicyNotifier, build_notifier
from ..pipeline.supervisor import Supervisor
from ..recording import RecordingManager
from ..streaming.synthetic import SyntheticStream
from ..vision.detector import Detector, StubDetector, YoloDetector
from ..vision.face import StubFaceRecognizer
from ..vision.pose import StubPoseEstimator
from ..vision.vlm import StubVlm, VlmAnalyzer, VlmClient
from ..vision.vlm_executor import GlobalVlmExecutor

logger = logging.getLogger(__name__)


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
    policy_notifier: PolicyNotifier | None = None  # A 组：供状态 API 读取静默/抑制计数
    # C3：全局 VLM 调度器（enabled=False 时为透传包装），供状态 API 与 shutdown 用
    vlm_executor: GlobalVlmExecutor | None = None
    # D3/D14：组件"声明启用"与"真正可用"分开记录，供 /api/health 与 --check 暴露
    component_errors: dict[str, str] = field(default_factory=dict)
    # D 组：事件触发录像管理器（None=未启用录制）
    recorder: RecordingManager | None = None
    # E 组：系统健康告警评估器（接口 GET /api/health/alerts 使用）
    health_monitor: HealthMonitor | None = None

    def component_status(self) -> dict[str, Any]:
        """真实可用性：注入了组件才算 ready，失败原因写进 errors。"""
        return {
            "pose_ready": self.pose is not None,
            "face_ready": self.face is not None,
            "detector_ready": self.detector is not None,
            "errors": dict(self.component_errors),
        }

    def shutdown(self) -> None:
        self.supervisor.stop_all()
        if self.vlm_executor is not None:
            self.vlm_executor.close()
        if self.recorder is not None:
            self.recorder.close()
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
    component_errors: dict[str, str] = {}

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
        # B2：检测器经注册点装配（内置 yolo + 第三方 entry_points），
        # 装配失败时记录到 component_errors 并退回默认 YoloDetector，行为与 pose/face 一致。
        from ..registry import resolve as resolve_component

        try:
            detector = resolve_component("detector", s.detector_impl, default="yolo")(s)
        except Exception as exc:  # noqa: BLE001
            component_errors["detector"] = str(exc)
            logger.warning("检测器实现 %r 不可用，退回默认 YoloDetector: %s", s.detector_impl, exc)
            detector = YoloDetector(s.yolo_model, s.yolo_conf, s.yolo_iou, s.yolo_device)
        vlm = VlmClient(
            s.vlm_base_url, s.vlm_api_key, s.vlm_model, s.vlm_timeout_s, s.jpeg_quality,
            context_tokens=s.vlm_context_tokens,
            tokens_per_image=s.vlm_tokens_per_image,
            prompt_tokens=s.vlm_prompt_tokens,
            output_reserve_tokens=s.vlm_output_reserve_tokens,
            context_overflow_retries=s.vlm_context_overflow_retries,
            response_format=s.vlm_response_format,
        )
        if s.pose_enabled:
            try:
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
            except Exception as exc:  # noqa: BLE001 - 组件不可用不应阻止应用启动
                component_errors["pose"] = str(exc)
                logger.warning("姿态初筛不可用，已退回 P0 行为: %s", exc)
        if s.face_enabled:
            # D3：装配前先确认依赖真的装了。缺 insightface/onnxruntime 时不再注入
            # 一个"构造不报错、recognize 永远失败"的识别器，而是置 None 让门控
            # 按文档承诺退回 P0 纯 VLM，并在 /api/health、/api/faces 明确提示。
            try:
                import insightface  # noqa: F401
                import onnxruntime  # noqa: F401
                from ..vision.face import InsightFaceRecognizer

                face = InsightFaceRecognizer(
                    s.face_dir,
                    threshold=s.face_threshold,
                    model_name=s.face_model,
                    det_size=s.face_det_size,
                    min_face_px=s.face_min_px,
                    det_threshold=s.face_det_threshold,
                    min_similarity=s.face_min_similarity,
                    use_roi=s.roi_enabled,
                    roi_pad=s.roi_pad,
                    roi_min_gain_ratio=s.roi_min_gain_ratio,
                    roi_min_side=s.roi_min_side,
                    roi_max_scale=s.roi_max_scale,
                    roi_face_boost=s.roi_face_boost,
                    roi_face_boost_min_side=s.roi_face_boost_min_side,
                    roi_face_boost_max_scale=s.roi_face_boost_max_scale,
                    roi_face_boost_trigger_px=s.roi_face_boost_trigger_px,
                )
            except Exception as exc:  # noqa: BLE001
                component_errors["face"] = str(exc)
                logger.warning("人脸比对不可用，陌生人规则退回纯 VLM 判断: %s", exc)

    # C3：用全局调度器包装 VLM（默认透传，行为不变）。所有 worker 共享这一个实例，
    # 由它统一做优先级排队 + 并发限流 + 有界队列，避免多路并发压垮 Ollama。
    vlm_executor = GlobalVlmExecutor(
        vlm,
        enabled=s.vlm_global_queue_enabled,
        max_concurrency=s.vlm_max_concurrency,
        queue_max=s.vlm_queue_max,
        wait_timeout_s=s.vlm_queue_wait_timeout_s,
        backlog_streak=s.vlm_backlog_streak,
    )
    vlm_for_workers: VlmAnalyzer = vlm_executor

    # P2：MQTT 通知。on_incident 在事件落库后被调用，把事件发布到 emqx 等总线。
    # 演示模式默认不发到真实 broker，除非显式开启 CAMWATCH_MQTT_ENABLED=1。
    base_notifier = build_notifier(s)

    # A 组：通知策略外挂层（静默/去重/critical 穿透）。策略为空时透传，行为同改造前。
    # 全局默认策略：静默窗口留空（不静默），去重窗口取 settings.notify_dedup_s（默认 0=不去重）。
    default_policy = NotificationPolicy(
        enabled=True,
        quiet_windows=[],
        dedup_window_s=s.notify_dedup_s,
        summary_notify=s.notify_summary,
    )

    def _get_policy(camera_id: str) -> NotificationPolicy | None:
        cam = db.get_camera(camera_id) if camera_id else None
        return cam.notify_policy if cam is not None else None

    notifier: Notifier = PolicyNotifier(
        base_notifier, _get_policy, db=db, default_policy=default_policy
    )
    on_incident = notifier.publish

    # D 组：事件触发录像（门控通过即录片段）+ 保留策略；ffmpeg 缺失时自动降级为不录制。
    recorder = RecordingManager(s, db)
    recorder.start_background()
    # E 组：健康告警（接口按需评估，不在此启动后台线程/推送）
    health_monitor = HealthMonitor(s)

    supervisor = Supervisor(
        s, db, detector, vlm_for_workers, stream_factory=stream_factory, pose=pose, face=face,
        on_incident=on_incident, recorder=recorder,
    )
    return AppState(
        s, db, detector, vlm_for_workers, supervisor, stub, pose, face, notifier,
        policy_notifier=notifier,
        vlm_executor=vlm_executor,
        component_errors=component_errors,
        recorder=recorder,
        health_monitor=health_monitor,
    )


def get_state() -> AppState:
    global _state
    if _state is None:
        _state = build_state()
    return _state


def set_state(state: AppState | None) -> None:
    global _state
    _state = state
