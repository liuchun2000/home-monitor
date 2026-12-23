"""camwatch 公开插件契约的稳定层（单一定义源）。

第三方插件只需依赖 ``camwatch.contracts`` / ``camwatch.plugins`` 与 ``camwatch.registry``，
不要导入 ``camwatch.pipeline.*`` / ``camwatch.vision.*`` / ``camwatch.notify*`` 等内部实现路径。
内部实现模块反向导入本文件的契约定义，因此 0.x 内部重构不会改变公开符号的身份与签名。

工厂参数的类型注解统一使用本模块的**只读视图协议**（``SettingsView`` / ``CameraView`` /
``IncidentView`` / ``NotificationPolicyView``）：宿主实际传入的是 ``Settings`` / ``Camera`` /
``Incident`` / ``NotificationPolicy`` 对象，它们结构化满足这些视图。第三方插件无需导入
内部模型即可获得静态类型提示，且视图只读，不承诺可写内部字段。

契约版本见 ``CONTRACT_VERSION``（单一定义源在 ``camwatch.registry``，
由 ``camwatch.plugins`` re-export）；请在工厂函数或组件类上声明 ``camwatch_contract``，
装配时由 ``registry.check_contract`` 与 ``registry.check_shape`` 双重校验。
"""

from __future__ import annotations

import typing
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, Literal, Protocol, TypeAlias, runtime_checkable


# --------------------------------------------------------------------------- 工厂参数只读视图
@runtime_checkable
class SettingsView(Protocol):
    """宿主配置的只读视图（工厂第一个参数）。

    只列出长期稳定的核心字段；插件可通过 ``camwatch.plugins.plugin_config()`` 读取
    自己的配置命名空间，或用 ``getattr(settings, 'CAMWATCH_*')`` 按需读取其它宿主字段。
    """

    @property
    def db_path(self) -> str: ...

    @property
    def evidence_dir(self) -> str: ...

    @property
    def clips_dir(self) -> str: ...

    @property
    def timezone(self) -> str: ...


@runtime_checkable
class CameraView(Protocol):
    """摄像头配置的只读视图（``stream`` / ``tracker`` 工厂第二个参数）。"""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def pull_url(self) -> str: ...

    @property
    def ingest_path(self) -> str: ...

    @property
    def source_type(self) -> str: ...

    @property
    def enabled(self) -> bool: ...


@runtime_checkable
class IncidentView(Protocol):
    """事件的只读视图（``Notifier.publish`` / ``NotifyPolicy.decide`` 参数）。"""

    @property
    def id(self) -> str: ...

    @property
    def camera_id(self) -> str: ...

    @property
    def space_id(self) -> str: ...

    @property
    def rule_id(self) -> str: ...

    @property
    def incident_type(self) -> str: ...

    @property
    def severity(self) -> str: ...

    @property
    def title(self) -> str: ...

    @property
    def ts(self) -> str: ...

    @property
    def evidence(self) -> dict[str, Any]: ...


@runtime_checkable
class NotificationPolicyView(Protocol):
    """通知策略的只读视图（``NotifyPolicy.decide`` / ``describe`` 参数）。"""

    @property
    def enabled(self) -> bool: ...

    @property
    def quiet_windows(self) -> list[Any]: ...

    @property
    def dedup_window_s(self) -> float: ...

    @property
    def dedup_scope(self) -> str: ...

    @property
    def summary_notify(self) -> bool: ...


ComponentKind: TypeAlias = Literal[
    "detector", "vlm", "pose", "face", "notifier", "face_gate", "notify_policy",
    "stream", "tracker", "clip_encoder",
]
COMPONENT_KINDS: tuple[ComponentKind, ...] = (
    "detector", "vlm", "pose", "face", "notifier", "face_gate", "notify_policy",
    "stream", "tracker", "clip_encoder",
)


# --------------------------------------------------------------------------- detector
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


