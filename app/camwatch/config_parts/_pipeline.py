"""采样与流水线：冷却持久化、定时门控、帧环/预取/运动触发、流健康、ROI 裁剪。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str


class PipelineSettings(BaseModel):
    # 冷却持久化开关：默认关闭。无论开关，命中冷却都会写入 SQLite（记录完整）；
    # 本开关只决定"启动时是否使用库里的冷却记录"，不影响写入。
    #   0（默认）：worker 重建（配置热更新）时按 rule_id 内存迁移冷却；进程重启不使用库记录。
    #   1：进程重启后从库恢复未到期冷却，避免刷屏重复告警。
    # 故先以 0 记录、后改 1 重启，之前的冷却也能被恢复使用。
    cooldown_persist: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_COOLDOWN_PERSIST", False)
    )

    # schedule 规则（窗户/漏水）无变化门控：长周期定时快照在画面完全静止时
    # 仍会每 idle_interval_s 调一次 VLM，属于纯空跑。只对长间隔规则生效，
    # 短间隔快照（< SCHEDULE_GATE_MIN_INTERVAL_S）保持原语义。
    schedule_change_threshold: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_SCHEDULE_CHANGE_THRESHOLD", 0.01)
    )  # 缩略灰度帧差占比低于此值视为无变化；0=关闭门控
    schedule_gate_min_interval_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_SCHEDULE_GATE_MIN_INTERVAL_S", 60)
    )
    schedule_max_interval_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_SCHEDULE_MAX_INTERVAL_S", 600)
    )  # 即使画面一直不变，也最多隔这么久强制复核一次（防渐变漏水被长期漏掉）

    # 采样与帧处理
    frame_width: int = Field(default_factory=lambda: _env_int("CAMWATCH_FRAME_WIDTH", 640))
    jpeg_quality: int = Field(default_factory=lambda: _env_int("CAMWATCH_JPEG_QUALITY", 80))
    ring_max_frames: int = Field(default_factory=lambda: _env_int("CAMWATCH_RING_MAX_FRAMES", 300))
    # P5：全部规则都在 VLM 时，主循环仍按此间隔低频把最新帧放进 ring（不跑 YOLO、
    # 不计入 samples_total），保证 VLM 结束后时序窗口连续、不会留下时间空洞。
    vlm_keepalive_interval_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_VLM_KEEPALIVE_INTERVAL", 1.0)
    )

    # P1-3 预触发小图缓存：巡检期(默认 5s/帧)太稀，触发瞬间触发前缓冲往往只有一帧。
    # 后台以 prefetch_fps 持续抓小图进独立环形缓冲，触发时用它拼出"触发前"的连续画面。
    # 只对用了 pre_buffer 的 object 规则有意义；关掉后行为完全退回 P1-2。
    prefetch_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_PREFETCH_ENABLED", True)
    )
    prefetch_fps: float = Field(default_factory=lambda: _env_float("CAMWATCH_PREFETCH_FPS", 4.0))
    prefetch_width: int = Field(default_factory=lambda: _env_int("CAMWATCH_PREFETCH_WIDTH", 320))

    # C1 分级触发：取帧线程用缩略帧帧差产生廉价运动信号，驱动 motion 模式规则的按需评估。
    # 默认开启；只有存在 trigger_mode=motion 的规则时才真正计算帧差（零多余开销）。
    motion_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_MOTION_ENABLED", True)
    )
    motion_fps: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_MOTION_FPS", 4.0)
    )  # 帧差检测节拍（复用预取缩略帧，不新增取帧）
    motion_diff_width: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_MOTION_DIFF_WIDTH", 160)
    )  # 帧差用缩略图宽度，越小越省 CPU

    # 流缓冲延迟：摄像头链路延迟/抖动较大时，先把帧在内存缓冲几秒再送识别，
    # 事件识别相应晚几秒（可接受），换取更稳的取帧与更完整的时序窗口。0 = 关闭。
    stream_buffer_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_STREAM_BUFFER_S", 0)
    )

    # 长跑稳定性：RTSP 拉流跑几分钟后解码器会累积错误（灰块/卡帧），且不抛异常。
    # 这里控制"什么时候判定连接已坏并重建"，0 = 关闭对应检测。
    # 注意：连接寿命（主动周期重建）已下沉到每路摄像头的 Camera.stream_max_age_s，
    # 管理页可逐路修改；本项仅作为"摄像头对象缺该字段时的兜底默认值"（兼容老数据/假对象），
    # 正常路径下不再起决定作用。要调整某路的周期重建（开启或关闭），请改该摄像头字段而非这里。
    stream_max_age_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_STREAM_MAX_AGE_S", 0)
    )
    stream_max_consecutive_failures: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_STREAM_MAX_FAILURES", 3)
    )
    stream_failure_burst: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_STREAM_FAILURE_BURST", 5)
    )
    stream_failure_window_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_STREAM_FAILURE_WINDOW_S", 60)
    )
    stream_frozen_timeout_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_STREAM_FROZEN_S", 90)
    )

    # P1-4 ROI 裁剪：远距离下人框很小，姿态关键点会抖。先把人框外扩裁出 ROI 再检测，
    # 检测坐标映射回原帧后仍按原帧尺寸评分（hip_rel 不能用 ROI 高度算）。
    # 只用于姿态/人脸识别，送 VLM 的仍是全幅窗口（保留环境上下文）。
    roi_enabled: bool = Field(default_factory=lambda: _env_bool("CAMWATCH_ROI_ENABLED", True))
    roi_pad: float = Field(default_factory=lambda: _env_float("CAMWATCH_ROI_PAD", 1.2))
    roi_min_gain_ratio: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_ROI_MIN_GAIN", 0.5)
    )
    # ROI 放大目标边长/最大倍数（原来 face 里硬编码 min_side=256、max_scale=4.0）
    roi_min_side: int = Field(default_factory=lambda: _env_int("CAMWATCH_ROI_MIN_SIDE", 256))
    roi_max_scale: float = Field(default_factory=lambda: _env_float("CAMWATCH_ROI_MAX_SCALE", 4.0))
    # 增强放大：远景小脸在 ROI 内二次放大，让脸的像素更容易过 min_face_px。
    # 默认开启；关掉即回退到原来的单次 ROI 放大行为。
    roi_face_boost: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_ROI_FACE_BOOST", True)
    )
    roi_face_boost_min_side: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_ROI_FACE_BOOST_MIN_SIDE", 192)
    )
    roi_face_boost_max_scale: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_ROI_FACE_BOOST_MAX_SCALE", 6.0)
    )
    # 二次放大前，脸框短边小于该像素才值得再放大（避免对清晰大脸做无意义重采样）
    roi_face_boost_trigger_px: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_ROI_FACE_BOOST_TRIGGER_PX", 96)
    )
