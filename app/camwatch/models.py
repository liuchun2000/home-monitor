"""领域模型。

设计要点：
- EventRule 是"业务事件"的全部可配置参数，尤其两阶段采样周期与时序窗口。
- Camera 绑定一个 Space，并通过 rules 声明该摄像头启用哪些事件规则（可带参数覆盖）。
- 运行时状态单独建模，不入库语义，供管理页实时展示。
"""

from __future__ import annotations

import uuid
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from .timeutil import now_iso, to_local_iso  # noqa: F401  now_iso 重新导出，兼容旧 import


# --------------------------------------------------------------------------- helpers
def new_id() -> str:
    return uuid.uuid4().hex[:12]


class _TimeLocalized(BaseModel):
    """读入模型时把存储的时间字段统一转成配置时区。

    - 新对象由 ``default_factory=now_iso`` 生成，本就是配置时区，validator 幂等；
    - 从库里读到的历史 UTC 串（``+00:00``）在此转成配置时区后再展示；
    - ``check_fields=False``：基类字段集合不同，缺失字段由 pydantic 跳过。
    """

    @field_validator("created_at", "updated_at", "ts", "event_ts", "created_ts", mode="before", check_fields=False)
    @classmethod
    def _localize_time_fields(cls, value: Any) -> Any:
        return to_local_iso(value)


# 规则初始化信息（默认 VLM 契约 / 提示词 / 预置规则）统一在 rule_specs.py 维护。
# 这里仅 re-export 保持既有 import 路径兼容，避免两处定义漂移。
from .rule_specs import DEFAULT_PROMPT, DEFAULT_VLM_SCHEMA  # noqa: E402

# --------------------------------------------------------------------------- 采样参数边界
# 硬边界只拦"必然出错"的值，业务建议区间另见 docs/USER_GUIDE.md §6.2 与管理页提示。
# 下限刻意很小（0.01）而非业务建议值：测试与压测会用极小周期加速；真正的忙等根源是 <=0
# （主循环 wait=max(due-now,0)，周期为 0 时 wait 恒 0 → CPU 空转），这里硬性拦掉。
IDLE_INTERVAL_MIN_S, IDLE_INTERVAL_MAX_S = 0.01, 3600.0
ACTIVE_INTERVAL_MIN_S, ACTIVE_INTERVAL_MAX_S = 0.01, 60.0
PRE_BUFFER_MIN_S, PRE_BUFFER_MAX_S = 0.0, 300.0
WINDOW_MIN_S, WINDOW_MAX_S = 0.0, 3600.0
VLM_MAX_FRAMES_MIN, VLM_MAX_FRAMES_MAX = 1, 32
COOLDOWN_MIN_S, COOLDOWN_MAX_S = 0.0, 86400.0
POSE_CONFIRM_MIN_S, POSE_CONFIRM_MAX_S = 0.0, 60.0
CONFIDENCE_MIN, CONFIDENCE_MAX = 0.0, 1.0
# 每路摄像头独立的 RTSP 连接寿命：0 = 关闭周期重建（一直用同一条连接），
# 正数 = 到期在巡检期主动重建以清除累积解码错误。默认 0（关闭周期重建），
# 这样库里没有该字段的老摄像头读出来就是 0，一直沿用同一条连接。
STREAM_MAX_AGE_MIN_S, STREAM_MAX_AGE_MAX_S = 0.0, 86400.0
STREAM_MAX_AGE_DEFAULT_S = 0.0


# --------------------------------------------------------------------------- enums
class TriggerMode(str, Enum):
    OBJECT = "object"        # YOLO 命中关联物后才加密采样并送 VLM
    SCHEDULE = "schedule"    # 无关联物的事件(如窗户)，纯定时快照送 VLM
    MOTION = "motion"        # C1：廉价运动信号驱动的按需评估（门控同 OBJECT）


class PipelineState(str, Enum):
    STOPPED = "stopped"
    CONNECTING = "connecting"
    IDLE = "idle"            # 巡检采样
    TRIGGERED = "triggered"  # 命中关联物，加密采样中
    VLM = "vlm"              # 正在请求 VLM
    COOLDOWN = "cooldown"    # 判定后冷却
    ERROR = "error"


class ReviewStatus(str, Enum):
    """候选事件的复核状态（Incident.review_status，同时兼容旧 evidence 副本）。"""
    CONFIRMED = "confirmed"          # VLM 复核确认，升级为正式事件
    FALSE_POSITIVE = "false_positive"  # VLM 复核否定，先发的候选为误报
    PENDING = "pending"              # 候选已发、VLM 复核中
    COARSE_ONLY = "coarse_only"      # 粗判本地记录、不告警，待 VLM 复核后才决定是否升级
    FAILED = "failed"                # VLM 确定性失败/重试耗尽，未能复核
    SUPERSEDED = "superseded"        # 被新一轮候选取代（竞态修复：旧候选不再悬挂）
    POSE_FALLBACK = "pose_fallback"  # VLM 不可用，摔倒退化为姿态几何判定（告警照发，人工复核）