# --------------------------------------------------------------------------- vlm
@dataclass
class VlmVerdict:
    is_event: bool
    confidence: float
    reason: str
    raw: dict[str, Any]
    elapsed_s: float = 0.0
    error: str = ""
    frames_used: int = 0          # 实际送进模型的帧数（可能因上下文预算被裁剪）
    frames_dropped: int = 0       # 因上下文预算被丢弃的帧数
    # 错误分类：只有瞬态错误值得有限重试；确定性错误重试只会拖延迟、刷屏。
    retryable: bool = False       # 该错误是否为瞬态、值得重试
    error_class: str = ""         # 错误类别（http_transient/http_permanent/network/parse/config/contract_mismatch/queue_*）
    # P4：把端到端耗时拆成排队等待与模型推理，便于定位"慢的是排队还是推理"
    queue_wait_s: float = 0.0
    inference_s: float = 0.0
    # P2：返回体是否满足规则声明的 Schema（False 时 error_class=contract_mismatch）
    contract_ok: bool = True

    @property
    def ok(self) -> bool:
        return not self.error


@runtime_checkable
class VlmAnalyzer(Protocol):
    def analyze(
        self,
        frames: list[Any],
        prompt: str,
        schema: dict[str, Any],
        *,
        verdict_key: str = "is_event",
        verdict_value: Any = True,
        confidence_key: str = "confidence",
        confidence_threshold: float = 0.6,
        reference_frames: list[Any] | None = None,
    ) -> VlmVerdict:
        ...


# --------------------------------------------------------------------------- pose
@dataclass
class FallAssessment:
    """单帧姿态判断结果。"""

    score: float = 0.0                 # 0~1，越大越像倒地
    is_fall: bool = False
    angle_deg: float | None = None     # 躯干与竖直方向夹角，None 表示关键点不足以计算
    aspect: float = 0.0                # person 框 宽/高
    hip_rel: float = 0.0               # 髋部 y / 画面高度
    keypoints_ok: int = 0              # 有效关键点数量（置信度达标）
    reason: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    roi: dict[str, Any] | None = None  # P1-4：是否做了 ROI 裁剪及其参数

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "score": round(self.score, 3),
            "is_fall": self.is_fall,
            "angle_deg": None if self.angle_deg is None else round(self.angle_deg, 1),
            "aspect": round(self.aspect, 2),
            "hip_rel": round(self.hip_rel, 2),
            "keypoints_ok": self.keypoints_ok,
            "reason": self.reason,
        }
        if self.roi is not None:
            out["roi"] = self.roi
        return out


@runtime_checkable
class PoseEstimator(Protocol):
    def estimate(self, frame: Any, boxes: Any = None) -> FallAssessment | None:
        ...


# --------------------------------------------------------------------------- face
@dataclass
class FaceAssessment:
    """一次人脸比对的结果。

    聚合字段（similarity/best_name/known）仍指"最像家人的那张脸"，
    D5 新增 per_face 记录**每一张**可用人脸的判断，供门控逐脸放行。
    """

    known: bool = False                # 最像家人的那张脸是否匹配到家人
    unknown: bool = False              # 是否存在**确认**为陌生人的脸（家人库非空 + 低于阈值）
    best_name: str = ""                # 最相似的家人姓名
    similarity: float = 0.0            # 最高余弦相似度
    faces: int = 0                     # 检出的人脸数量
    reason: str = ""
    bbox: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    roi: dict[str, Any] | None = None
    per_face: list[dict[str, Any]] = field(default_factory=list)
    gallery_size: int = 0              # 家人库人数；0 表示库空，门控按 face_empty_as_stranger 开关决定跳过/判陌生人
    # 不确定带辅助：与"最像家人的那张脸"相似度最高的 top-K 家人原始照片（含姓名/相似度/路径），
    # 供不确定带把参考照一起送 VLM 做外貌比对；仅在 recognize(reference_top_k>0) 时填充。
    reference_photos: list[dict[str, Any]] = field(default_factory=list)
    # 阶段1：最像家人那张脸的质量信号，供"高置信帧建锚"用。语义与 similarity/best_name 对齐
    # （都指同一张 best face）。face_px=短边像素（原帧尺度），det_score=检测置信度，
    # boosted=是否经过二次放大才达到可比像素。默认值保证既有构造/测试桩不受影响。
    face_px: float = 0.0
    det_score: float = 0.0
    boosted: bool = False
    # 阶段1：逐脸 embedding（512 维归一化向量），与 per_face 一一对应，供 identity 建锚/EMA。
    # 不落盘、不进 as_dict（向量太大且含隐私）；仅内存态给门控/身份跟踪用。
    embeddings: list[Any] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "known": self.known,
            "unknown": self.unknown,
            "best_name": self.best_name,
            "similarity": round(self.similarity, 3),
            "faces": self.faces,
            "reason": self.reason,
            "gallery_size": self.gallery_size,
        }
        # 质量信号仅在有值时落盘，避免给旧证据增加一堆 0 字段
        if self.face_px or self.det_score or self.boosted:
            out["quality"] = {
                "face_px": round(self.face_px, 1),
                "det_score": round(self.det_score, 3),
                "boosted": bool(self.boosted),
            }
        if self.per_face:
            out["per_face"] = self.per_face[:10]
        if self.reference_photos:
            # 只落盘可审计的元数据，不带图像本体
            out["reference_photos"] = [
                {"name": r.get("name", ""), "similarity": round(float(r.get("similarity", 0.0)), 3),
                 "path": r.get("path", "")}
                for r in self.reference_photos[:5]
            ]
        if self.roi is not None:
            out["roi"] = self.roi
        return out


