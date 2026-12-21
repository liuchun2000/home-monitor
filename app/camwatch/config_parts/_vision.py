"""视觉检测配置：YOLO 目标检测、姿态估计、人脸比对、跨帧身份跟踪。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str


class VisionSettings(BaseModel):
    # YOLO
    yolo_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_YOLO_MODEL", "yolov8n.pt"))
    yolo_conf: float = Field(default_factory=lambda: _env_float("CAMWATCH_YOLO_CONF", 0.35))
    yolo_iou: float = Field(default_factory=lambda: _env_float("CAMWATCH_YOLO_IOU", 0.45))
    yolo_device: str = Field(default_factory=lambda: os.getenv("CAMWATCH_YOLO_DEVICE", "cpu"))

    # 姿态估计（摔倒初筛）：只用它判断"有没有倒地"，最终由 VLM 复核
    pose_enabled: bool = Field(default_factory=lambda: _env_bool("CAMWATCH_POSE_ENABLED", True))
    pose_model: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_MODEL", "yolov8n-pose.pt")
    )
    # 倒地目标的检测框置信度明显偏低（实测横躺人框约 0.47），0.5 会把倒地帧整帧漏掉。
    pose_conf: float = Field(default_factory=lambda: _env_float("CAMWATCH_POSE_CONF", 0.35))
    pose_device: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_DEVICE")
        or os.getenv("CAMWATCH_YOLO_DEVICE", "cpu")
    )
    pose_fall_threshold: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_POSE_FALL_THRESHOLD", 0.6)
    )
    # 姿态误报防护：assess_pose 在肩/髋关键点不可见时会丢掉 0.50 的躯干夹角权重，
    # 分数退化成"只看 person 框"，站得靠下 + 框偏宽就可能 >= 阈值而白调一次 VLM。
    # 要求躯干角度可算 + 至少 N 个有效关键点，才把该帧计入"疑似倒地"候选。
    # 0/关闭可退回旧行为（用 CAMWATCH_POSE_REQUIRE_ANGLE=0 + CAMWATCH_POSE_MIN_KEYPOINTS=0）。
    pose_require_angle: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_POSE_REQUIRE_ANGLE", True)
    )
    pose_min_keypoints: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_POSE_MIN_KEYPOINTS", 4)
    )

    # 人脸比对（陌生人初筛）：家人照片放目录，按姓名分子目录
    face_enabled: bool = Field(default_factory=lambda: _env_bool("CAMWATCH_FACE_ENABLED", True))
    face_dir: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_FACE_DIR", "data/known_faces")
    )
    face_threshold: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_FACE_THRESHOLD", 0.45)
    )
    # 相似度地板：低于此值的脸视为"非人脸纹理误检"，不参与陌生人判定。
    # insightface 对杂物也会硬挤出 embedding，与家人库相似度极低（现场 0.01~0.04），
    # 门控只看"低于阈值即陌生人"时这类误检会被当成铁证。真实人脸即使不同人也很少 <0.10。
    # 0=关闭地板（旧行为）。
    face_min_similarity: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_FACE_MIN_SIMILARITY", 0.10)
    )
    face_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_FACE_MODEL", "buffalo_l"))
    face_det_size: int = Field(default_factory=lambda: _env_int("CAMWATCH_FACE_DET_SIZE", 640))
    face_min_px: int = Field(default_factory=lambda: _env_int("CAMWATCH_FACE_MIN_PX", 48))
    # 检测置信度低于该值的人脸判为“不够清晰”，不参与比对（原来硬编码 0.5）
    face_det_threshold: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_FACE_DET_THRESHOLD", 0.5)
    )
    # P3：人脸不确定带与跨帧投票。现场实测本人远景 sim=0.13~0.30、阈值 0.45，
    # 单帧一次判定直接把本人当陌生人。低于阈值但差距在 UNKNOWN_BAND 内视为
    # "不确定"，需要连续 VOTE_FRAMES 帧都明确低于 (阈值 - 不确定带) 才确认陌生人。
    # 默认 0.24（2026-12-16 现场标定）：确认线 0.21，把 sim=0.24 纳入 [0.21,0.45)
    # 不确定带。两条路线分层：face_authoritative=True 时不确定带不告警也不调 VLM，
    # 靠多帧投票 + 补库/机位在人脸侧治理；False 时不确定带才交 VLM 参考照仲裁，
    # 且仲裁未命中会进入冷却，避免同一张脸反复占用全局 VLM 单并发队列。
    # 本人远景 sim(0.13~0.30) 与真陌生人 sim(0.18~0.30) 区间重叠，band 是折中，
    # 再大会漏判真陌生人；治本靠补库多角度照片/改善机位让脸更大。
    face_unknown_band: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_FACE_UNKNOWN_BAND", 0.24)
    )
    face_vote_frames: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_FACE_VOTE_FRAMES", 2)
    )  # 1=关闭投票（旧行为）
    face_vote_window_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_FACE_VOTE_WINDOW_S", 8.0)
    )
    # 是否允许人脸门控脱离通用 YOLO person 框独立运行（P3）：人远/背对/倒地导致
    # YOLO 漏检 person 时，仍可在全图直接检出人脸。代价是画面无人时也会每
    # idle_interval_s 跑一次全图 insightface 检测。设 0 可省掉这部分 CPU，
    # 但会恢复"YOLO 漏检 person → 陌生人规则完全失效"的旧风险。
    face_independent: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_FACE_INDEPENDENT", True)
    )
    # 画面无人（YOLO 未检出 person 且人脸检测 0 张脸）时是否打印提示日志。
    # 默认 0=静默：这类日志每巡检点一条，会把 camwatch.log 刷满且与事实不符
    # （旧文案还写成"识别到人"）。设 1 可临时打开用于排查人脸检测为何不出脸。
    face_no_face_log: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_FACE_NO_FACE_LOG", False)
    )

    # 阶段1：锚点式跨帧身份跟踪（方案 PERSON_RECOGNITION_PLAN）。
    # 默认 0=完全关闭，行为与逐帧判定一致（一键回退）；开启后由 identity.IdentityTracker
    # 按 (camera_id, track_id) 建锚/继承，低质量帧不再各自误判。需要 detector 走 track()
    # 拿到 track_id；高频跟踪建议复用 prefetch 节拍（见方案 §2.4）。
    # 单路可在 Camera.track_enabled 覆盖：None=沿用本全局值，True/False=强制开/关。
    # 未配置单路覆盖时沿用本默认值，因此系统默认不开。
    track_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_TRACK_ENABLED", False)
    )
    # 建锚质量门槛：人脸短边 >= min_px 且 det_score >= min_det 才算高质量帧。
    # 基线实测（face_baseline_report）现场证据帧人脸仅 21~30px，故默认 96px 意味着
    # 远景单帧无法建锚，必须靠走近的清晰帧——这正是方案要的行为，现场可再标定。
    track_anchor_min_px: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_TRACK_ANCHOR_MIN_PX", 96)
    )
    track_anchor_min_det: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_TRACK_ANCHOR_MIN_DET", 0.6)
    )
    # 连续 top_k 个高质量帧给出一致身份才建锚（防首帧误锁）。
    track_anchor_top_k: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_TRACK_ANCHOR_TOPK", 3)
    )
    # 轨迹多久未见则归档（秒）；宽限期内锚点保留用于扛短时遮挡。
    track_max_age_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_TRACK_MAX_AGE_S", 3.0)
    )
    track_grace_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_TRACK_GRACE_S", 2.0)
    )