# 运动检测边界
MOTION_HOLD_MIN_S, MOTION_HOLD_MAX_S = 0.1, 120.0
MOTION_THRESHOLD_MIN, MOTION_THRESHOLD_MAX = 0.001, 1.0


# --------------------------------------------------------------------------- notification policy
class QuietWindow(BaseModel):
    """摄像头级静默时段（摄像头本地时区 = 全局配置时区，默认 Asia/Shanghai）。

    - start/end: "HH:MM" 24 小时制；start==end 视为无效（不生效）。
    - days: 星期列表，0=周一 … 6=周日；空列表 = 每天。
    - allow_critical: 静默期内 critical 事件是否穿透（默认放行）。
    """
    start: str
    end: str
    days: list[int] = Field(default_factory=list)
    allow_critical: bool = True

    @field_validator("start", "end")
    @classmethod
    def _check_hhmm(cls, value: str) -> str:
        try:
            hh, mm = value.split(":")
            if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError(f"静默时段必须是 HH:MM 格式，收到 {value!r}")
        return value

    @field_validator("days")
    @classmethod
    def _check_days(cls, value: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in value):
            raise ValueError("星期取值必须是 0(周一)..6(周日)")
        return value


class NotificationPolicy(BaseModel):
    """摄像头级通知策略：静默时段 + 告警去重/聚合。

    - enabled=False 或摄像头该字段为 None（沿用全局默认）时均为"老行为"：事件照发。
    - 静默期不补发（已确认取舍）：窗口内事件照常落库、只记 suppressed 计数，
      时段结束不发历史消息。
    - 去重按 (camera, scope, type) 窗口计数，窗口内首条放行、后续累计；
      summary_notify=True 时窗口结束补一条"同类 N 条"摘要（默认关，属去重聚合而非静默补发）。
    """
    enabled: bool = True
    quiet_windows: list[QuietWindow] = Field(default_factory=list)
    dedup_window_s: float = 0.0    # 0 = 不去重
    dedup_scope: str = "rule"      # rule | type | camera
    summary_notify: bool = False

    @field_validator("dedup_window_s")
    @classmethod
    def _check_dedup_window(cls, value: float) -> float:
        if value < 0:
            raise ValueError("dedup_window_s 不能为负")
        return value

    @field_validator("dedup_scope")
    @classmethod
    def _check_scope(cls, value: str) -> str:
        if value not in ("rule", "type", "camera"):
            raise ValueError("dedup_scope 必须是 rule / type / camera")
        return value


# --------------------------------------------------------------------------- space
class SpaceBase(_TimeLocalized):
    name: str
    description: str = ""


class Space(SpaceBase):
    id: str = Field(default_factory=new_id)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