@runtime_checkable
class FaceRecognizer(Protocol):
    """管道热路径的人脸识别契约（公开路径：``camwatch.plugins.FaceRecognizer``）。

    1.1 起签名写全（与 ``InsightFaceRecognizer`` 一致）：
      - ``threshold``：规则级/摄像头级覆盖阈值，None 用组件自身默认
      - ``reference_top_k``：不确定带需要返回的 top-K 家人参考照数量，0 不返回
      - ``min_face_px``：人脸短边下限覆盖值，None 用组件自身默认

    家人库管理（查询/录入/改名/删除/重建索引）是可选能力，见
    ``camwatch.plugins.FaceLibrary``；只实现本协议时管理接口返回 501。
    """

    def recognize(
        self, frame: Any, boxes: Any = None, *, threshold: float | None = None,
        reference_top_k: int = 0, min_face_px: int | None = None,
    ) -> FaceAssessment:
        ...


# 可选管理能力：家人库查询 / 录入 / 改名 / 删除 / 重建索引
FACE_LIBRARY_METHODS: tuple[str, ...] = (
    "list_people",
    "add_person",
    "reload_gallery",
    "rename_person",
    "delete_person",
)


@runtime_checkable
class FaceLibrary(Protocol):
    """可选管理能力：家人库的查询 / 录入 / 重建索引 / 改名 / 删除。

    约定（与内置 InsightFaceRecognizer 一致）：
      - ``list_people() -> dict[str, int]``：{姓名: 有效照片数}
      - ``add_person(name, image, save=True) -> bool``：image 为 BGR 数组；
        检出人脸并入库返回 True；``save=True`` 时同时落盘到家人库目录
      - ``reload_gallery() -> dict[str, int]``：重建索引并返回人数统计
      - ``rename_person(old_name, new_name) -> dict[str, int]``：非法姓名抛 ValueError
      - ``delete_person(name) -> dict[str, int]``：删除该姓名全部照片与索引
    """

    def list_people(self) -> dict[str, int]: ...

    def add_person(self, name: str, image: Any, save: bool = True) -> bool: ...

    def reload_gallery(self) -> dict[str, int]: ...

    def rename_person(self, old_name: str, new_name: str) -> dict[str, int]: ...

    def delete_person(self, name: str) -> dict[str, int]: ...


def supports_face_library(face: Any) -> bool:
    """能力探测：组件具备 FaceLibrary 全部 5 个可调用方法才视为支持家人库管理。"""
    if face is None:
        return False
    return all(callable(getattr(face, m, None)) for m in FACE_LIBRARY_METHODS)


# --------------------------------------------------------------------------- notifier / notify_policy
@runtime_checkable
class Notifier(Protocol):
    def publish(self, incident: IncidentView) -> bool:
        """发布一条事件，成功返回 True；失败不应抛异常（由调用方兜底）。"""
        ...

    def close(self) -> None:
        ...


@dataclass
class NotifyDecision:
    """单条事件的通知裁决；``deliver=True`` 才会调用内层 Notifier 发布。"""

    deliver: bool = True
    quiet: bool = False
    suppressed: bool = False
    dedup_skipped: bool = False
    group_count: int = 0
    reason: str = ""

    def evidence(self) -> dict[str, Any]:
        """写回 ``evidence.notify_decision`` 的结构化裁决（默认策略字段与旧版一致）。"""
        data: dict[str, Any] = {
            "quiet": self.quiet,
            "suppressed": self.suppressed,
            "dedup_skipped": self.dedup_skipped,
            "group_count": self.group_count,
        }
        if self.reason:
            data["reason"] = self.reason
        return data


