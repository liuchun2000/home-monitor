"""全局配置：从 .env / 环境变量读取，提供合理默认值。"""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .timeutil import configure_timezone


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


def detect_local_network(prefix: int = 24) -> str:
    """探测本机默认出口 IP，返回其所在网段 CIDR（默认 /24）。

    用 UDP connect（不会真正发包）让内核按默认路由选出出口网卡的 IP，
    这样多网卡时拿到的是通常连着摄像头的那块网卡地址，而不是 127.0.0.1。
    探测失败返回空串，调用方再回退到手工填写。
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except Exception:  # noqa: BLE001 - 探测失败不应阻断应用启动
        return ""
    if not ip or ip.startswith("127."):
        return ""
    try:
        return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
    except ValueError:
        return ""


class Settings(BaseModel):
    # 时区：所有墙上时间（事件发生时间、created_at/updated_at 等）按此时区显示，
    # 存储为带偏移的 ISO 8601。默认 Asia/Shanghai，可用 CAMWATCH_TIMEZONE 覆盖。
    timezone: str = Field(default_factory=lambda: os.getenv("CAMWATCH_TIMEZONE", "Asia/Shanghai"))

    # 存储
    db_path: str = Field(default_factory=lambda: os.getenv("CAMWATCH_DB", "data/camwatch.db"))
    evidence_dir: str = Field(default_factory=lambda: os.getenv("CAMWATCH_EVIDENCE_DIR", "data/evidence"))

    # D 组：事件触发录像（非 7×24）与保留策略。
    # 触发前取主环帧（640px）+ 触发后按 fps 取实时帧；ffmpeg 编码为 h264 mp4。
    clips_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_CLIPS_ENABLED", "1") == "1"
    )
    clips_dir: str = Field(default_factory=lambda: os.getenv("CAMWATCH_CLIPS_DIR", "data/clips"))
    clip_pre_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_CLIP_PRE_S", "5")))
    clip_post_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_CLIP_POST_S", "15")))
    clip_tail_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_CLIP_TAIL_S", "2")))
    clip_max_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_CLIP_MAX_S", "30")))
    clip_fps: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_CLIP_FPS", "10")))
    clip_width: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_CLIP_WIDTH", "640")))
    clips_retention_days: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_CLIPS_RETENTION_DAYS", "7"))
    )
    clips_max_bytes: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_CLIPS_MAX_BYTES", str(10 * 1024**3)))
    )
    ffmpeg_bin: str = Field(default_factory=lambda: os.getenv("CAMWATCH_FFMPEG", "ffmpeg"))

    # 媒体接入：应用只做拉流；摄像头推流目标(mediamtx)的地址，用于生成 pull_url 提示
    media_rtsp_base: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MEDIA_RTSP_BASE", "rtsp://127.0.0.1:8554")
    )

    # ONVIF 摄像头发现：摄像头管理页「ONVIF 发现」用的默认值（前端可覆盖）。
    # 发现分两步：匿名 GetServices 扫网段（不需凭据）→ 用户填账号后用 GetStreamUri 拿流地址。
    # 默认网段自动取本机出口 IP 的 /24（如 192.168.50.0/24）；可用 CAMWATCH_ONVIF_NETWORK 显式覆盖。
    onvif_network: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_ONVIF_NETWORK") or detect_local_network()
    )
    onvif_ports: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_ONVIF_PORTS", "80")
    )  # 逗号分隔的端口，默认只扫 80
    onvif_timeout_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_ONVIF_TIMEOUT", "1.5"))
    )
    onvif_concurrency: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_ONVIF_CONCURRENCY", "32"))
    )
    onvif_max_hosts: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_ONVIF_MAX_HOSTS", "4096"))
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
    # 倒地目标的检测框置信度明显偏低（实测横躺人框约 0.47），0.5 会把倒地帧整帧漏掉。
    pose_conf: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_POSE_CONF", "0.35")))
    pose_device: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_DEVICE")
        or os.getenv("CAMWATCH_YOLO_DEVICE", "cpu")
    )
    pose_fall_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_POSE_FALL_THRESHOLD", "0.6"))
    )
    # 姿态误报防护：assess_pose 在肩/髋关键点不可见时会丢掉 0.50 的躯干夹角权重，
    # 分数退化成"只看 person 框"，站得靠下 + 框偏宽就可能 >= 阈值而白调一次 VLM。
    # 要求躯干角度可算 + 至少 N 个有效关键点，才把该帧计入"疑似倒地"候选。
    # 0/关闭可退回旧行为（用 CAMWATCH_POSE_REQUIRE_ANGLE=0 + CAMWATCH_POSE_MIN_KEYPOINTS=0）。
    pose_require_angle: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_POSE_REQUIRE_ANGLE", "1") == "1"
    )
    pose_min_keypoints: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_POSE_MIN_KEYPOINTS", "4"))
    )

    # 人脸比对（陌生人初筛）：家人照片放目录，按姓名分子目录
    face_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_FACE_ENABLED", "1") == "1")
    face_dir: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_FACE_DIR", "data/known_faces")
    )
    face_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_THRESHOLD", "0.45"))
    )
    # 相似度地板：低于此值的脸视为"非人脸纹理误检"，不参与陌生人判定。
    # insightface 对杂物也会硬挤出 embedding，与家人库相似度极低（现场 0.01~0.04），
    # 门控只看"低于阈值即陌生人"时这类误检会被当成铁证。真实人脸即使不同人也很少 <0.10。
    # 0=关闭地板（旧行为）。
    face_min_similarity: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_MIN_SIMILARITY", "0.10"))
    )
    face_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_FACE_MODEL", "buffalo_l"))
    face_det_size: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FACE_DET_SIZE", "640")))
    face_min_px: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FACE_MIN_PX", "48")))
    # 检测置信度低于该值的人脸判为“不够清晰”，不参与比对（原来硬编码 0.5）
    face_det_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_DET_THRESHOLD", "0.5"))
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
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_UNKNOWN_BAND", "0.24"))
    )
    face_vote_frames: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_FACE_VOTE_FRAMES", "2"))
    )  # 1=关闭投票（旧行为）
    face_vote_window_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_FACE_VOTE_WINDOW_S", "8.0"))
    )
    # 是否允许人脸门控脱离通用 YOLO person 框独立运行（P3）：人远/背对/倒地导致
    # YOLO 漏检 person 时，仍可在全图直接检出人脸。代价是画面无人时也会每
    # idle_interval_s 跑一次全图 insightface 检测。设 0 可省掉这部分 CPU，
    # 但会恢复"YOLO 漏检 person → 陌生人规则完全失效"的旧风险。
    face_independent: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_FACE_INDEPENDENT", "1") == "1"
    )
    # 画面无人（YOLO 未检出 person 且人脸检测 0 张脸）时是否打印提示日志。
    # 默认 0=静默：这类日志每巡检点一条，会把 camwatch.log 刷满且与事实不符
    # （旧文案还写成"识别到人"）。设 1 可临时打开用于排查人脸检测为何不出脸。
    face_no_face_log: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_FACE_NO_FACE_LOG", "0") == "1"
    )

    # 阶段1：锚点式跨帧身份跟踪（方案 PERSON_RECOGNITION_PLAN）。
    # 默认 0=完全关闭，行为与逐帧判定一致（一键回退）；开启后由 identity.IdentityTracker
    # 按 (camera_id, track_id) 建锚/继承，低质量帧不再各自误判。需要 detector 走 track()
    # 拿到 track_id；高频跟踪建议复用 prefetch 节拍（见方案 §2.4）。
    # 单路可在 Camera.track_enabled 覆盖：None=沿用本全局值，True/False=强制开/关。
    # 未配置单路覆盖时沿用本默认值，因此系统默认不开。
    track_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_TRACK_ENABLED", "0") == "1"
    )
    # 建锚质量门槛：人脸短边 >= min_px 且 det_score >= min_det 才算高质量帧。
    # 基线实测（face_baseline_report）现场证据帧人脸仅 21~30px，故默认 96px 意味着
    # 远景单帧无法建锚，必须靠走近的清晰帧——这正是方案要的行为，现场可再标定。
    track_anchor_min_px: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_TRACK_ANCHOR_MIN_PX", "96"))
    )
    track_anchor_min_det: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_TRACK_ANCHOR_MIN_DET", "0.6"))
    )
    # 连续 top_k 个高质量帧给出一致身份才建锚（防首帧误锁）。
    track_anchor_top_k: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_TRACK_ANCHOR_TOPK", "3"))
    )
    # 轨迹多久未见则归档（秒）；宽限期内锚点保留用于扛短时遮挡。
    track_max_age_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_TRACK_MAX_AGE_S", "3.0"))
    )
    track_grace_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_TRACK_GRACE_S", "2.0"))
    )

    # VLM (OpenAI 兼容)
    # 调试开关：默认不跳过 VLM；设为 0 时保留采样和 P1 门控，仅跳过 VLM 与事件判定。
    vlm_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_ENABLED", "1") == "1")
    vlm_base_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_BASE_URL", "http://127.0.0.1:11434/v1")
    )
    vlm_api_key: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_API_KEY", "ollama"))
    vlm_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_MODEL", "qwen2.5vl:7b"))
    # 7B 多图 VLM 实测单图 10~50s、6 图可达 85s，60s 会把正常请求判成失败
    vlm_timeout_s: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_VLM_TIMEOUT", "180")))
    # VLM 请求失败后的短重试间隔（不进入规则的长冷却，避免静默漏报）
    vlm_error_retry_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_VLM_ERROR_RETRY_S", "2.0"))
    )
    # 错误分类重试（块①）：只对瞬态错误（429/5xx/网络）有限重试，确定性错误（4xx/
    # 缺依赖/JSON）直接判失败。重试对同一帧窗口重新提交，不重走门控、不重发候选。
    vlm_error_classify: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_ERROR_CLASSIFY", "1") == "1"
    )
    vlm_max_retries: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_MAX_RETRIES", "2"))
    )  # 瞬态错误最多重试次数（不含首次）

    # C3 全局 VLM 队列（P1 起默认开启）：
    # 所有 worker 共享一个调度器，按 severity 优先级排队，并发上限对齐 Ollama。
    # 不开时并发压在 Ollama 内部排队，客户端完全不可见、无上限、无超时。
    vlm_global_queue_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_GLOBAL_QUEUE", "1") == "1"
    )
    vlm_max_concurrency: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_MAX_CONCURRENCY", "1"))
    )  # 全局在途 VLM 请求上限；1=对齐 Ollama 默认串行
    vlm_queue_max: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_QUEUE_MAX", "8"))
    )  # 等待位容量，满时按优先级挤占/丢弃
    # P1：排队等待超时（秒）。0=不限。避免 queue_max × 单次 VLM 耗时的不可见挂起。
    vlm_queue_wait_timeout_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_VLM_QUEUE_WAIT_TIMEOUT", "240"))
    )
    # 连续 N 次采样队列深度上升即判"积压且越来越多"，写进 stats / /api/status / 前端
    vlm_backlog_streak: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_BACKLOG_STREAK", "4"))
    )
    # 上下文预算（模型配置参数）：请求输入预算 = CONTEXT − OUTPUT_RESERVE，
    # 客户端据此在提交前自动裁帧：上限 = (CONTEXT − OUTPUT_RESERVE − PROMPT) / TOKENS_PER_IMAGE
    # （再扣除家人参考照张数）。
    # 现场实测 qwen2.5vl 每图实际约 1900~2000 tokens（远高于早期按 1050 写的值），
    # 估算偏低会放过超限请求直接 400；客户端识别到 400 超限（错误码/文案，不依赖
    # 服务端返回 token 数字）后会帧数减半重试，次数见 CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES。
    vlm_context_tokens: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_CONTEXT_TOKENS", "8192"))
    )
    vlm_output_reserve_tokens: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS", "512"))
    )
    vlm_tokens_per_image: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_TOKENS_PER_IMAGE", "2000"))
    )
    # 指令/输出示例/帧标签的保守 token 预算（中文约 1 token/字）。运行期还会按
    # 实际 prompt 长度动态取 max（见 VlmClient.frame_limit），长 prompt 自动少送一帧。
    vlm_prompt_tokens: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_PROMPT_TOKENS", "800"))
    )
    # 上下文超限（400）时的"帧数减半重试"次数（不含首次请求）。
    # 不依赖服务端返回 token 数字：不同网关文案各异（Ollama 纯文本 / TokenHub
    # 400003 JSON / vLLM maximum context length），识别到超限就把本次帧数减半重试，
    # 最低 1 帧；减到 1 帧仍超限则判失败。0=关闭自愈；1（默认）= 最多减半一次。
    vlm_context_overflow_retries: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES", "1"))
    )
    # 是否向服务端发送 response_format=json_object（默认关）。
    # TokenHub 等网关对该参数有 400006 CodeUnsupportedFormat，写死会导致稳定 400；
    # 项目自身已有宽松 JSON 解析 + 字段别名 + Schema 校验兜底，不依赖它。
    vlm_response_format: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_RESPONSE_FORMAT", "0") == "1"
    )
    # 未命中退避（秒）：OBJECT 规则 VLM 判未命中后短暂冷却，压住"人持续躺地 /
    # 宠物常驻 / YOLO 误检"造成的周期性重复调用。0=关闭（旧行为，立即回巡检）。
    # 人脸不确定带仲裁未命中不受此值限制（至少按规则 cooldown_s 退避）。
    vlm_miss_backoff_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_VLM_MISS_BACKOFF_S", "0"))
    )

    # VLM 失败降级到姿态判定（仅 use_pose 的规则，当前=摔倒）：
    # 默认关闭，保持"VLM 不可用则不出事件"的保守行为。开启后：确定性错误
    # （403/401/404/契约不匹配/解析失败）立即降级、瞬态错误重试耗尽才降级，
    # 用姿态门控快照直接发一条带 POSE_FALLBACK 标记的摔倒告警，不等 VLM。
    vlm_fallback_to_pose: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_FALLBACK_TO_POSE", "0") == "1"
    )
    # 降级态下探测 VLM 是否恢复的间隔（秒）：全局节流，多个规则/摄像头共享一个节拍，
    # 避免 VLM 持续不可用时被 N 个规则各探一次放大调用量。探测成功即清降级标志。
    vlm_probe_interval_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_VLM_PROBE_INTERVAL_S", "30"))
    )

    # 冷却持久化开关：默认关闭。无论开关，命中冷却都会写入 SQLite（记录完整）；
    # 本开关只决定"启动时是否使用库里的冷却记录"，不影响写入。
    #   0（默认）：worker 重建（配置热更新）时按 rule_id 内存迁移冷却；进程重启不使用库记录。
    #   1：进程重启后从库恢复未到期冷却，避免刷屏重复告警。
    # 故先以 0 记录、后改 1 重启，之前的冷却也能被恢复使用。
    cooldown_persist: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_COOLDOWN_PERSIST", "0") == "1"
    )

    # schedule 规则（窗户/漏水）无变化门控：长周期定时快照在画面完全静止时
    # 仍会每 idle_interval_s 调一次 VLM，属于纯空跑。只对长间隔规则生效，
    # 短间隔快照（< SCHEDULE_GATE_MIN_INTERVAL_S）保持原语义。
    schedule_change_threshold: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_SCHEDULE_CHANGE_THRESHOLD", "0.01"))
    )  # 缩略灰度帧差占比低于此值视为无变化；0=关闭门控
    schedule_gate_min_interval_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_SCHEDULE_GATE_MIN_INTERVAL_S", "60"))
    )
    schedule_max_interval_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_SCHEDULE_MAX_INTERVAL_S", "600"))
    )  # 即使画面一直不变，也最多隔这么久强制复核一次（防渐变漏水被长期漏掉）

    # 采样与帧处理
    frame_width: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_FRAME_WIDTH", "640")))
    jpeg_quality: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_JPEG_QUALITY", "80")))
    ring_max_frames: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_RING_MAX_FRAMES", "300")))
    # P5：全部规则都在 VLM 时，主循环仍按此间隔低频把最新帧放进 ring（不跑 YOLO、
    # 不计入 samples_total），保证 VLM 结束后时序窗口连续、不会留下时间空洞。
    vlm_keepalive_interval_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_VLM_KEEPALIVE_INTERVAL", "1.0"))
    )

    # P1-3 预触发小图缓存：巡检期(默认 5s/帧)太稀，触发瞬间触发前缓冲往往只有一帧。
    # 后台以 prefetch_fps 持续抓小图进独立环形缓冲，触发时用它拼出"触发前"的连续画面。
    # 只对用了 pre_buffer 的 object 规则有意义；关掉后行为完全退回 P1-2。
    prefetch_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_PREFETCH_ENABLED", "1") == "1"
    )
    prefetch_fps: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_PREFETCH_FPS", "4.0")))
    prefetch_width: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_PREFETCH_WIDTH", "320")))

    # C1 分级触发：取帧线程用缩略帧帧差产生廉价运动信号，驱动 motion 模式规则的按需评估。
    # 默认开启；只有存在 trigger_mode=motion 的规则时才真正计算帧差（零多余开销）。
    motion_enabled: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_MOTION_ENABLED", "1") == "1"
    )
    motion_fps: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_MOTION_FPS", "4.0"))
    )  # 帧差检测节拍（复用预取缩略帧，不新增取帧）
    motion_diff_width: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_MOTION_DIFF_WIDTH", "160"))
    )  # 帧差用缩略图宽度，越小越省 CPU

    # 流缓冲延迟：摄像头链路延迟/抖动较大时，先把帧在内存缓冲几秒再送识别，
    # 事件识别相应晚几秒（可接受），换取更稳的取帧与更完整的时序窗口。0 = 关闭。
    stream_buffer_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_STREAM_BUFFER_S", "0"))
    )

    # 长跑稳定性：RTSP 拉流跑几分钟后解码器会累积错误（灰块/卡帧），且不抛异常。
    # 这里控制"什么时候判定连接已坏并重建"，0 = 关闭对应检测。
    # 注意：连接寿命（主动周期重建）已下沉到每路摄像头的 Camera.stream_max_age_s，
    # 管理页可逐路修改；本项仅作为"摄像头对象缺该字段时的兜底默认值"（兼容老数据/假对象），
    # 正常路径下不再起决定作用。要调整某路的周期重建（开启或关闭），请改该摄像头字段而非这里。
    stream_max_age_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_STREAM_MAX_AGE_S", "0"))
    )
    stream_max_consecutive_failures: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_STREAM_MAX_FAILURES", "3"))
    )
    stream_failure_burst: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_STREAM_FAILURE_BURST", "5"))
    )
    stream_failure_window_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_STREAM_FAILURE_WINDOW_S", "60"))
    )
    stream_frozen_timeout_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_STREAM_FROZEN_S", "90"))
    )

    # P1-4 ROI 裁剪：远距离下人框很小，姿态关键点会抖。先把人框外扩裁出 ROI 再检测，
    # 检测坐标映射回原帧后仍按原帧尺寸评分（hip_rel 不能用 ROI 高度算）。
    # 只用于姿态/人脸识别，送 VLM 的仍是全幅窗口（保留环境上下文）。
    roi_enabled: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_ROI_ENABLED", "1") == "1")
    roi_pad: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_ROI_PAD", "1.2")))
    roi_min_gain_ratio: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_ROI_MIN_GAIN", "0.5"))
    )
    # ROI 放大目标边长/最大倍数（原来 face 里硬编码 min_side=256、max_scale=4.0）
    roi_min_side: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_ROI_MIN_SIDE", "256")))
    roi_max_scale: float = Field(default_factory=lambda: float(os.getenv("CAMWATCH_ROI_MAX_SCALE", "4.0")))
    # 增强放大：远景小脸在 ROI 内二次放大，让脸的像素更容易过 min_face_px。
    # 默认开启；关掉即回退到原来的单次 ROI 放大行为。
    roi_face_boost: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_ROI_FACE_BOOST", "1") == "1"
    )
    roi_face_boost_min_side: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_ROI_FACE_BOOST_MIN_SIDE", "192"))
    )
    roi_face_boost_max_scale: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_ROI_FACE_BOOST_MAX_SCALE", "6.0"))
    )
    # 二次放大前，脸框短边小于该像素才值得再放大（避免对清晰大脸做无意义重采样）
    roi_face_boost_trigger_px: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_ROI_FACE_BOOST_TRIGGER_PX", "96"))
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

    # A 组：通知策略全局默认值（摄像头可在自己的 notify_policy 覆盖；None 时沿用这里）。
    # 静默时段高度依赖家庭习惯，全局默认为空（不静默），按摄像头配置即可。
    # 去重窗口全局默认 0（不去重）；摄像头级 dedup_window_s>0 才聚合。
    notify_dedup_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_NOTIFY_DEDUP_S", "0"))
    )
    notify_summary: bool = Field(
        default_factory=lambda: os.getenv("CAMWATCH_NOTIFY_SUMMARY", "0") == "1"
    )

    # G 组：实时预览模式。auto=优先 HLS（网关开启 hls: yes）失败回退快照轮询；
    # hls=只用 HLS；snapshot=保持旧行为（/snapshot JPEG 轮询）。
    preview_mode: str = Field(
        default_factory=lambda: (os.getenv("CAMWATCH_PREVIEW_MODE", "auto") or "auto").strip().lower()
    )
    # HLS 基地址（如 http://192.168.1.10:8888）；留空时前端按当前主机名 + :8888 推导。
    hls_base_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_HLS_BASE_URL", "").strip().rstrip("/")
    )

    # E 组：系统健康告警接口阈值（持续 N 秒才报，避免启动/热更新抖动误报）。
    health_sustain_s: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_HEALTH_SUSTAIN_S", "60"))
    )
    health_disk_warn_ratio: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_HEALTH_DISK_WARN", "0.8"))
    )
    health_disk_critical_ratio: float = Field(
        default_factory=lambda: float(os.getenv("CAMWATCH_HEALTH_DISK_CRITICAL", "0.95"))
    )

    # 服务
    # D11：默认只监听本机，避免家人库/证据图/RTSP 地址直接暴露到局域网；
    # 需要局域网访问时显式设置 CAMWATCH_HOST 并配置 CAMWATCH_API_TOKEN。
    host: str = Field(default_factory=lambda: os.getenv("CAMWATCH_HOST", "127.0.0.1"))
    # 非空时启用令牌鉴权：所有 /api 与 API 文档都要带 Authorization: Bearer <token>
    api_token: str = Field(default_factory=lambda: os.getenv("CAMWATCH_API_TOKEN", ""))
    port: int = Field(default_factory=lambda: int(os.getenv("CAMWATCH_PORT", "8080")))
    auto_start: bool = Field(default_factory=lambda: os.getenv("CAMWATCH_AUTO_START", "1") == "1")
    log_level: str = Field(default_factory=lambda: os.getenv("CAMWATCH_LOG_LEVEL", "INFO"))
    # 日志文件：非空时除终端外也写入该文件；留空则只打印到终端。
    # 默认 data/camwatch.log，可用 CAMWATCH_LOG_FILE 覆盖（相对路径基于工作目录）。
    log_file: str = Field(default_factory=lambda: os.getenv("CAMWATCH_LOG_FILE", "data/camwatch.log"))
    # 日志 rotate（轮转）：
    #   log_max_bytes      单个日志文件超过该字节数就切分为 .1/.2/...；<=0 关闭轮转。
    #   log_backup_count   最多保留的备份个数（不含当前活动文件）；0=不保留备份。
    #   log_total_max_bytes 所有日志文件（活动+备份）总大小上限，超过就删除最老备份；
    #                       <=0 不按总大小清理。轮转/启动时检查，始终保留当前文件。
    log_max_bytes: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_LOG_MAX_BYTES", str(10 * 1024 * 1024)))
    )
    log_backup_count: int = Field(
        default_factory=lambda: int(os.getenv("CAMWATCH_LOG_BACKUP_COUNT", "5"))
    )
    log_total_max_bytes: int = Field(
        default_factory=lambda: int(
            os.getenv("CAMWATCH_LOG_TOTAL_MAX_BYTES", str(50 * 1024 * 1024))
        )
    )

    def model_post_init(self, __context: Any) -> None:
        """Settings 一构造就固化全局时区，避免 only-load 路径遗漏（测试直接实例化也要生效）。"""
        configure_timezone(self.timezone)

    @classmethod
    def load(cls, env_file: str | os.PathLike[str] | None = None) -> "Settings":
        env_path = Path(env_file) if env_file else Path.cwd() / ".env"
        _load_dotenv(env_path)
        s = cls()
        # 确保数据目录存在
        dirs = [os.path.dirname(s.db_path), s.evidence_dir, s.face_dir, s.clips_dir]
        if s.log_file:
            dirs.append(os.path.dirname(s.log_file))
        for d in dirs:
            if d:
                Path(d).mkdir(parents=True, exist_ok=True)
        return s