# --------------------------------------------------------------------------- event rule
class EventRuleBase(_TimeLocalized):
    name: str
    description: str = ""
    enabled: bool = True

    # 触发方式
    trigger_mode: TriggerMode = TriggerMode.OBJECT
    trigger_classes: list[str] = Field(default_factory=list)   # YOLO 关联物, e.g. ["person"]
    object_min_confidence: float = Field(
        default=0.35, ge=CONFIDENCE_MIN, le=CONFIDENCE_MAX
    )  # YOLO 关联物最低置信度

    # 两阶段采样（核心）
    idle_interval_s: float = Field(
        default=5.0, ge=IDLE_INTERVAL_MIN_S, le=IDLE_INTERVAL_MAX_S
    )  # 巡检期：未命中关联物时，每 N 秒取一帧
    active_interval_s: float = Field(
        default=0.3, ge=ACTIVE_INTERVAL_MIN_S, le=ACTIVE_INTERVAL_MAX_S
    )  # 触发期：命中后，每 N 秒取一帧（加密）
    pre_buffer_s: float = Field(
        default=1.0, ge=PRE_BUFFER_MIN_S, le=PRE_BUFFER_MAX_S
    )  # 取数窗口包含触发前 N 秒的帧
    window_s: float = Field(
        default=3.0, ge=WINDOW_MIN_S, le=WINDOW_MAX_S
    )  # 触发后继续采样 N 秒，构成送 VLM 的时序窗口
    vlm_max_frames: int = Field(
        default=6, ge=VLM_MAX_FRAMES_MIN, le=VLM_MAX_FRAMES_MAX
    )  # 窗口里最多取 N 帧送 VLM（均匀抽样）

    # VLM 判定
    vlm_prompt: str = DEFAULT_PROMPT
    vlm_schema: dict[str, Any] = Field(default_factory=lambda: dict(DEFAULT_VLM_SCHEMA))
    verdict_key: str = "is_event"       # VLM JSON 中判定事件的字段
    verdict_value: Any = True           # 该字段等于此值视为事件命中
    confidence_key: str = "confidence"
    confidence_threshold: float = Field(
        default=0.6, ge=CONFIDENCE_MIN, le=CONFIDENCE_MAX
    )  # VLM 置信度阈值

    cooldown_s: float = Field(
        default=10.0, ge=COOLDOWN_MIN_S, le=COOLDOWN_MAX_S
    )  # 一次判定后的冷却，防重复
    severity: str = "high"              # info/low/medium/high/critical
    save_evidence: bool = True          # 是否把窗口关键帧存为证据图

    # ---- P1 确定性初筛（默认关闭，保持与既有规则兼容）----
    # 摔倒：用姿态几何判断"有没有倒地"，确认后才加密采样送 VLM，
    #       避免"看到人就把 VLM 叫起来"导致的延迟与误报。
    use_pose: bool = False
    pose_fall_threshold: float = Field(
        default=0.6, ge=CONFIDENCE_MIN, le=CONFIDENCE_MAX
    )  # 单帧倒地分阈值（0~1）
    pose_confirm_s: float = Field(
        default=1.5, ge=POSE_CONFIRM_MIN_S, le=POSE_CONFIRM_MAX_S
    )  # 连续倒地多少秒才算确认，过滤走过/坐下的一两帧

    # 陌生人：用人脸库比对把"家人"先排除掉，只把确认非家人的画面送 VLM。
    use_face: bool = False
    face_threshold: float = Field(
        default=0.45, ge=CONFIDENCE_MIN, le=CONFIDENCE_MAX
    )  # 余弦相似度阈值，低于此值视为陌生人
    # 人脸短边下限(px)：低于此值的脸不参与比对。None=沿用上一级（摄像头未设→规则未设→全局）。
    # 三级覆盖：全局 CAMWATCH_FACE_MIN_PX → 规则 face_min_px → 摄像头 overrides，
    # 逐级以更精确者为准（可放宽可收紧）。机位差异大：顶装俯拍脸小调低、通道平拍脸大抬高。
    face_min_px: int | None = Field(default=None, ge=4, le=4000)
    # 家人库为空时：是否把检出的人脸直接视为陌生人并放行告警。
    # 默认 True——没有家人库就等于没有已知家人，出现人即陌生人；
    # 关掉后沿用旧的"库空跳过"保守行为（宁可放过，不误报）。仅 use_face=True 时有意义。
    face_empty_as_stranger: bool = True
    # 以人脸比对为最终裁决：开启后陌生人规则不再调用 VLM，人脸判 stranger 即直接告警，
    # 家人/不确定均不告警（"三档都以人脸为准"）。默认关闭=沿用三档分区 + VLM 复核。
    # 仅 use_face=True、且人脸组件可用时有意义；组件不可用时自动退回 VLM（D3）。
    face_authoritative: bool = False

    # ---- C1 分级触发（默认关闭，保持既有巡检行为）----
    # trigger_mode=motion 时，取帧线程用缩略帧帧差产生廉价运动信号：
    # 运动期把 IDLE 评估节拍从 idle_interval_s 提到 active_interval_s（高频发现），
    # 运动信号消失后退回 idle_interval_s 兜底（静止倒地仍能被巡检到）。
    motion_hold_s: float = Field(
        default=8.0, ge=MOTION_HOLD_MIN_S, le=MOTION_HOLD_MAX_S
    )  # 一次运动信号保持多久算"运动期"，应覆盖"持续确认+窗口"时长
    motion_threshold: float = Field(
        default=0.02, ge=MOTION_THRESHOLD_MIN, le=MOTION_THRESHOLD_MAX
    )  # 缩略帧灰度差像素占比阈值，超过即判定有运动

    # ---- C2 候选先行告警（默认关闭，保持既有"VLM 命中才落库"行为）----
    # 开启后：P1 门控通过即落库并发一条 candidate 事件（<3s），VLM 返回后
    # 命中→升级 confirmed、未命中→标记 false_positive（先发的通知不撤回）。
    candidate_first: bool = False
    # 候选事件是否对外告警：True=门控通过即告警（晚到 VLM 复核只更新状态）；
    # False=粗判只落本地记录(coarse_only)、不告警，VLM 命中后才升级正式事件并补发告警、
    # 未命中则静默标记误报（彻底消除"误报通知无法撤回"的痛点）。
    # 仅 candidate_first=True 时有意义。
    candidate_notify: bool = True

    @field_validator("verdict_value", mode="before")
    @classmethod
    def _coerce_verdict_value(cls, value: Any) -> Any:
        """前端用文本框传 true/false/1/0，统一归一成布尔，避免字符串永远不命中。"""
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("true", "1", "yes", "是", "命中"):
                return True
            if low in ("false", "0", "no", "否", "未命中"):
                return False
        return value

    @model_validator(mode="after")
    def _check_vlm_contract(self) -> "EventRuleBase":
        """P2：判定字段 / 置信字段必须与 vlm_schema 声明一致。

        之前前端能改 verdict_key，但 VLM 仍被要求输出 is_event/confidence，
        改完就永远不命中且无任何提示。这里在保存时拦住明显错配的配置。
        """
        props = self.vlm_schema.get("properties") if isinstance(self.vlm_schema, dict) else None
        if isinstance(props, dict) and props:
            if self.verdict_key not in props:
                raise ValueError(
                    f"判定字段 {self.verdict_key} 不在 vlm_schema.properties 中"
                    f"（可用: {', '.join(props)}）"
                )
            if self.confidence_key not in props:
                raise ValueError(
                    f"置信字段 {self.confidence_key} 不在 vlm_schema.properties 中"
                    f"（可用: {', '.join(props)}）"
                )
            typ = (props.get(self.verdict_key) or {}).get("type")
            if typ == "boolean" and not isinstance(self.verdict_value, bool):
                raise ValueError(
                    f"判定字段 {self.verdict_key} 是 boolean，verdict_value 应为 true/false"
                )
        return self

    @model_validator(mode="after")
    def _check_sampling_relations(self) -> "EventRuleBase":
        """跨字段硬约束：只拦必然导致窗口失效的组合。

        - OBJECT / MOTION 模式靠时序窗口判定，window_s 必须 > 0（SCHEDULE 单帧快照例外）。
        - 加密采样要能攒出多帧，active_interval_s 必须 < window_s。
          否则窗口只有 1~2 帧，VLM 看不到"从直立到倒地"的过程（见 ASSESSMENT §6）。
        pose_confirm_s 与 idle 节拍的耦合属于性能/延迟问题，不做硬约束（C1 用运动信号
        把 IDLE 节拍动态提到高频来缓解），仅在文档与管理页提示。
        """
        if self.trigger_mode in (TriggerMode.OBJECT, TriggerMode.MOTION) and self.window_s <= 0:
            raise ValueError(
                "object/motion 模式要求 window_s > 0（否则窗口退化为单帧）："
                "单帧快照类事件请改用 trigger_mode=schedule"
            )
        if self.window_s > 0 and self.active_interval_s >= self.window_s:
            raise ValueError(
                f"active_interval_s({self.active_interval_s}) 必须小于 "
                f"window_s({self.window_s})，否则窗口只有 1 帧、VLM 无时序可判"
            )
        return self