@runtime_checkable
class NotifyPolicy(Protocol):
    """通知策略协议：可插拔的「发不发」裁决器（鸭子类型，无需继承）。"""

    def bind(self, publish: Callable[[IncidentView], bool]) -> None:
        """宿主注入延迟投递回调（摘要/补发）；不需要延迟投递时实现为空函数。"""
        ...

    def decide(self, incident: IncidentView, policy: NotificationPolicyView) -> NotifyDecision:
        """对一条事件给出裁决；应为纯决策，投递由宿主按 ``deliver`` 执行。"""
        ...

    def flush_due(self, now_mono: float | None = None) -> int:
        """结算到期的延迟投递（如摘要），返回实际投递条数。"""
        ...

    def describe(self, camera_id: str, policy: NotificationPolicyView) -> dict[str, Any]:
        """返回该路摄像头的策略运行态，至少含 quiet_now / suppressed_today / dedup_window_s。"""
        ...

    def close(self) -> None:
        """释放定时器等资源（应用关闭时调用）。"""
        ...


# --------------------------------------------------------------------------- face_gate
class FaceDecision(StrEnum):
    """人脸门控的单帧决策态（值与历史字符串一致，保证证据 JSON 兼容）。"""

    STRANGER = "stranger"
    UNCERTAIN = "uncertain"
    KNOWN = "known"
    SKIP = "skip"


@runtime_checkable
class FaceAssessmentView(Protocol):
    """人脸识别结果的只读视图（``FaceGateContext.fa``；宿主传入 ``FaceAssessment``）。"""

    @property
    def known(self) -> bool: ...

    @property
    def unknown(self) -> bool: ...

    @property
    def best_name(self) -> str: ...

    @property
    def similarity(self) -> float: ...

    @property
    def faces(self) -> int: ...

    @property
    def reason(self) -> str: ...

    @property
    def gallery_size(self) -> int: ...

    @property
    def per_face(self) -> list[dict[str, Any]]: ...

    @property
    def reference_photos(self) -> list[dict[str, Any]]: ...

    @property
    def embeddings(self) -> list[Any]: ...

    def as_dict(self) -> dict[str, Any]: ...


@runtime_checkable
class FaceRuleView(Protocol):
    """人脸门控读取的规则只读视图（``FaceGateContext.rule``；宿主传入 ``EventRule``）。"""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def face_threshold(self) -> float: ...

    @property
    def face_empty_as_stranger(self) -> bool: ...

    @property
    def face_authoritative(self) -> bool: ...


