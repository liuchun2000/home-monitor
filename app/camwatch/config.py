"""全局配置：从 .env / 环境变量读取，提供合理默认值。"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field


def _load_dotenv(path: str | os.PathLike[str]) -> None:
    """极简 .env 解析：仅覆盖尚未设置的环境变量。"""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


class Settings(BaseModel):
    # 存储
    db_path: str = Field(default_factory=lambda: os.getenv("CAMWATCH_DB", "data/camwatch.db"))
    evidence_dir: str = Field(default_factory=lambda: os.getenv("CAMWATCH_EVIDENCE_DIR", "data/evidence"))

    # 媒体接入：应用只做拉流；摄像头推流目标(mediamtx)的地址，用于生成 pull_url 提示
    media_rtsp_base: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MEDIA_RTSP_BASE", "rtsp://127.0.0.1:8554")
    )

    # YOLO
    yolo_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_YOLO_MODEL", "yolov8n.pt"))
    yolo_conf: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_YOLO_CONF", "0.35")))
    yolo_iou: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_YOLO_IOU", "0.45")))
    yolo_device: str = Field(default_factory=lambda: os.getenv("CAMWATCH_YOLO_DEVICE", "cpu"))

    # 姿态估计（摔倒初筛）：只用它判断"有没有倒地"，最终由 VLM 复核
    pose_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_POSE_ENABLED", "1") == "1")
    pose_model: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_MODEL", "yolov8n-pose.pt")
    )
    pose_conf: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_POSE_CONF", "0.5")))
    pose_device: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_DEVICE")
        or os.getenv("CAMWATCH_YOLO_DEVICE", "cpu")
    )
    pose_fall_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_POSE_FALL_THRESHOLD", "0.6"))
    )

    # 人脸比对（陌生人初筛）：家人照片放目录，按姓名分子目录
    face_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_FACE_ENABLED", "1") == "1")
    face_dir: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_FACE_DIR", "data/known_faces")
    )
    face_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_THRESHOLD", "0.45"))
    )
    face_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_FACE_MODEL", "buffalo_l"))
    face_det_size: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FACE_DET_SIZE", "640")))
    face_min_px: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FACE_MIN_PX", "48")))

    # VLM (OpenAI 兼容)
    vlm_base_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_BASE_URL", "http://127.0.0.1:11434/v1")
    )
    vlm_api_key: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_API_KEY", "ollama"))
    vlm_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_MODEL", "qwen2.5vl:7b"))
    vlm_timeout_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_VLM_TIMEOUT", "60")))

    # 采样与帧处理
    frame_width: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FRAME_WIDTH", "640")))
    jpeg_quality: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_JPEG_QUALITY", "80")))
    ring_max_frames: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_RING_MAX_FRAMES", "300")))

    # P1-3 预触发小图缓存：巡检期(默认 5s/帧)太稀，触发瞬间触发前缓冲往往只有一帧。
    # 后台以 prefetch_fps 持续抓小图进独立环形缓冲，触发时用它拼出"触发前"的连续画面。
    # 只对用了 pre_buffer 的 object 规则有意义；关掉后行为完全退回 P1-2。
    prefetch_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_PREFETCH_ENABLED", "1") == "1"
    )
    prefetch_fps: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_PREFETCH_FPS", "4.0")))
    prefetch_width: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_PREFETCH_WIDTH", "320")))

    # P1-4 ROI 裁剪：远距离下人框很小，姿态关键点会抖。先把人框外扩裁出 ROI 再检测，
    # 检测坐标映射回原帧后仍按原帧尺寸评分（hip_rel 不能用 ROI 高度算）。
    # 只用于姿态/人脸识别，送 VLM 的仍是全幅窗口（保留环境上下文）。
    roi_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_ROI_ENABLED", "1") == "1")
    roi_pad: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_ROI_PAD", "1.2")))
    roi_min_gain_ratio: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_ROI_MIN_GAIN", "0.5"))
    )

    # MQTT 通知（P2：把落库事件发布到 emqx 等 broker，可选）
    mqtt_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MQTT_ENABLED", "0") == "1"
    )
    mqtt_host: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_HOST", "127.0.0.1"))
    mqtt_port: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_MQTT_PORT", "1883")))
    mqtt_username: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_USERNAME", ""))
    mqtt_password: str = Field(default_factory=lambda: os.getenv("CAMWATCH_MQTT_PASSWORD", ""))
    mqtt_topic_prefix: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MQTT_TOPIC_PREFIX", "camwatch/incident")
    )
    mqtt_qos: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_MQTT_QOS", "1")))

    # 服务
    host: str = Field(default_factory=lambda: os.getenv("CAMWATCH_HOST", "0.0.0.0"))
    port: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_PORT", "8080")))
    auto_start: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_AUTO_START", "1") == "1")
    log_level: str = Field(default_factory=lambda: os.getenv("CAMWATCH_LOG_LEVEL", "INFO"))

    @classmethod
    def load(cls, env_file: str | os.PathLike[str] | None = None) -> "Settings":
        env_path = Path(env_file) if env_file else Path.cwd() / ".env"
        _load_dotenv(env_path)
        s = cls()
        # 确保数据目录存在
        for d in (os.path.dirname(s.db_path), s.evidence_dir, s.face_dir):
            if d:
                Path(d).mkdir(parents=True, exist_ok=True)
        return s