class EventRule(EventRuleBase):
    id: str = Field(default_factory=new_id)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


# --------------------------------------------------------------------------- camera
class OnvifDeviceInfo(BaseModel):
    """通过 ONVIF GetDeviceInformation（带鉴权）读到的设备静态信息。

    作为 Camera.onvif_info 存进 cameras.data JSON 列，无需 SQLite migration；
    与拉流配置解耦，不影响识别管道签名。
    """
    manufacturer: str = ""
    model: str = ""
    serial_number: str = ""
    firmware_version: str = ""
    hardware_id: str = ""
    xaddr: str = ""
    fetched_at: str = ""


class CameraRule(BaseModel):
    """摄像头启用的规则，可对该摄像头覆盖规则参数。"""
    rule_id: str
    enabled: bool = True
    overrides: dict[str, Any] = Field(default_factory=dict)


class CameraBase(_TimeLocalized):
    space_id: str
    name: str
    pull_url: str = ""          # 应用拉流地址：mediamtx 的 rtsp://... 或外部流/文件/设备
    ingest_path: str = ""       # 推流路径提示，如 cam1（摄像头应推到 mediamtx/<ingest_path>）
    source_type: str = "mediamtx"  # mediamtx / direct / file / device（仅用于界面提示）
    enabled: bool = True
    # 单路流的最大连接寿命（秒）：到期限在巡检期主动重建，清除累积解码错误。
    # 默认 0 = 关闭周期重建，一直沿用同一条连接；正数才按寿命到期在巡检期主动重建。
    # 每路视频质量不同，按摄像头独立配置；上限 1 天防误填。
    stream_max_age_s: float = Field(
        default=STREAM_MAX_AGE_DEFAULT_S, ge=STREAM_MAX_AGE_MIN_S, le=STREAM_MAX_AGE_MAX_S
    )
    # 阶段1：跨帧身份跟踪开关的按摄像头覆盖（三态）。
    #   None  = 沿用全局 settings.track_enabled（Web UI 默认选项）；
    #   True  = 本路强制开启，忽略全局；
    #   False = 本路强制关闭，忽略全局。
    # 默认不开由两层默认共同保证：本字段默认 None + 全局 Settings.track_enabled 默认 0。
    # 因此新增/未配置的摄像头不会建锚、不走 ByteTrack，行为与改造前逐帧判定一致；
    # 只有显式把本字段设为 True，或全局开启且本字段为 None 时才会启用。
    # 配置入口在 Web UI 摄像头编辑弹窗的「高级配置」（默认收起）。
    track_enabled: bool | None = None
    # A 组：摄像头级通知策略（静默 / 去重）。None = 沿用 Settings.default_notify_policy；
    # 以嵌套模型存进 cameras.data JSON 列，无需 SQLite migration。
    notify_policy: NotificationPolicy | None = None
    # ONVIF 设备信息（点击「设备信息」按钮带鉴权获取并缓存，供发现列表复用）
    onvif_info: OnvifDeviceInfo | None = None
    # 1.5：按摄像头覆盖组件实现（{kind: impl}；kind 见 camwatch.overrides.OVERRIDABLE_KINDS，
    # 如 {"stream": "acme"}）。未配置的 kind 回退全局 CAMWATCH_<KIND>_IMPL；保存后因进入
    # Supervisor 签名而自动重建该路 worker（L1 热生效）。
    component_overrides: dict[str, str] = Field(default_factory=dict)
    rules: list[CameraRule] = Field(default_factory=list)