@runtime_checkable
class IdentityAnchorView(Protocol):
    """轨迹身份锚点只读视图（``FaceGateContext.id_dec.anchor``）。"""

    @property
    def label(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def similarity(self) -> float: ...

    @property
    def face_px(self) -> float: ...

    @property
    def det_score(self) -> float: ...

    @property
    def hits(self) -> int: ...

    def as_dict(self) -> dict[str, Any]: ...


@runtime_checkable
class IdentityDecisionView(Protocol):
    """轨迹身份决策只读视图（``FaceGateContext.id_dec``；可为 None）。"""

    @property
    def kind(self) -> str: ...

    @property
    def label(self) -> str: ...

    @property
    def source(self) -> str: ...

    @property
    def reason(self) -> str: ...

    @property
    def decided(self) -> bool: ...

    @property
    def anchor(self) -> IdentityAnchorView | None: ...


def decision_from_note(note: dict[str, Any] | None) -> FaceDecision | None:
    """从 `gate_notes["face"]` 读取决策；缺字段或未知值返回 None。"""
    if not note:
        return None
    raw = note.get("_decision")
    if raw is None:
        return None
    try:
        return FaceDecision(str(raw))
    except ValueError:
        return None


def decision_from_rt(rt: Any) -> FaceDecision | None:
    """从 `RuleRuntime.face_decision` 读取决策；空值或未知值返回 None。"""
    raw = getattr(rt, "face_decision", None)
    if not raw:
        return None
    try:
        return FaceDecision(str(raw))
    except ValueError:
        return None


@dataclass(frozen=True)
class FaceGateContext:
    """单次人脸门控判定的全部输入。

    规则级阈值（face_threshold / face_empty_as_stranger / face_authoritative 等）
    随 `rule` 传入，全局参数随 `settings` 传入；策略对象本身无规则状态，
    因此进程级单例也能正确处理每条规则与摄像头级 overrides。

    字段均使用公开契约类型/只读视图，第三方插件无需了解内部模型结构：
      - ``fa``：``FaceAssessmentView``（宿主传入 ``FaceAssessment``）；
      - ``hits``：``list[Detection]``（当前帧 person 检出，同 ``Detector.detect`` 输出）；
      - ``rule``：``FaceRuleView``（宿主传入 ``EventRule``）；
      - ``settings``：``SettingsView``（宿主传入 ``Settings``）；
      - ``id_dec``：``IdentityDecisionView | None``（轨迹身份跟踪决策）。
    """

    camera_name: str
    fa: FaceAssessmentView
    hits: list[Detection]
    rule: FaceRuleView
    settings: SettingsView
    band: float
    ceiling: float
    arbitration: bool
    id_dec: IdentityDecisionView | None = None
    no_face_log: bool = False


@dataclass(frozen=True)
class FaceGateLog:
    """日志规格：纯数据，由 `_face_gate` 用共享 sampler logger 输出。"""

    level: int
    msg: str
    args: tuple[Any, ...] = ()


@dataclass(frozen=True)
class FaceGateDecision:
    """策略输出：决策态、是否放行、状态文案、门控依据快照与日志规格。"""

    decision: FaceDecision
    passed: bool
    reason: str = ""
    note: dict[str, Any] | None = None
    log: FaceGateLog | None = None


class FaceGatePolicy(Protocol):
    """人脸门控策略契约：第三方可通过 `face_gate.<name>` entry_points 替换。"""

    def decide(self, ctx: FaceGateContext) -> FaceGateDecision: ...


# --------------------------------------------------------------------------- 结构类扩展点
@dataclass(frozen=True)
class StreamHealthConfig:
    """宿主下发给流源的健康判定 / 重建参数快照（只读配置，不暴露内部 Settings）。

    对应 ``_tune_stream`` 过去用 ``setattr`` 强灌的 5 个内部字段；现由可选能力
    ``ConfigurableStreamSource.configure_health(config)`` 显式接收。
    """

    max_age_s: float = 0.0
    max_consecutive_failures: int = 3
    failure_burst: int = 5
    failure_window_s: float = 60.0
    frozen_timeout_s: float = 90.0


@runtime_checkable
class ConfigurableStreamSource(Protocol):
    """``StreamSource`` 的可选能力：接收宿主健康参数（不是必需成员）。

    实现 ``configure_health(config)`` 的流源会在构造后被宿主调用一次；未实现的流源
    保持自身默认健康参数，宿主不再用 ``setattr`` 写入任何未声明的内部字段。
    """

    def configure_health(self, config: StreamHealthConfig) -> None: ...


@runtime_checkable
class StreamSource(Protocol):
    """摄像头流源：提供最新帧与健康观测（替代内置 ``VideoStream``）。

    约定：
      - ``read(*, latest=True) -> frame | None``：返回 BGR 帧，无新帧/失败返回 None；
      - ``health() -> dict``（也兼容 ``@property health``，内置 ``VideoStream`` 即属性形式）：
        至少含 ``reconnects`` / ``last_frame_age_s`` 等键（缺失按 0）；
        宿主会把它同步到 ``/api/status``，并读取 ``buffer_s``/延迟队列等可选键；
      - ``close() -> None``：停止取帧并释放连接；
      - 可选 ``ensure_fresh(max_age_s)``：宿主在需要时调用（缺失则跳过）；
      - 可选 ``configure_health(config: StreamHealthConfig) -> None``（见
        ``ConfigurableStreamSource``）：接收重建寿命/失败阈值等健康参数。
    """

    def read(self, *, latest: bool = True) -> Any | None: ...

    def close(self) -> None: ...

    def health(self) -> dict[str, Any]: ...


@runtime_checkable
class Tracker(Protocol):
    """跨帧跟踪器：返回带 ``track_id`` 的 ``Detection`` 列表（替代内置 ByteTrack）。"""

    def track(self, frame: Any, *, persist: bool = True) -> list[Detection]: ...


@runtime_checkable
class ClipEncoder(Protocol):
    """事件录像编码器：把 BGR 帧流式写入临时片段（替代内置 ffmpeg 编码器）。"""

    def write(self, frame: Any) -> None: ...

    def close(self) -> None: ...


# --------------------------------------------------------------------------- 宠物 re-ID 扩展点（1.5 / M4）
@runtime_checkable
class PetObservationView(Protocol):
    """宠物观测只读视图（re-ID 解析器输入；宿主实际传入 ``camwatch.models.PetObservation``）。

    - ``space_id`` / ``camera_id``：观测归属空间与摄像头；
    - ``species``：物种（已归一化为小写，如 cat / dog）；
    - ``identity``：事件载荷或人工标注里自带的身份串（可为空）；
    - ``incident_id`` / ``rule_id`` / ``ts``：来源事件与观测时刻（配置时区 ISO）。
    """

    space_id: str
    camera_id: str
    species: str
    identity: str
    ts: str
    incident_id: str
    rule_id: str


class PetIdentityResolver(Protocol):
    """个体 re-ID 解析器契约（entry_points 组 ``camwatch.pet_reid``）。

    入口值可为实现 ``resolve(observation) -> str | None`` 的对象，或同签名可调用函数；
    返回个体身份键（非空字符串，大小写不敏感）与 ``PetProfile.reid_key`` 匹配；
    无法识别返回 None（退回物种级：仅匹配未设 reid_key 的档案）。
    可选声明 ``camwatch_contract``（与插件组件同一套版本协商）。
    """

    def resolve(self, observation: PetObservationView) -> str | None: ...


# --------------------------------------------------------------------------- 契约成员单一定义源
# 十类可插拔组件的公开契约 Protocol；装配期结构校验的成员清单由此自动派生，
# 避免 registry.COMPONENT_METHODS 与 Protocol 两份手工清单漂移。
CONTRACT_PROTOCOLS: dict[str, type] = {
    "detector": Detector,
    "vlm": VlmAnalyzer,
    "pose": PoseEstimator,
    "face": FaceRecognizer,
    "notifier": Notifier,
    "face_gate": FaceGatePolicy,
    "notify_policy": NotifyPolicy,
    "stream": StreamSource,
    "tracker": Tracker,
    "clip_encoder": ClipEncoder,
}

# typing._get_protocol_attrs 属私有 API，仅在单点使用；缺失时退回 __mro__ 扫描。
_get_protocol_attrs = getattr(typing, "_get_protocol_attrs", None)


def contract_methods(kind: str) -> tuple[str, ...]:
    """从该 kind 的公开 Protocol 自动提取必需成员名（排序后返回）。

    未登记的 kind 返回空元组，便于 ``register()`` 自定义类型继续可用。
    """
    proto = CONTRACT_PROTOCOLS.get(kind.lower())
    if proto is None:
        return ()
    attrs: set[str] = set(_get_protocol_attrs(proto)) if _get_protocol_attrs is not None else set()
    # 兜底扫描继承链上的非私有成员，覆盖私有内省 API 不可用的解释器版本。
    for base in reversed(proto.__mro__):
        attrs.update(name for name in base.__dict__ if not name.startswith("_"))
    return tuple(sorted(name for name in attrs if not name.startswith("_")))


__all__ = [
    "SettingsView", "CameraView", "IncidentView", "NotificationPolicyView",
    "COMPONENT_KINDS", "ComponentKind", "CONTRACT_PROTOCOLS", "contract_methods",
    "Detector", "Detection", "TrackableDetector",
    "VlmAnalyzer", "VlmVerdict",
    "PoseEstimator", "FallAssessment",
    "FaceRecognizer", "FaceAssessment", "FaceLibrary", "FACE_LIBRARY_METHODS",
    "supports_face_library",
    "Notifier", "NotifyPolicy", "NotifyDecision",
    "FaceDecision", "FaceGateContext", "FaceGateDecision", "FaceGateLog",
    "FaceGatePolicy", "FaceAssessmentView", "FaceRuleView",
    "IdentityAnchorView", "IdentityDecisionView",
    "decision_from_note", "decision_from_rt",
    "StreamSource", "ConfigurableStreamSource", "StreamHealthConfig",
    "Tracker", "ClipEncoder",
    "PetObservationView", "PetIdentityResolver",
]