class Camera(CameraBase):
    id: str = Field(default_factory=new_id)
    status: str = PipelineState.STOPPED.value
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


# --------------------------------------------------------------------------- incident annotation (B)
class AnnotationLabel(str, Enum):
    """人工标注状态（与 C2 的机器复核 review_status 语义分离）。"""
    UNREVIEWED = "unreviewed"          # 未标注（默认）
    CONFIRMED = "confirmed"            # 人工确认是真事件
    FALSE_POSITIVE = "false_positive"  # 人工判定误报
    IGNORED = "ignored"                # 看到了但不需要处理
    NEEDS_REVIEW = "needs_review"      # 存疑，待复盘


class AnnotationEvent(BaseModel):
    """标注时间线的一条（谁在何时改成了什么）。"""
    label: str = AnnotationLabel.UNREVIEWED.value
    reason: str = ""
    actor: str = ""
    ts: str = Field(default_factory=now_iso)


class IncidentAnnotation(BaseModel):
    """事件的人工标注：状态 + 说明 + 处理人 + 完整历史。

    - label 取值见 AnnotationLabel；reason 写入时同步到 Incident.note（兼容旧客户端）。
    - history 保留每次变更，供时间线与后续评估/难例回归使用。
    """
    label: str = AnnotationLabel.UNREVIEWED.value
    reason: str = ""
    actor: str = ""
    annotated_ts: str = ""
    history: list[AnnotationEvent] = Field(default_factory=list)


# --------------------------------------------------------------------------- evaluation (H)
class MissReportKind(str, Enum):
    """漏报报告类型：missed=这段时间有异常但系统没报；no_event_interval=这段时间本不该有告警（负样本区间）。"""
    MISSED = "missed"
    NO_EVENT_INTERVAL = "no_event_interval"


class MissReportBase(_TimeLocalized):
    camera_id: str
    rule_id: str = ""
    start_ts: str
    end_ts: str
    kind: str = MissReportKind.MISSED.value
    reason: str = ""
    created_by: str = ""
    created_ts: str = Field(default_factory=now_iso)

    @field_validator("start_ts", "end_ts", mode="before")
    @classmethod
    def _localize_bounds(cls, value: Any) -> Any:
        return to_local_iso(value)


class MissReport(MissReportBase):
    id: str = Field(default_factory=new_id)


# --------------------------------------------------------------------------- incident
class IncidentBase(_TimeLocalized):
    camera_id: str
    space_id: str = ""
    rule_id: str
    incident_type: str
    severity: str
    title: str
    detail: str = ""
    note: str = ""  # 用户事后添加的事件备注，与 VLM 原始判定依据分开保存
    # B 组：人工标注（状态+说明）。note 保留兼容；读取时若 annotation 为空但 note 非空，
    # 视为 unreviewed + reason=note（见下方 model_validator）。
    annotation: IncidentAnnotation | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    frame_path: str = ""
    # D1/D2：事件触发录像片段（相对 clips_dir 的路径，如 <camera_id>/<incident_id>.mp4）
    # 与片段元数据（pre/post/fps/frames/codec/size_bytes/时间对齐等）。无片段时为空。
    clip_path: str = ""
    clip_meta: dict[str, Any] = Field(default_factory=dict)
    # P4：ts 保留作"事发时刻"（由窗口首帧墙钟推算），created_ts 是结论落库时刻。
    # 排队延迟下两者可差 15~120s，过去只有一个 ts 且取 now_iso()，无法区分。
    ts: str = Field(default_factory=now_iso)
    event_ts: str = ""
    created_ts: str = ""
    # C2 增强：候选粗判一等字段（旧实现只在 evidence 里放 review_status）。
    # 默认 False/空，保证旧数据和普通事件读到的是一致视图。
    is_candidate: bool = False
    review_status: str = ""
    coarse_notified: bool = False    # 粗判是否已对外告警（candidate_notify 决定）

    @model_validator(mode="after")
    def _normalize_legacy_note(self) -> "IncidentBase":
        """旧数据只有 note：读取时补一个 unreviewed 标注视图，notes 不丢。"""
        if self.annotation is None and self.note and self.note.strip():
            self.annotation = IncidentAnnotation(
                label=AnnotationLabel.UNREVIEWED.value, reason=self.note.strip()
            )
        return self


class Incident(IncidentBase):
    id: str = Field(default_factory=new_id)


# --------------------------------------------------------------------------- watch zone (M5)
ZONE_KINDS = ("region", "window", "water_leak")
ZONE_POINTS_MIN = 3
ZONE_POINTS_MAX = 32


def zone_bbox(points: list[list[float]]) -> tuple[float, float, float, float]:
    """归一化多边形点集 → 外接矩形 (x1, y1, x2, y2)，坐标均夹在 0~1。"""
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return max(0.0, min(xs)), max(0.0, min(ys)), min(1.0, max(xs)), min(1.0, max(ys))


def _polygon_area(points: list[list[float]]) -> float:
    area = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


class WatchZoneBase(_TimeLocalized):
    """空间级关注区域（M5）：归一化多边形，供该空间内摄像头按绑定裁剪后送 VLM。"""
    space_id: str
    name: str
    description: str = ""
    kind: str = "region"
    points: list[list[float]] = Field(default_factory=list)
    enabled: bool = True

    @field_validator("space_id")
    @classmethod
    def _check_zone_space(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("space_id 不能为空")
        return value

    @field_validator("name")
    @classmethod
    def _check_zone_name(cls, value: str) -> str:
        value = (value or "").strip()
        if not value or len(value) > 64:
            raise ValueError("区域名称需为 1~64 个字符")
        return value

    @field_validator("kind")
    @classmethod
    def _check_zone_kind(cls, value: str) -> str:
        value = (value or "region").strip().lower()
        if value not in ZONE_KINDS:
            raise ValueError(f"区域类型必须是 {' / '.join(ZONE_KINDS)}")
        return value

    @field_validator("points")
    @classmethod
    def _check_zone_points(cls, value: Any) -> list[list[float]]:
        if not isinstance(value, list) or not (ZONE_POINTS_MIN <= len(value) <= ZONE_POINTS_MAX):
            raise ValueError(f"区域多边形需 {ZONE_POINTS_MIN}~{ZONE_POINTS_MAX} 个点")
        out: list[list[float]] = []
        for item in value:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("区域每个点须为 [x, y]（归一化 0~1）")
            try:
                x, y = float(item[0]), float(item[1])
            except (TypeError, ValueError) as exc:
                raise ValueError("区域坐标必须是数字") from exc
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                raise ValueError("区域坐标须归一化到 0~1")
            out.append([round(x, 5), round(y, 5)])
        if _polygon_area(out) <= 1e-6:
            raise ValueError("区域多边形面积不能为 0")
        return out


class WatchZone(WatchZoneBase):
    id: str = Field(default_factory=new_id)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ZoneBindingBase(_TimeLocalized):
    """绑定：把某个空间区域应用到指定摄像头的指定规则（一条规则一路最多绑定一个区域）。"""
    zone_id: str
    camera_id: str
    rule_id: str
    enabled: bool = True

    @field_validator("zone_id", "camera_id", "rule_id")
    @classmethod
    def _check_zone_ref(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("zone_id / camera_id / rule_id 不能为空")
        return value


class ZoneBinding(ZoneBindingBase):
    id: str = Field(default_factory=new_id)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ZoneState(_TimeLocalized):
    """规则状态持久化（M5）：schedule 规则最近一次判定结果，跨 worker 重建/进程重启保留。"""
    camera_id: str
    rule_id: str
    zone_id: str = ""
    last_verdict: bool | None = None
    last_ts: str = ""
    updated_at: str = Field(default_factory=now_iso)

    @field_validator("camera_id", "rule_id")
    @classmethod
    def _check_state_ref(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("camera_id / rule_id 不能为空")
        return value


# --------------------------------------------------------------------------- sensor fusion (M6)
# 外部传感器（水浸/门窗）：经 MQTT 订阅或 HTTP 接口输入，持久化最新状态与历史事件；
# 与绑定同一空间区域的 schedule 规则（窗户/漏水）融合：传感器确认触发立即复核，
# VLM 未命中但传感器 active 时按传感器结论判定为事件，二者冲突时保留事件并标注。
SENSOR_KINDS = ("water_leak", "window")
SENSOR_ZONE_KINDS = {"water_leak": "water_leak", "window": "window"}
SENSOR_STATES: dict[str, tuple[str, ...]] = {
    "water_leak": ("wet", "dry"),
    "window": ("open", "closed"),
}
SENSOR_ACTIVE_STATES = {"water_leak": ("wet",), "window": ("open",)}
SENSOR_EVENT = "sensor"


def sensor_state_active(kind: str, state: str) -> bool:
    """传感器状态是否表示「异常/触发」：水浸 wet、门窗 open 为 active。"""
    return state in SENSOR_ACTIVE_STATES.get(kind, ())


class SensorReadingBase(_TimeLocalized):
    """一条传感器读数/事件输入（HTTP 与 MQTT 共用形状）。"""
    space_id: str
    sensor_id: str
    kind: str = "water_leak"
    state: str = "dry"
    zone_id: str = ""
    source: str = "http"
    ts: str = Field(default_factory=now_iso)

    @field_validator("space_id", "sensor_id")
    @classmethod
    def _check_sensor_ref(cls, value: str, info: Any) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError(f"{info.field_name} 不能为空")
        if info.field_name == "sensor_id" and len(value) > 64:
            raise ValueError("sensor_id 最长 64 字符")
        return value

    @field_validator("zone_id")
    @classmethod
    def _check_sensor_zone(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("kind")
    @classmethod
    def _check_sensor_kind(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if value not in SENSOR_KINDS:
            raise ValueError(f"传感器类型必须是 {' / '.join(SENSOR_KINDS)}")
        return value

    @field_validator("state")
    @classmethod
    def _check_sensor_state(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if not value:
            raise ValueError("传感器状态不能为空")
        return value

    @field_validator("source")
    @classmethod
    def _check_sensor_source(cls, value: str) -> str:
        return ((value or "http").strip().lower() or "http")[:32]

    @model_validator(mode="after")
    def _check_sensor_kind_state(self) -> "SensorReadingBase":
        options = SENSOR_STATES.get(self.kind, ())
        if self.state not in options:
            raise ValueError(
                f"传感器类型 {self.kind} 的状态必须是 {' / '.join(options)}，实际 {self.state!r}"
            )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def active(self) -> bool:
        return sensor_state_active(self.kind, self.state)


class SensorEvent(SensorReadingBase):
    """传感器历史事件（sensor_events 表；不可变审计记录）。"""
    id: str = Field(default_factory=new_id)


class SensorState(_TimeLocalized):
    """每个（空间, 传感器）的最新状态（sensor_states 表，主键 space_id + sensor_id）。"""
    space_id: str
    sensor_id: str
    zone_id: str = ""
    kind: str = "water_leak"
    state: str = "dry"
    source: str = "http"
    last_ts: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

    @field_validator("space_id", "sensor_id")
    @classmethod
    def _check_sensor_state_ref(cls, value: str) -> str:
        value = (value or "").strip()
        if not value:
            raise ValueError("space_id / sensor_id 不能为空")
        return value

    @field_validator("kind")
    @classmethod
    def _check_state_kind(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if value not in SENSOR_KINDS:
            raise ValueError(f"传感器类型必须是 {' / '.join(SENSOR_KINDS)}")
        return value

    @field_validator("state")
    @classmethod
    def _check_state_value(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if not value:
            raise ValueError("传感器状态不能为空")
        return value

    @model_validator(mode="after")
    def _check_state_vocab(self) -> "SensorState":
        options = SENSOR_STATES.get(self.kind, ())
        if self.state not in options:
            raise ValueError(
                f"传感器类型 {self.kind} 的状态必须是 {' / '.join(options)}，实际 {self.state!r}"
            )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def active(self) -> bool:
        return sensor_state_active(self.kind, self.state)


# --------------------------------------------------------------------------- pet presence (M4)
# 宠物丢失跨摄像头状态机：按「空间 + 物种」归组（边界约定），个体区分通过 reid_key +
# 可选 re-ID 插件返回的 identity；状态机未知→在家→丢失→在家（回到）。
PET_STATE_UNKNOWN = "unknown"
PET_STATE_HOME = "home"
PET_STATE_LOST = "lost"
PET_STATES = (PET_STATE_UNKNOWN, PET_STATE_HOME, PET_STATE_LOST)
PET_EVENT_LOST = "pet_lost"
PET_EVENT_RETURNED = "pet_returned"
PET_EVENT_TYPES = (PET_EVENT_LOST, PET_EVENT_RETURNED)
PET_LOST_AFTER_MIN_S, PET_LOST_AFTER_MAX_S = 0.0, 604800.0  # 0~7 天


def _clean_species(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        raise ValueError("物种不能为空（如 cat / dog）")
    if len(text) > 32:
        raise ValueError("物种名过长（最多 32 字符）")
    return text


class PetProfileBase(_TimeLocalized):
    """宠物档案：归属某个空间与物种；同空间同物种默认视为同一只（按物种归组）。

    - ``reid_key`` 非空时表示个体身份键：识别到 identity 时只匹配该键的档案；
    - ``lost_after_s`` 为空时沿用全局 ``CAMWATCH_PET_LOST_AFTER_S``。
    """
    space_id: str
    name: str
    species: str = "cat"
    description: str = ""
    enabled: bool = True
    lost_after_s: float | None = Field(
        default=None, ge=PET_LOST_AFTER_MIN_S, le=PET_LOST_AFTER_MAX_S
    )
    reid_key: str = ""

    @field_validator("name")
    @classmethod
    def _check_pet_name(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("宠物名称不能为空")
        if len(text) > 64:
            raise ValueError("宠物名称过长（最多 64 字符）")
        return text

    @field_validator("species", mode="before")
    @classmethod
    def _check_pet_species(cls, value: Any) -> str:
        return _clean_species(value)

    @field_validator("reid_key", mode="before")
    @classmethod
    def _check_reid_key(cls, value: Any) -> str:
        text = str(value or "").strip().lower()
        return text[:64]


class PetProfile(PetProfileBase):
    id: str = Field(default_factory=new_id)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class PetStateBase(_TimeLocalized):
    """宠物当前存在状态（持久化在 pet_states，每个档案一条）。"""
    pet_id: str
    space_id: str = ""
    state: str = PET_STATE_UNKNOWN
    last_seen_ts: str = ""
    last_seen_camera_id: str = ""
    last_seen_incident_id: str = ""
    last_seen_identity: str = ""
    lost_since_ts: str = ""

    @field_validator("state")
    @classmethod
    def _check_pet_state(cls, value: str) -> str:
        if value not in PET_STATES:
            raise ValueError(f"未知宠物状态 {value!r}，可选: {', '.join(PET_STATES)}")
        return value

    @field_validator("last_seen_ts", "lost_since_ts", mode="before")
    @classmethod
    def _localize_pet_seen(cls, value: Any) -> Any:
        return to_local_iso(value)


class PetState(PetStateBase):
    updated_at: str = Field(default_factory=now_iso)


class PetEvent(_TimeLocalized):
    """状态转换事件记录（pet_lost / pet_returned），同步经 EventBus 派发。"""
    id: str = Field(default_factory=new_id)
    pet_id: str
    space_id: str = ""
    event_type: str = PET_EVENT_LOST
    camera_id: str = ""
    state: str = PET_STATE_LOST
    last_seen_ts: str = ""
    lost_after_s: float = 0.0
    ts: str = Field(default_factory=now_iso)
    detail: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_type")
    @classmethod
    def _check_event_type(cls, value: str) -> str:
        if value not in PET_EVENT_TYPES:
            raise ValueError(f"未知宠物事件类型 {value!r}，可选: {', '.join(PET_EVENT_TYPES)}")
        return value


class PetObservation(_TimeLocalized):
    """一条宠物被看到的观测（由 pet_appear 事件派生、re-ID 插件或手动接口提交）。"""
    space_id: str = ""
    camera_id: str = ""
    species: str = "cat"
    identity: str = ""
    ts: str = ""
    incident_id: str = ""
    rule_id: str = ""

    @field_validator("species", mode="before")
    @classmethod
    def _check_obs_species(cls, value: Any) -> str:
        return _clean_species(value)

    @field_validator("identity", mode="before")
    @classmethod
    def _check_obs_identity(cls, value: Any) -> str:
        return str(value or "").strip().lower()[:64]


# --------------------------------------------------------------------------- runtime status
class CameraStatus(BaseModel):
    camera_id: str
    camera_name: str = ""
    state: PipelineState = PipelineState.STOPPED
    active_rule: str = ""
    message: str = ""
    samples_total: int = 0
    yolo_hits: int = 0
    prefetch_frames: int = 0     # P1-3：后台预取的小图帧数（不含 YOLO 采样帧）
    vlm_calls: int = 0
    vlm_inflight: int = 0    # P1：当前在途 VLM 请求数（vlm_calls 只在完成后 +1）
    vlm_errors: int = 0      # VLM 请求失败累计次数（含超时、连接失败、JSON 解析失败）
    degraded: bool = False   # 最近一次 VLM 请求是否失败：供 /api/status 显示明确降级态
    incidents: int = 0
    candidates_sent: int = 0   # C2：先行发出的候选事件累计数
    reviews_done: int = 0      # C2：VLM 复核完成的候选事件数
    false_positives: int = 0   # C2：复核判定为误报的候选事件数
    vlm_retries: int = 0       # 块①：瞬态错误的有限重试次数
    vlm_hard_failures: int = 0 # 块①：确定性错误/重试耗尽，未复核即失败的次数
    pose_fallback_events: int = 0  # VLM 失败降级为姿态判定的告警次数
    pose_fallback_active: bool = False  # 是否有规则正处于姿态降级态
    vlm_probes: int = 0        # 降级态下探测 VLM 是否恢复的次数
    last_sample_ts: float = 0.0
    last_error: str = ""
    # 长跑稳定性观察：连接重建次数/原因/当前连接寿命，便于判断"是不是靠重连在续命"
    stream_reconnects: int = 0
    stream_reconnect_reason: str = ""
    stream_opened_age_s: float = 0.0
    # 单 RTSP 连接观测：始终只有一条连接，识别线程消费共享最新帧。
    rtsp_connections: int = 1
    decoded_frames: int = 0
    dropped_frames: int = 0
    decoded_fps: float = 0.0
    last_frame_age_s: float = 0.0
    updated_at: float = 0.0
    # P5：per-rule 状态数组。原来 state/active_rule/message 是全局单值，
    # 两个规则同时跑 VLM 时 UI 只显示最后写入的那条、状态来回跳。
    rules: list[dict[str, Any]] = Field(default_factory=list)
    # P1：流延迟队列的瞬时/高水位观测（由 health 同步到状态接口）
    delay_queue: dict[str, Any] = Field(default_factory=dict)