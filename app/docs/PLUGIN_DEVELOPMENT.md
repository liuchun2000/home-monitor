# camwatch 插件开发指南

> 适用基线：`camwatch 0.2.0`，公开契约版本 `CONTRACT_VERSION = "1.5"`（见 `camwatch.plugins`；1.1 新增可选管理能力 `FaceLibrary`，1.2 新增 `stream` / `tracker` / `clip_encoder` 三类结构扩展点，1.3 新增通知策略 `notify_policy`，1.4 新增事件订阅扩展点 `camwatch.events`，1.5 新增结构化校验报告、运行期返回值校验/熔断守卫、插件白名单、多实现 failover、按摄像头覆盖与组件热重载；同属 1.5 基线的 M4 新增宠物 re-ID 扩展点 `camwatch.pet_reid` 与公开视图 `PetObservationView` / `PetIdentityResolver`，见 §6.1；M5 新增可选仓储能力 `ZoneRepository`，M6 新增可选仓储能力 `SensorRepository`（7 个方法，见 §3.2；均不并入 `Storage`，见 §3.1 可选能力说明）；M7 新增内置通知器实现名 `ha`（`CAMWATCH_NOTIFIER_IMPL=ha` 或 `CAMWATCH_NOTIFIER_IMPLS=mqtt,ha`，Home Assistant REST 服务通知；不新增组件 kind，不改变第三方扩展点签名））。
> 本文是第三方扩展组件、REST 路由与事件订阅的现行口径；功能与部署总览见 [OVERVIEW_AND_DEPLOY.md](OVERVIEW_AND_DEPLOY.md)。

## 1. 扩展方式

> **官方示例插件**：仓库根 [examples/camwatch-plugin-demo](../../examples/camwatch-plugin-demo/README.md) 是可直接 `pip install` 跑通的参考实现（detector / notifier / face_gate 组件 + `camwatch.routes` 路由与前端面板 + `camwatch.events` 事件订阅 + 契约声明），见 §8 三步跑通。

camwatch 通过 Python 标准 `importlib.metadata.entry_points` 发现第三方组件，无需修改主仓代码：

```toml
# 第三方包 pyproject.toml
[project.entry-points."camwatch.components"]
detector.acme = "acme_camwatch:build_detector"
vlm.acme = "acme_camwatch:build_vlm"
face_gate.acme = "acme_camwatch:build_face_gate"

[project.entry-points."camwatch.events"]
incident.acme = "acme_camwatch.events:on_incident"   # 事件订阅，见 §6
```

```python
# acme_camwatch/__init__.py
from camwatch.plugins import Detector, Detection

class AcmeDetector:
    def detect(self, frame):
        return [Detection("person", 0.92, (10, 20, 100, 200))]

    def close(self):  # 可选生命周期钩子
        pass

def build_detector(settings):
    return AcmeDetector()

build_detector.camwatch_contract = "1.1"  # 声明所遵循的契约版本（也可写在组件类上）
```

安装第三方包后，在 camwatch 的 `.env` 中设置 `CAMWATCH_DETECTOR_IMPL=acme` 并重启。`importlib.metadata` 依赖包元数据，因此第三方包须以 `pip install` 安装（含 `pip install -e .`），仅在 `PYTHONPATH` 中放源码目录不会被发现。

REST 路由与事件订阅同样走 entry_points，不改主仓代码：
- **REST 路由**：通过 `camwatch.routes` entry_points 注册路由模块，宿主统一挂到 `/api/plugins/<name>` 前缀下并支持前端面板，见 §5；
- **事件订阅**：通过 `camwatch.events` entry_points 注册 `<event>.<name>` 处理器（如 `incident.acme`），事件落库后经宿主事件总线派发，见 §6；
- **宠物 re-ID**：通过 `camwatch.pet_reid` entry_points 注册个体识别解析器（入口名 `<name>`，如 `acme`），把观测解析为个体 identity 与宠物档案 `reid_key` 匹配；不配置时为物种级归组，见 §6.1；
- **多品牌摄像头控制**：通过 `camwatch.camera_control` entry_points 注册各品牌/型号云台驱动，全部并发加载、按摄像头分别匹配，实时监控页面按驱动能力渲染控制条，见 §6.2；
- **主仓内二次开发**：在 `camwatch/api/routes/` 下新增 `<domain>.py` 并定义 `router = APIRouter(prefix="/api")` 即被自动聚合（不走 entry_points）。

## 2. 公开契约与版本

**所有插件只应导入 `camwatch.plugins`（或 `camwatch.contracts`）与 `camwatch.registry`**，不要依赖 `camwatch.vision.*`、`camwatch.pipeline.*`、`camwatch.api.*`、`camwatch.notify*` 等内部实现路径（它们不提供契约稳定性保证）。

**依赖约束**：宿主 `pyproject.toml` 以兼容范围（`>=x,<y`）声明依赖而不精确钉版，部署/CI 的确定性由带 hash 的锁文件（`requirements-*.lock`）固定；插件应在自己的 `pyproject.toml` 中声明所需依赖，尽量只设 `>=` 下限、避免把宿主同样声明的包（`fastapi`/`pydantic`/`numpy` 等）锁死到单一版本，以免与宿主或其它插件冲突；插件与宿主共享同一解释器环境，重依赖（`torch`/`ultralytics`/`insightface`）按需声明为 extras 而非硬依赖。

公开契约统一定义于 `camwatch.contracts`：十类组件的 Protocol 与数据模型均以此处为唯一定义源，内部实现模块从此处导入并使用，保证公开符号的身份与签名一致。`camwatch.plugins` 是面向插件作者的稳定门面（导出 `camwatch.contracts` 的契约与插件配置工具），两者导出的契约对象为同一对象（`is` 相同）。装配期结构校验的成员清单由 `contracts.CONTRACT_PROTOCOLS` + `contracts.contract_methods(kind)` 从 Protocol 自动派生（`registry.COMPONENT_METHODS` 即该派生结果），给 Protocol 新增方法后校验清单自动同步，避免两份手工清单漂移。

**可选仓储能力**：`camwatch.storage.protocols.PetRepository`（M4 宠物状态机）、`ZoneRepository`（M5 空间级区域 ROI 与规则状态持久化）与 `SensorRepository`（M6 外部传感器读数与状态）都是 `@runtime_checkable` 的可选能力协议，**不并入** `Storage` 必选协议；第三方自定义存储只要满足 `Storage` 即可通过装配校验，未实现可选能力时对应功能降级（`/api/pets*`、`/api/zones*` 或 `/api/sensors*` 返回 503，`/api/health` 对应段落 `available=false`），不影响其余链路。

工厂参数类型注解请使用只读视图协议 `SettingsView` / `CameraView` / `IncidentView` / `NotificationPolicyView`（宿主实际传入的内部对象结构化满足这些视图），不要直接导入 `camwatch.config.Settings` / `camwatch.models.Camera` / `Incident` / `NotificationPolicy`。宠物 re-ID 解析器的入参使用只读视图 `PetObservationView`，协议为 `PetIdentityResolver`（均从 `camwatch.plugins` / `camwatch.contracts` 导入，见 §6.1）。`FaceGateContext` 各字段同样只暴露公开契约/只读视图：`fa: FaceAssessmentView`、`hits: list[Detection]`、`rule: FaceRuleView`、`settings: SettingsView`、`id_dec: IdentityDecisionView | None`（锚点见 `IdentityAnchorView`），第三方门控策略无需导入内部模型。

```python
from camwatch.plugins import (
    CONTRACT_VERSION, COMPONENT_KINDS, Factory,
    SettingsView, CameraView, IncidentView, NotificationPolicyView,
    Detector, Detection, TrackableDetector,
    VlmAnalyzer, VlmVerdict,
    PoseEstimator, FallAssessment,
    FaceRecognizer, FaceAssessment, FaceAssessmentView, FaceLibrary, supports_face_library,
    StreamSource, ConfigurableStreamSource, StreamHealthConfig, Tracker, ClipEncoder,
    Notifier, NotifyPolicy, NotifyDecision,
    FaceGatePolicy, FaceGateContext, FaceGateDecision, FaceGateLog, FaceDecision,
    PluginConfig, plugin_config, plugin_env_key,
)
```

契约版本遵循「主版本变化 = 不兼容调整，次版本变化 = 向后兼容新增」。升级 camwatch 时若 `CONTRACT_VERSION` 主版本变化，插件需同步适配。

### 2.1 声明与运行时协商

在**工厂函数或组件类**上设置 `camwatch_contract` 属性即可声明契约版本（类属性等价，装配时由 `registry.contract_of` 读取）：

```python
build_detector.camwatch_contract = "1.1"
# 或
class AcmeDetector:
    camwatch_contract = "1.1"
```

装配前由 `registry.check_contract` 校验，宿主契约为 `CONTRACT_VERSION`（定义于 `camwatch.registry`，由 `camwatch.plugins` 导出）。兼容规则（单主版本号整数比较）：

| 插件声明 | 宿主 1.5 | 结果 |
|---|---|---|
| `1.0` / `1.1` / `1.2` / `1.3` / `1.4` / `1.5` | ✅ | 兼容，记录声明值（`/api/health` 的 `components.contracts` 可见） |
| `1.6` | ❌ | 插件按更新的契约构建，拒绝并提示升级 camwatch |
| `2.0` / `0.9` | ❌ | 主版本不兼容，拒绝并提示升级 camwatch 或适配插件 |
| 未声明 | ⚠️ | 1.x 期间按兼容处理并告警一次，`contracts` / `events` 记 `"undeclared"`；**2.0 起改为直接拒绝** |

不兼容的插件**不会被构造实例**（工厂体不执行），记入 `component_errors` 并走既有降级路径：关键组件退回内置默认，可选组件置 `None`。若工厂未声明而组件类声明了不兼容契约，则先调用可选 `close()` 再拒绝。

**装配期结构契约校验**：版本声明只表示「声明兼容」，挡不住工厂返回错误形状的对象。构造完成后 `registry.build_component_info` 会按 kind 检查必需成员（`check_shape` / `COMPONENT_METHODS`，由 `contracts.contract_methods` 从对应 Protocol 自动派生，与下表「契约方法」一致）：缺失任何方法（或返回 `None`）时先调用可选 `close()`，再抛 `PluginContractError` 并走上述降级路径，错误写入 `component_errors`，`/api/health` 的 `impls` 不会显示未生效的第三方实现名。其中 `stream` 的 `health` 同时兼容方法 `health()` 与 `@property health`（内置 `VideoStream` 为属性形式）。校验还包含**宽松签名检查**：按宿主实际调用形式（`registry.HOST_CALL_SHAPES`：位置参数个数与必传关键字）用 `inspect.signature.bind` 试绑定，兼容 `*args` / `**kwargs` 与默认值，不要求签名与 Protocol 完全一致，也不校验返回值类型；无法内省的 C 扩展方法宽容放行。未登记的自定义 kind 不做校验。`HOST_CALL_SHAPES` 表达宿主实际传参形式（可能比 Protocol 默认值更严格），`validation.RETURN_VALIDATORS` 运行期按方法做轻量返回值 duck-typing 校验，二者无法从 Protocol 签名自动派生；`tests/test_contracts_stability.py` 守门断言它们与 `CONTRACT_PROTOCOLS` 保持一致，给 Protocol 新增方法时须同步登记。

启动前可用 `camwatch --check` 预检（`registry.preflight`，默认不构造实例），按实际配置输出每类实现（`detector` / `vlm` 的 `*_IMPLS` 多实现链逐成员预检）与五组第三方扩展点（`camwatch.components` / `camwatch.events` / `camwatch.routes` / `camwatch.pet_reid` / `camwatch.camera_control`）的契约与 `[可用]` / `[不兼容]`，任一不兼容即返回退出码 1；插件路由预检复用 `api.plugin_routes.probe_plugin_routes()`，只校验不挂载路由。加 `--deep` 为显式 opt-in 深预检：按各 kind 的构造上下文构造组件、执行 `check_shape`（含签名检查）后调用可选 `close()`；由于会加载模型/重依赖并产生真实副作用（如编码器进程），只在需要排查形状问题时使用。

### 2.2 插件配置命名空间

插件自有配置统一使用宿主约定前缀 `CAMWATCH_PLUGIN_<插件名>_<键名>`（插件名与键名转大写、非字母数字转下划线，如 `acme-vision` 的 `max.retry` → `CAMWATCH_PLUGIN_ACME_VISION_MAX_RETRY`），通过 `camwatch.plugins.plugin_config` 或 `settings.plugin` 读取：

```python
from camwatch.plugins import plugin_config

cfg = plugin_config("acme")          # 等价于 settings.plugin("acme")
out = cfg.get("out_path", "")        # CAMWATCH_PLUGIN_ACME_OUT_PATH
timeout = cfg.get_float("timeout_s", 3.0)
debug = cfg.get_bool("debug", False)
```

- 类型化读取 `get` / `get_int` / `get_float` / `get_bool`；值非法时抛 `ValueError`，错误信息带完整环境变量名；
- **实时读取** `os.environ`（不缓存）：改环境变量后新构造的组件立即读到新值，无需重启宿主的配置加载流程；
- `cfg.keys()` 只返回出现过的键名、不含值；宿主不解析这些键，也不把它们当作 `Settings` 字段；
- 宿主配置（`Settings` 的固定字段）仍走 `CAMWATCH_*`，插件自有配置不得占用未约定的 `CAMWATCH_*` 键。

## 3. 十类扩展点

| kind | 配置键 | 默认实现 | 契约方法 | 装配时机 |
|---|---|---|---|---|
| `detector` | `CAMWATCH_DETECTOR_IMPL` | `yolo` | `detect(frame) -> list[Detection]` | 进程级单例，多路共享 |
| `vlm` | `CAMWATCH_VLM_IMPL` | `openai_compatible` | `analyze(frames, prompt, schema, *, ...) -> VlmVerdict` | 进程级单例，经 `GlobalVlmExecutor` 包装 |
| `pose` | `CAMWATCH_POSE_IMPL` | `yolo` | `estimate(frame, boxes=None) -> FallAssessment \| None` | `CAMWATCH_POSE_ENABLED=1` 时装配 |
| `face` | `CAMWATCH_FACE_IMPL` | `insightface` | `recognize(frame, boxes=None, *, threshold=None, reference_top_k=0, min_face_px=None) -> FaceAssessment`；可选管理能力 `FaceLibrary`（见下） | `CAMWATCH_FACE_ENABLED=1` 时装配 |
| `notifier` | `CAMWATCH_NOTIFIER_IMPL` | `mqtt` | `publish(incident: IncidentView) -> bool`、`close()` | 经 `PolicyNotifier` 包装 |
| `face_gate` | `CAMWATCH_FACE_GATE_IMPL` | `three_band` | `decide(ctx) -> FaceGateDecision` | 进程级单例，演示模式也生效 |
| `notify_policy` | `CAMWATCH_NOTIFY_POLICY_IMPL` | `default` | `bind(publish: Callable[[IncidentView], bool])`、`decide(incident: IncidentView, policy: NotificationPolicyView) -> NotifyDecision`、`flush_due(now_mono=None) -> int`、`describe(camera_id, policy: NotificationPolicyView) -> dict`、`close()` | 进程级单例，经 `PolicyNotifier` 包装，演示模式也生效 |
| `stream` | `CAMWATCH_STREAM_IMPL` | `video` | `read(*, latest=True)`、`close()`、`health() -> dict`（可选 `ensure_fresh` / `configure_health(StreamHealthConfig)`），见 `StreamSource` | 每路摄像头独立构造，演示模式固定合成流 |
| `tracker` | `CAMWATCH_TRACKER_IMPL` | `yolo` | `track(frame, *, persist=True) -> list[Detection]`，见 `Tracker` | `CAMWATCH_TRACK_ENABLED=1` 且该路开启跟踪时构造 |
| `clip_encoder` | `CAMWATCH_CLIP_ENCODER_IMPL` | `ffmpeg` | `write(frame)`、`close()`，见 `ClipEncoder` | 每个事件录像片段独立构造 |

工厂签名（`settings` 的公开只读类型见 `SettingsView`；宿主实际传入 `Settings` 对象，包含全部 `CAMWATCH_*` 配置项，插件也可通过 `plugin_config()` 读取自有配置命名空间）：

| 类别 | 工厂签名 |
|---|---|
| `detector` / `vlm` / `pose` / `face` / `notifier` / `face_gate` / `notify_policy` | `(settings: SettingsView) -> 组件实例` |
| `stream` / `tracker` | `(settings: SettingsView, camera: CameraView) -> 实例` |
| `clip_encoder` | `(settings: SettingsView, path, width, height, fps) -> 实例` |

关键契约约定：

- **Detector / TrackableDetector**：帧为 OpenCV BGR `numpy.ndarray`；`Detection(class_name, confidence, bbox=(x1,y1,x2,y2), track_id=-1)`。若要支持跨帧身份跟踪（`CAMWATCH_TRACK_ENABLED=1`），组件需额外实现 `track(frame, *, persist=True) -> list[Detection]` 并填充 `track_id`；否则 camwatch 会**关闭该路跟踪并告警，绝不会静默回退到内置 YOLO 检测器**。
- **VlmAnalyzer**：`frames` 为 BGR 帧列表，`schema` 为规则声明的 JSON Schema；需返回 `VlmVerdict(is_event, confidence, reason, raw, ...)`。失败时务必按语义填写 `error`、`error_class`（`http_transient` / `http_permanent` / `network` / `parse` / `config` / `contract_mismatch` / `queue_*`）与 `retryable`，否则会影响重试、降级与状态统计。
- **FaceRecognizer / FaceLibrary**：`recognize` 签名为 `(frame, boxes=None, *, threshold=None, reference_top_k=0, min_face_px=None)`；参数含义与内置 `InsightFaceRecognizer` 一致，管道会以完整关键字参数调用。**家人库管理是可选能力**：`FaceLibrary` 协议包含 `list_people()`、`add_person(name, image, save=True)`、`reload_gallery()`、`rename_person(old, new)`、`delete_person(name)` 五个方法（`supports_face_library(face)` 判定）。只实现 `FaceRecognizer` 时，`/api/faces` 返回 `library_capable: false`，写接口（录入/改名/删除/重建索引）返回 **501** 并提示缺少 `FaceLibrary`；实现了全部五个方法则管理页面与内置实现等价。
- **StreamSource / Tracker / ClipEncoder**（结构扩展点）：`StreamSource.read(*, latest=True)` 返回 BGR 帧或 `None`，`health()` 返回含 `reconnects` / `last_frame_age_s` 等键的字典（宿主同步到 `/api/status`），`close()` 释放连接；健康判定/重建参数（连接寿命、失败阈值、冻结超时）不再由宿主 `setattr` 写入内部字段，需要接收的流源请实现可选协议 `ConfigurableStreamSource.configure_health(config: StreamHealthConfig)`（内置 `video`/`synthetic` 已实现，未实现则保持自身默认值）；`Tracker.track(frame, *, persist=True)` 返回带 `track_id` 的 `Detection` 列表，显式配置的 tracker 优先于 detector 自带的 `track()`；`ClipEncoder` 由 `RecordingManager` 逐片段调用 `write(frame)` / `close()`，使用第三方编码器时不检查系统 ffmpeg。三者契约不兼容或构造失败时分别退回内置 `video` / `yolo` / `ffmpeg` 并告警。
- **Notifier / NotifyPolicy**：`Notifier.publish(incident: IncidentView)` 与 `NotifyPolicy` 的 `bind` / `decide` / `describe` 签名只引用只读视图 `IncidentView` / `NotificationPolicyView`（宿主传入的完整 `Incident` / `NotificationPolicy` 结构化满足视图，另含 `IncidentView.space_id`），插件无需导入 `camwatch.models` 即可获得静态类型提示；`Callable[[IncidentView], bool]` 的延迟投递回调同样只依赖视图。需要完整事件字段（如自带序列化）时在插件侧自行向下转型，不应把内部模型写进公开签名。内置 `notifier` 实现除 `mqtt` 外新增 `ha`（M7，`camwatch.ha.HaNotifier`，调 Home Assistant REST 服务通知；`CAMWATCH_HA_URL`/`CAMWATCH_HA_TOKEN` 任一为空时退回 `NoopNotifier`），第三方通知器仍按同一契约注册，可在多通道列表 `CAMWATCH_NOTIFIER_IMPLS` 中与内置实现混排。
- **FaceGatePolicy**：`decide(ctx)` 为纯计算，不写 `RuleRuntime`、不打日志，返回 `FaceGateDecision(decision, passed, reason, note, log)`；决策值写入证据 JSON（`stranger` / `uncertain` / `known` / `skip`）。规则级阈值随 `FaceGateContext` 传入，策略对象保持无状态；`FaceGateContext` 的 `fa` / `hits` / `rule` / `settings` / `id_dec` 均为公开契约类型或只读视图（`FaceAssessmentView` / `Detection` / `FaceRuleView` / `SettingsView` / `IdentityDecisionView`），不要访问视图之外的内部字段。
- **NotifyPolicy**（通知策略扩展点）：与 `notifier`（往哪儿发）正交，负责「发不发」——静默时段、去重聚合、严重级别穿透等裁决。`decide(incident, policy)` 返回 `NotifyDecision(deliver, quiet, suppressed, dedup_skipped, group_count, reason)`：`deliver=False` 时不调用内层 `Notifier`，`evidence()` 写回 `incident.evidence.notify_decision`（带 `reason` 时并入）；`bind(publish)` 由宿主注入延迟投递回调（如摘要），`flush_due(now_mono)` 结算到期投递并返回条数，`describe(camera_id, policy)` 返回至少含 `quiet_now` / `suppressed_today` / `dedup_window_s` 的运行态（其余键并入 `/api/status` 的 `notify` 字段），`close()` 释放定时器。宿主已处理「摄像头未配置策略 / `enabled=False`」直接透传（不调用 `decide`、不写决策）；策略抛异常时降级为直接透传。默认 `default` 实现提供静默/去重/摘要逻辑（行为基线见 `tests/test_notify_policy_equivalence.py`）。

## 3.1 契约 1.5：校验报告、熔断守卫、多实现、按路覆盖与热重载

1.5 在既有单实现装配之上补齐可观测、安全边界与可运维性，全部向后兼容：

- **结构化校验报告**：`registry.validate_component(kind, comp, *, name, contract, deep=True)` 返回 `ValidationReport`（`kind` / `name` / `contract` / `ok` / `status` / `deep` / `issues[{code, method, severity, message}]`），取代只有一条字符串的原因；`/api/health` 的 `components.validation` 暴露最近一次装配校验报告，`components.sources` 暴露实现来源（`builtin` / `module` / `distribution` / `version`，见 `registry.component_source`），`camwatch --check --deep` 打印 warning 级 issue。`preflight` 结果同样带 `validation` 与 `source`。
- **运行期返回值校验与熔断守卫**：装配出的组件统一包一层 `ComponentGuard`（`camwatch/guards.py`，`wrap_guard=True`）。每次方法调用后按 `validation.validate_return` 做轻量 duck-typing 校验（如 `detect` 应返回带 `class_name`/`confidence`/`bbox` 的列表、`vlm.analyze` 应返回带 `is_event`/`confidence`/`reason` 的 verdict），异常统一包装为 `ComponentGuardError`；连续失败（异常或返回值违约）达到 `CAMWATCH_COMPONENT_GUARD_THRESHOLD`（默认 3）即打开熔断，冷却 `CAMWATCH_COMPONENT_GUARD_COOLDOWN_S`（默认 30s）内返回安全默认值（检测/跟踪 `[]`、VLM 带 `error` 的 verdict、face 空评估、face_gate `UNCERTAIN/passed=False`、notify_policy 透传 `deliver=True`、notifier `False`、stream `None`/`{}`），冷却后半开探测，成功恢复 `closed`、失败重新 `open`。`close()` 在守护线程中带 `CAMWATCH_COMPONENT_GUARD_CLOSE_TIMEOUT_S`（默认 2s）超时保护；`/api/health` 的 `components.guards` 暴露状态、连续/累计失败、违约金/拒绝次数、最近错误与关闭结果。守卫是**可信插件软隔离**（不改变同进程信任模型），用于限制坏插件故障范围。
- **插件白名单**：`CAMWATCH_PLUGIN_ALLOWLIST`（逗号分隔入口名或前缀，如 `detector.acme,incident.demo,notifier.*,routes.acme`；`*` 表示全放行）统一过滤 `camwatch.components`、`camwatch.events`、`camwatch.pet_reid`、`camwatch.routes` 与 `camwatch.camera_control` 五组 entry_points（入口名分别形如 `detector.acme`、`incident.demo`、`pet_reid.acme`、`routes.acme`、`dahua.default`）；未列入的入口在装配/发现时被跳过（resolve 的 LookupError 文案含白名单提示，routes 被拒原因记入 `plugins.errors`），`/api/health` 的 `components.allowlist` 与 `plugins.allowlist` 暴露当前白名单。
- **多实现 failover（detector / vlm）**：`CAMWATCH_DETECTOR_IMPLS` / `CAMWATCH_VLM_IMPLS`（逗号分隔有序列表）与对应 `*_IMPL` 互斥（冲突/空项/重复项启动与 `--check` 显式报错）。每个成员独立版本协商、深校验与守卫包装，成员失败记入 `component_errors["<kind>:<name>"]` 并跳过，全部失败回退默认单实现；运行时 `FailoverChain` 在主实现异常/返回值违约/熔断打开时自动切到下一个实现，全部失败抛 `ComponentGuardError(code="failover_exhausted")` 走宿主降级。`/api/health` 的 `components.guards[kind]` 显示 `mode="failover"`、当前 `active`、`failovers` 与 `members` 守卫明细（`notifier` 多通道仍为 `mode="fanout"` 的 `CompositeNotifier`）。
- **按摄像头覆盖**：`Camera.component_overrides` 为 `{kind: impl}` 字典，可覆盖 `stream` / `tracker` / `clip_encoder` / `pose` / `face` / `face_gate`；保存摄像头（POST/PUT `/api/cameras`）时校验（未知 kind/空值/未安装实现返回 400），未配置项回退全局 `CAMWATCH_<KIND>_IMPL`。覆盖随摄像头 JSON 持久化并进入 `Supervisor` 装配签名，保存后自动重建对应 worker；worker/recorder 实际构造按路实现（失败告警并回退全局，不拖垮其它摄像头）。
- **组件热重载**：`POST /api/admin/components/reload`（鉴权保护，请求体 `{"impls": {"detector": "acme"}, "kinds": [...]}`，`impls` 值可为字符串或字符串列表；仅传 `kinds` 时按当前配置重新构造）支持 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notify_policy` / `notifier`。流程为「全部目标预解析+深校验+构造 → 原子替换引用 → 更新 settings 与健康元数据 → 视觉/门控变化时 `Supervisor.rebuild_all()` 重建 worker（保留未到期冷却）→ 关闭旧实例」；全程持有 `Supervisor.component_lock`（与 `sync()` / `rebuild_all()` 同一把可重入锁），与并发 reload 及按路覆盖/摄像头配置变更串行化；任一目标失败返回 400 且旧组件与 worker 完全不变。`notifier` 列表为 `CompositeNotifier` fan-out，`detector`/`vlm` 列表为 `FailoverChain`；`pose`/`face` 未启用且未显式给实现时跳过（`skipped[kind]="disabled"`）。`stream` / `tracker` / `clip_encoder` 走上述按路覆盖或重启生效；升级已加载的第三方包代码仍需重启进程。

### 3.2 可选仓储能力（存储扩展）

`Storage` 必选协议只包含核心域；宠物状态机、区域 ROI 与传感器融合使用单独的可选能力协议，第三方存储实现无需为不使用的能力补方法：

| 能力协议 | 方法数 | 用途 | 缺失时降级 |
|---|---:|---|---|
| `PetRepository` | 11 | 宠物档案/状态/状态事件（`pets`/`pet_states`/`pet_events`） | `/api/pets*` 503、`/api/health` `pets.available=false`、不派发宠物事件 |
| `ZoneRepository` | 13 | 空间级区域/绑定/规则状态（`watch_zones`/`zone_bindings`/`zone_states`） | `/api/zones*` 等 503、`/api/health` `zones.available=false`、schedule 规则退回全幅与内存 `last_verdict` |
| `SensorRepository` | 7 | 传感器历史读数/最新状态（`sensor_events`/`sensor_states`） | `/api/sensors*` 503、`/api/health` `sensors.available=false`、融合与状态恢复跳过（读数不落库不派发） |

探测方式为按方法可调用性检查（`camwatch.zones.has_zone_repository`、`camwatch.sensors.has_sensor_repository` 等），不要求继承；内置 SQLite `Database` 三个能力均实现（schema v6）。区域 ROI 裁剪与规则状态持久化、传感器融合本身不含第三方扩展点：需要自定义裁剪/状态逻辑时，通过 `CameraWorker` 注入或自定义存储实现即可。

### 3.3 替换人脸识别模型

先区分两个容易混淆的目录：`CAMWATCH_FACE_DIR`（默认 `data/known_faces`）是**家人照片库**，按姓名分子目录存放参考照；模型权重目录由具体识别引擎决定，宿主不统一管理。替换模型有两条路径，按是否继续使用 insightface 选择。

#### 路径 A：仅更换 insightface 权重模型

仍使用 `insightface` + `onnxruntime`，只换预训练权重（如 `buffalo_s`、`antelopev2`）：

1. **依赖与代码**：均无需改动。默认 insightface 实现以 `FaceAnalysis(name=settings.face_model, providers=["CPUExecutionProvider"])` 懒加载权重。
2. **配置模型名**：`.env` 设 `CAMWATCH_FACE_MODEL=<模型名>`（默认 `buffalo_l`）。首次识别时 insightface 自动下载权重到 `~/.insightface/models/<模型名>`；离线环境可预先把完整模型目录放到该路径。
3. **重建家人库索引**：不同权重的 embedding 分布不可混用。重启服务或在「家人库」页触发 `POST /api/faces/reload` 重新计算全部参考照向量。
4. **重新标定阈值**：`CAMWATCH_FACE_THRESHOLD`（0.45）、`CAMWATCH_FACE_UNKNOWN_BAND`（0.24）、`CAMWATCH_FACE_MIN_SIMILARITY`（0.10）、`CAMWATCH_FACE_MIN_PX`（48）、`CAMWATCH_FACE_DET_SIZE`（640）都是 `buffalo_l` 的现场经验值。用 `scripts/calibrate_face_threshold.py --model <模型名> --face-dir <家人库>` 基于真实证据帧重新标定，并同步到 `.env` 及摄像头级 `component_overrides`；同时核对模型许可（见 [NOTICE](NOTICE) 第 3 节，`buffalo_l` 仅限非商业学术研究）。
5. **验证**：`camwatch --check` 后重启，确认 `/api/health` 的 `components.impls.face = "insightface"`、`face_ready = true`，并用家人与陌生人样本抽验相似度分布。

#### 路径 B：替换为第三方人脸识别引擎

不使用 insightface（例如自研或可商用的 ONNX 模型），**无需修改主仓代码**，以独立插件包实现 `face` 扩展点：

1. **依赖包**：在插件自己的 `pyproject.toml` 声明模型推理依赖，插件与宿主共享同一 venv，`pip install -e ./my-face-plugin` 安装。公共依赖（`numpy` / `fastapi` / `pydantic`）只设 `>=` 下限，避免锁死宿主版本。彻底不用 insightface 时，宿主用 `pip install -e ".[vision,notify]"` 代替全量 `requirements.txt`（后者仍含 insightface/onnxruntime，但不会改变生效实现）。
2. **代码写在哪里**：独立包内实现 `camwatch.plugins.FaceRecognizer` 契约，只导入 `camwatch.plugins` / `camwatch.contracts`，不依赖 `camwatch.vision.*` 等内部路径：

   ```python
   from camwatch.plugins import FaceAssessment, plugin_config

   def build_face(settings):
       cfg = plugin_config("myface")          # 读 CAMWATCH_PLUGIN_MYFACE_*
       return MyFaceRecognizer(model_path=cfg.get("model_path", ""))

   build_face.camwatch_contract = "1.5"
   ```

   `recognize(frame, boxes=None, *, threshold=None, reference_top_k=0, min_face_px=None) -> FaceAssessment` 必须与协议签名一致（`frame` 为 OpenCV BGR 数组，`boxes` 为检测框列表），管道按完整关键字参数调用。`FaceAssessment` 的关键字段：`similarity` / `best_name` / `known` / `unknown` 指最像家人的那张脸，`faces`、`gallery_size`、`reason`、`bbox`、`per_face`（逐脸结果）、`reference_photos`（`reference_top_k > 0` 时填充，供不确定带送 VLM 仲裁）、`face_px` / `det_score` / `boosted`（质量信号）、`embeddings`（与 `per_face` 一一对应的归一化向量；开启 `CAMWATCH_TRACK_ENABLED=1` 锚点跟踪时必填，否则可留空）。
3. **家人库管理（可选能力）**：若希望「家人库」页面与 `POST /api/faces`、`POST /api/faces/reload`、`PUT /api/faces/rename`、`DELETE /api/faces/person/{name}` 可用，需实现 `FaceLibrary` 的五个方法（`list_people` / `add_person` / `reload_gallery` / `rename_person` / `delete_person`），按 `CAMWATCH_FACE_DIR` 的姓名子目录约定读写；`supports_face_library(face)` 探测通过才会启用管理接口，否则 `/api/faces` 返回 `library_capable: false`、写接口返回 501。
4. **注册到哪里**：插件 `pyproject.toml` 声明 entry_points，工厂签名 `(settings: SettingsView)`：

   ```toml
   [project.entry-points."camwatch.components"]
   "face.myengine" = "my_face_plugin:build_face"
   ```

   `importlib.metadata` 依赖包元数据，必须 `pip install`（含 `-e .`），只放 `PYTHONPATH` 不会被发现。若设置了 `CAMWATCH_PLUGIN_ALLOWLIST`，入口名 `face.myengine` 须在白名单内。
5. **模型目录要求**：宿主不规定权重目录。插件通过 `CAMWATCH_PLUGIN_<插件名>_*` 自有配置命名空间指定路径（如 `CAMWATCH_PLUGIN_MYFACE_MODEL_PATH=/models/face.onnx`），确保运行用户可读；`CAMWATCH_FACE_DIR` 仍是家人照片库目录，与权重目录无关。
6. **怎么启动与生效**：`.env` 设 `CAMWATCH_FACE_IMPL=myengine`、`CAMWATCH_FACE_ENABLED=1`，重启服务。也可在单路摄像头用 `Camera.component_overrides["face"] = "myengine"` 覆盖，或调 `POST /api/admin/components/reload`（`{"impls": {"face": "myengine"}}`）热重载；升级插件包代码后仍需重启进程。
7. **门控与阈值适配**：`face_gate`（默认 `three_band`）按 `FaceAssessment.similarity` 与 `CAMWATCH_FACE_THRESHOLD` / `CAMWATCH_FACE_UNKNOWN_BAND` / `CAMWATCH_FACE_MIN_SIMILARITY` 裁决，换引擎后须按新模型的相似度分布重新标定（可用 `scripts/calibrate_face_threshold.py` 做样本统计，但脚本本身绑定 `InsightFaceRecognizer`，导入新引擎的样本标定需自行复用其统计逻辑）；同时检查摄像头规则里的 `face_authoritative`、`face_threshold` 与 `min_face_px` 覆盖值。
8. **验证与降级**：`camwatch --check --deep` 预检入口契约、工厂形状与必需方法；启动后查 `/api/health` 的 `components.impls.face`、`components.validation`、`components.sources` 与顶层 `errors`。工厂抛异常或契约校验失败时，`face` 置为 `None` 并退回纯 VLM 判断，不会静默冒用默认 insightface。

## 4. 生命周期与降级

- 组件可选实现 `close() -> None`：应用关闭时 `AppState.shutdown()` 会对 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notifier`（经 `PolicyNotifier` 转调）统一调用，`notify_policy` 策略由 `PolicyNotifier.close()` 转调；1.5 起经 `ComponentGuard.close()` 在守护线程中带超时（默认 2s）调用，超时只告警不阻塞关停，异常只记日志、不阻断其它资源释放。建议释放模型、网络连接与后台线程。
- 工厂抛异常时会记入 `component_errors` 并可经 `/api/health` 查看；关键组件（`detector` / `vlm` / `notifier` / `face_gate` / `notify_policy`）退回内置默认，可选初筛（`pose` / `face`）置 `None` 并退回纯 VLM 判断。
- 演示模式（`CAMWATCH_STUB=1`）固定使用 Stub 视觉组件与合成流（`impls.stream="synthetic"`），`*_impl` 仅对 `notifier`、`face_gate`、`notify_policy`、`tracker` 与 `clip_encoder` 生效；事件订阅者与插件路由在演示模式下同样加载。
- `/api/health` 的 `components` 字段暴露 `contract_version`（`"1.5"`）、`impls`（十类实际生效实现名，未装配/关闭为 `null`，装配失败回退时显示默认实现名）、`contracts`（每类实际生效实现声明的契约版本，当前宿主为 `"1.5"`，另有 `"1.0"`–`"1.4"`/`"undeclared"`/`null`）、`validation`（结构化校验报告，多实现时含 `members`）、`sources`（来源 `builtin`/`module`/`distribution`/`version`，多实现时含 `members`）、`guards`（守卫运行态或 failover/fanout 统计）、`members`（每类实际生效成员名列表）、`allowlist`（插件白名单）、`available`（每类可用实现列表）、`capabilities`（组件可选能力，目前为 `{"face_library": bool}`）与 `errors`；顶层 `plugins` 字段暴露已挂载的插件路由清单与加载失败原因（`routes` / `errors`）、白名单（`allowlist`），以及第三方事件订阅者清单与失败原因（`event_subscribers` / `event_errors`，见 §6）；顶层 `event_bus` 暴露事件总线模式与派发统计（见 §6）。

## 5. 插件 REST 路由与前端面板

第三方包可以通过 entry point 组 `camwatch.routes` 给系统加接口和页面，无需改主仓代码：

```toml
# 第三方包 pyproject.toml —— 入口值指向「模块」，不是对象
[project.entry-points."camwatch.routes"]
routes.acme = "acme_camwatch.routes"
```

```python
# acme_camwatch/routes.py
from fastapi import APIRouter

camwatch_contract = "1.2"                      # 可选；不兼容则整个插件被跳过并记录错误
UI = {"label": "Acme 面板", "hint": "面板说明"}  # 可选；声明后前端出现对应导航项
router = APIRouter()                           # 内部用相对路径，不要自己加 /api/plugins 前缀

@router.get("/status")
def status():
    return {"ok": True}
```

- **固定前缀与命名边界**：宿主把模块的 `router` 挂到 `/api/plugins/<name>`（`name` 取 `routes.<name>` 中的 `<name>`，小写）。插件名必须匹配 `^[a-z][a-z0-9_-]{0,63}$`（小写字母开头，仅字母/数字/`_`/`-`），非法名直接拒绝并记错；若多个 entry point 声明了同名 `routes.<name>`（如多发行包重复注册），为避免路由前缀与前端面板相互覆盖，**所有同名入口全部跳过**并记入 `plugins.errors`（错误信息含「同名冲突」）。插件 router 内路径必须以 `/` 开头，禁止 `.` / `..` 段、`//`、反斜杠与控制字符，同一 router 内同一 `(method, path)` 不得重复注册；若插件 router 自带 `prefix`，会叠加在固定前缀之后。固定前缀 + 路径校验保证所有插件接口都落在自身 `/api/plugins/<name>/` 内，由现有鉴权中间件统一保护（未登录 401，写请求校验 CSRF），插件无法越界或绕开登录。
- **隔离与降级**：单个插件导入失败、缺少/空 `router`、名字非法或同名冲突、路径越界/路由冲突、`camwatch_contract` 不兼容、或 UI 声明与路由不一致时，只记入 `/api/health` 的 `plugins.errors` 并在日志告警，跳过该插件，不影响主应用与其他插件。
- **清单接口**：`GET /api/plugins` 返回已挂载插件清单（`name` / `label` / `hint` / `ui` / `ui_entry` / `contract`，受鉴权保护）。
- **前端面板与安全边界**：模块声明 `UI` 后，`ui_entry` 固定为 `/api/plugins/<name>/ui.js`，由插件自己的 router 提供（必须注册 `GET /ui.js`，返回 `text/javascript`）。`UI` 仅允许 `label` / `hint` 两个键，声明其他键（如自定义 `entry` / `ui_entry`）直接报错并跳过；声明了 `UI` 却未注册 `GET /ui.js` 同样显式报错，避免出现打不开的导航项。前端启动时拉取 `/api/plugins`，对插件名再做一次白名单校验与去重，忽略任何非 `/api/plugins/<name>/ui.js` 的 `ui_entry`，为每个带 UI 的插件在左侧导航追加按钮与独立视图容器（同名视图不覆盖，仅告警跳过），切到该视图时动态 `import(ui_entry)` 并调用：

```js
// 插件前端模块（/api/plugins/acme/ui.js）
export async function mount(ctx) {          // 首次进入调用
  const data = await ctx.api('/api/plugins/acme/status');
  ctx.root.innerHTML = `<div class="card">${ctx.esc(JSON.stringify(data))}</div>`;
}
export async function refresh(ctx) { /* 可选：再次进入时调用，未提供则重新 mount */ }
```

`ctx = { name, root, api, S, $, esc, toast }`：`root` 是插件专属容器，`api` 自动带登录态与 CSRF 头，样式沿用宿主 `card` / `muted` / `btn` 等类即可。插件前端模块须自包含（原生 ES module，无打包步骤）。**信任边界**：插件后端与插件 UI 同进程/同源运行，UI 模块在已登录的管理页上下文执行，其信任级别等同已安装的宿主插件（可访问页面 DOM 与 `ctx.api` 凭据能力）；宿主只保证入口 URL 固定、请求走鉴权、导航元数据用文本渲染（不注入 HTML），插件渲染后端数据时仍应使用 `ctx.esc` 并自行校验数据来源。参考实现见示例插件的 `camwatch_plugin_demo.routes`。

## 6. 事件订阅扩展点（camwatch.events）

第三方包可以订阅宿主进程内事件总线（`camwatch/events.py::EventBus`），在事件落库后收到回调，无需改主仓代码：

```toml
# 第三方包 pyproject.toml —— 入口名为 <event>.<name>，入口值指向可调用对象
[project.entry-points."camwatch.events"]
incident.acme = "acme_camwatch.events:on_incident"
```

```python
# acme_camwatch/events.py
from camwatch.plugins import IncidentView

camwatch_contract = "1.5"   # 可写在模块或 handler 上（handler 优先）
camwatch_priority = 50      # 可选，整数，默认 0；越大越先执行

def on_incident(incident: IncidentView) -> None:
    ...  # 事件已落库；payload 为 Incident 对象，核心字段见 IncidentView
```

- **事件与 payload**：事件名包括 `incident`（`events.INCIDENT_EVENT`，payload 为已落库的 `Incident` 对象，只读核心字段见 `camwatch.plugins.IncidentView`，含 `id` / `camera_id` / `space_id` / `rule_id` / `incident_type` / `severity` / `title` / `ts` / `evidence`；需要完整字段时自行向下转型 `model_dump()`）与 M4 宠物状态事件 `pet_lost` / `pet_returned`（payload 为 `dict`，字段 `event` / `event_id` / `pet_id` / `pet_name` / `species` / `space_id` / `state` / `camera_id` / `last_seen_ts` / `last_seen_camera_id` / `lost_since_ts` / `lost_after_s` / `ts`；第三方按 `<event>.<name>` 订阅，如 `pet_lost.acme`）与 M6 传感器事件 `sensor`（每次有效读数更新状态后派发，payload 为 `dict`，字段 `event` / `event_id` / `space_id` / `zone_id` / `sensor_id` / `kind` / `state` / `active` / `source` / `ts` / `fusion`；迟到读数仅入历史不派发）。宿主宠物观察者以优先级 50 订阅 `incident`，第三方默认优先级 0 仍在其后、与通知策略 100 的顺序不变。
- **执行顺序与语义**：按 `priority` 降序、同优先级按注册顺序执行。宿主内部 `PolicyNotifier` 订阅优先级为 **100**，因此第三方默认（0）在其后收到事件；此时通知策略已裁决并把结果写入 `evidence.notify_decision`（被静默/去重抑制的事件也会派发到总线，处理器如需区分可读该字段；`deliver=false` 时不会调用通知器）。声明 `camwatch_priority > 100` 可先于通知策略执行（此时 `notify_decision` 尚未写入）。
- **派发模式**：默认在事件落库链路上同步执行（`CAMWATCH_EVENT_BUS_MODE=sync`），处理器应尽快返回；1.5 可通过 `CAMWATCH_EVENT_BUS_MODE=queue` 切换为有界队列 + 单后台线程异步派发（`CAMWATCH_EVENT_BUS_MAX_QUEUE` 默认 256，队列满丢弃最旧并计数；`CAMWATCH_EVENT_HANDLER_WARN_S` 默认 1.0s，处理器超时告警）。非法模式启动时告警、记录 `plugins.event_errors["event_bus"]` 并退回 sync；`/api/health` 的 `event_bus` 暴露 `mode`、`queue_depth`、`max_queue`、`dropped`、`subscribers`、`handler_calls`、`handler_errors`、`handler_time_total_s`、`avg_handler_ms`、`last_handler_error`、`closed`。处理器抛异常由总线逐个隔离并记日志，不影响落库、其它订阅者与通知。
- **失败隔离**：单个 entry point 导入失败、入口值不可调用、名称不满足 `<event>.<name>`、不在白名单、或 `camwatch_contract` 与宿主不兼容（如 `2.0` / `1.6`）时，该订阅被跳过并记入 `/api/health` 的 `plugins.event_errors`（键为完整 `<event>.<name>`），不影响其它订阅者与主链路。未声明契约在 1.x 期间按兼容处理并告警一次，`contract` 记为 `"undeclared"`，2.0 起拒绝。`camwatch_priority` 非整数时告警并按 0 处理。
- **可观测**：`/api/health` 的 `plugins.event_subscribers` 列出已订阅的 `{event, name, label, priority, contract}`，`plugins.event_errors` 列出失败原因；`camwatch --check` 额外输出「事件订阅（camwatch.events）」段落（`[可用] incident.acme (契约 1.5，优先级 50)` / `[不兼容]` 及原因，任一不兼容即退出码 1）；不实际订阅、不执行 handler。注意 `--check` 会加载入口对象（导入插件模块），与组件预检同为只加载不构造。
- **演示模式**：`CAMWATCH_STUB=1` 下事件订阅者照常加载，便于在无摄像头/模型环境验证插件。
- 参考实现：示例插件 `camwatch_plugin_demo.events:on_incident`（entry `incident.demo`，设置 `CAMWATCH_PLUGIN_DEMO_EVENTS_OUT` 后把事件追加写 JSONL，见其 [README](../../examples/camwatch-plugin-demo/README.md)）；验收用例见 `tests/test_event_subscribers.py`。

### 6.1 宠物 re-ID 扩展点（camwatch.pet_reid）

宠物丢失状态机默认按「空间 + 物种」归组；需要区分同空间内多只同种宠物（或跨摄像头个体追踪）时，第三方可提供 re-ID 解析器，把一次观测解析为稳定个体 identity，与宠物档案的 `reid_key` 匹配（未匹配的观测按物种级处理，匹配到多个档案时按档案各自更新；停用档案不更新不判丢）：

```toml
# 第三方包 pyproject.toml —— 入口名为 <name>（小写，如 acme），值为对象/函数/零参类
[project.entry-points."camwatch.pet_reid"]
acme = "acme_camwatch.reid:PetResolver"
```

```python
# acme_camwatch/reid.py
from camwatch.plugins import PetObservationView

camwatch_contract = "1.5"          # 可写在类、入口对象或模块上

class PetResolver:
    camwatch_contract = "1.5"

    def resolve(self, observation: PetObservationView) -> str | None:
        # observation 字段：space_id / camera_id / species / identity / ts / incident_id / rule_id
        return "acme:" + (observation.identity or observation.species)  # 无法判定时返回 None
```

- **入口形态**：入口值可以是带 `resolve(observation) -> str | None` 方法的对象、同签名可调用函数（宿主适配为对象）、或无参类（实例化后按对象处理）；返回非字符串或返回空串视为未识别（回退物种级）。解析器抛异常被捕获并计入 `/api/health` 的 `pets.resolver_errors`，单次观测回退物种级，不阻断状态机。
- **配置与白名单**：`.env` 设置 `CAMWATCH_PET_REID_IMPL=acme`（进程启动装配时加载，修改需重启）。受 `CAMWATCH_PLUGIN_ALLOWLIST` 约束：白名单项写 `pet_reid.acme`、`pet_reid.*` 或 `*` 才放行，否则被排除并记录原因。
- **契约协商**：`camwatch_contract` 与组件同口径（`registry.check_contract`，宿主 1.5；未声明按 1.x 兼容并告警）；不兼容时不加载并回退内置 `SpeciesOnlyResolver`。入口未安装、加载失败、非可调用、不兼容等均只记录原因、回退内置物种级，不阻断启动。
- **可观测**：`/api/health` 的 `pets.resolver` 暴露 `{name, builtin, contract, module, error}`（未配置时为 `builtin=true, name=""`；失败回退时 `builtin=true` 且 `error` 写明原因）；`pets.stats()` 另含 `observations` / `emitted` / `resolver_errors` / `last_error` / `repository_error`。
- **观测来源**：`incident` 事件中的 `pet_appear` 等宠物规则命中（worker 写入 `evidence.gates.hit_classes`）与 `POST /api/pets/observe` 手动观测同样经解析器；观测携带 `identity` 时内置 `SpeciesOnlyResolver` 直接沿用该值。
- 验收用例见 `tests/test_pets.py`（加载成功/对象/函数/类、白名单排除、契约不兼容、抛错回退、异常计数等）。

### 6.2 多品牌摄像头控制驱动（camwatch.camera_control）

实时监控页面（`#liveModal`）的云台控制条由宿主统一渲染，具体品牌/型号的控制协议放在 `camwatch/camera_control/` 包内（默认实现 `dh_camera_control.py`）或由第三方插件提供。**所有驱动并发加载**，宿主按摄像头分别解析最合适的驱动，不用单一全局实现覆盖其它品牌。

包内默认实现登记在 `camwatch.camera_control.BUILTIN_DRIVERS`（`dahua.default` → `camwatch.camera_control.dh_camera_control:build_driver`）；其它品牌可新增包内子模块并登记，或直接通过 entry_points 外部安装：

```toml
# 第三方包 pyproject.toml —— 入口名 <brand>.<key> 或单段名（如 dh_camera_control）
[project.entry-points."camwatch.camera_control"]
dahua.sd6a = "camwatch_plugin_dahua_sd:build_driver"      # 同品牌特定型号可覆盖默认
hikvision.default = "camwatch_plugin_hikvision:build_driver"
```

```python
from camwatch.plugins import CameraControlContext, CameraControlDriver, plugin_config

camwatch_contract = "1.5"

class MyDriver:
    def describe(self) -> dict:
        return {
            "brand": "dahua",
            "aliases": ["大华", "浙江大华"],
            "models": ["DH-E6A-5M Pro"],
            "label": "大华 ONVIF PTZ（DH-E6A-5M Pro 默认）",
            "capabilities": {"pan_tilt": True, "stop": True, "status": True,
                             "presets": True, "home": False, "zoom": False},
        }

    def supports(self, ctx: CameraControlContext) -> int:
        # 可选：自定义匹配分（0=不适用）；型号精确匹配建议 100，品牌默认 30。
        ...

    def status(self, ctx: CameraControlContext) -> dict: ...
    def move(self, ctx: CameraControlContext, pan: float, tilt: float, *, duration_s: float = 0.0) -> dict: ...
    def stop(self, ctx: CameraControlContext) -> dict: ...
    def presets(self, ctx: CameraControlContext) -> dict: ...   # 可选
    def preset(self, ctx: CameraControlContext, token: str) -> dict: ...  # 可选
    def close(self) -> None: ...                                # 可选

def build_driver(settings):
    return MyDriver()
build_driver.camwatch_contract = "1.5"
```

- **契约与上下文**：必需方法为 `describe` / `status` / `move` / `stop`；`pan`/`tilt` 为归一化 `[-1, 1]`，`duration_s=0` 表示持续移动直到 `stop()`。`CameraControlContext` 提供只读摄像头信息与从 `pull_url` 解析的 ONVIF 地址/凭据（`password` 隐藏 repr）；`camwatch.plugins` 同时导出 `soap_envelope` / `ws_security_header` / `post_soap` / `parse_services` 等 ONVIF 辅助，复用宿主协议栈。
- **匹配规则**：驱动实现 `supports(ctx) -> int` 时以返回分排序；否则按 `describe()['brand']` / `aliases` / `models` 做型号匹配（100 分）与品牌默认匹配（10 分）。单段入口名视为 `<name>.default`，适配范围由 `supports()` 或 `describe()` 声明。
- **配置与白名单**：插件私有配置走 `CAMWATCH_PLUGIN_<NAME>_<KEY>`（如 `CAMWATCH_PLUGIN_DAHUA_INVERT_X=1`）；白名单项写 `dahua.default`、`dahua.*` 或 `*`；契约不兼容、导入失败、形状不符的驱动只记错并跳过，不影响其它品牌。
- **API 与前端**：`GET /api/camera-control/drivers` 列出已加载驱动；`GET /api/camera-control/cameras/{camera_id}` 返回匹配驱动、能力与状态；`POST .../move|stop|presets|home` 下发控制，统一受现有登录鉴权与 CSRF 保护。前端按 `capabilities` 渲染方向键（按住连续移动、松开/移出/失焦/关闭弹窗自动 `stop`）、预置点与归位，不感知具体品牌。
- **包内与扩展关系**：`camwatch/camera_control/` 包内直接放默认实现（当前 `dh_camera_control.py` 以 `dahua.default` 注册），也可新增子模块；扫描器同时发现包内 `BUILTIN_DRIVERS` 与外部 `camwatch.camera_control` entry_points，同名时外部实现覆盖包内默认。验收用例见 `tests/test_camera_control.py`。`camwatch --check` 输出「摄像头控制驱动（camwatch.camera_control）」预检段落。

## 7. 安全与许可

- `entry_points` 是**进程内代码执行**，第三方插件等同被信任的代码，只应安装来源可靠的包；1.5 起可用 `CAMWATCH_PLUGIN_ALLOWLIST` 按入口名/前缀限制可加载的 `camwatch.components`、`camwatch.events`、`camwatch.pet_reid`、`camwatch.routes` 与 `camwatch.camera_control`（默认空 = 不限制），但它不是安全沙箱。
- 主仓采用 AGPL-3.0-only；以网络服务形式提供 camwatch 时须遵守第 13 节向交互用户提供源码。第三方插件若与 camwatch 形成结合作品，其许可兼容性需自行评估（见根目录 [NOTICE](../../NOTICE)）。
- 默认人脸实现依赖的 `insightface buffalo_l` 预训练模型仅限非商业学术研究，商用需自行取得模型授权或关闭人脸比对；替换为人脸组件时请同样核对模型许可。

## 8. 官方示例插件与本地验证

仓库根 `examples/camwatch-plugin-demo/` 是官方示例包，演示 `entry_points` 发现（组件 + 路由 + 事件订阅）、契约版本声明、`close()` 生命周期与插件配置命名空间。从仓库根三步跑通：

```bash
pip install --no-deps -e ./app                            # 1. 安装宿主（如已装可跳过）
pip install --no-deps -e ./examples/camwatch-plugin-demo   # 2. 真装示例插件（必须 pip install）
CAMWATCH_STUB=0 CAMWATCH_DETECTOR_IMPL=demo camwatch --check  # 3. 预检契约，确认 [可用] detector=demo (契约 1.1)、事件订阅 incident.demo、插件路由 routes.demo 与宠物 re-ID 段落
CAMWATCH_STUB=0 CAMWATCH_DETECTOR_IMPL=demo camwatch --check --deep  # 可选：构造组件并校验形状/签名
```

示例插件刻意声明 `camwatch_contract = "1.1"`（组件/事件）与 `"1.2"`（路由），用于持续验证旧版插件对 1.5 宿主的向后兼容；按 1.5 契约构建的插件把声明改为 `"1.5"` 即可，无需改动宿主代码（1.5 的组件守卫、failover 链、白名单与预检对 1.1 插件同样生效）。

启动后可用 `CAMWATCH_DETECTOR_IMPL=demo` / `CAMWATCH_NOTIFIER_IMPL=demo` / `CAMWATCH_FACE_GATE_IMPL=demo` 替换对应组件，并多出「示例面板」导航（`GET /api/plugins/demo/ping`）；事件订阅者 `incident.demo` 默认随装配生效（`CAMWATCH_PLUGIN_DEMO_EVENTS_OUT=/tmp/events.jsonl` 可观察收到的事件）。示例插件的 `CAMWATCH_PLUGIN_DEMO_*` 配置见其 [README](../../examples/camwatch-plugin-demo/README.md)。

CI 在 `ruff` / `mypy` 之后用 `pip install --no-deps` 真装宿主与示例插件，再跑全量 `pytest`（含 `tests/test_example_plugin.py` 的 6 例：发现、装配与 `close()`、管道调用、JSONL 通知、事件订阅进总线、`/api/health`；以及 `tests/test_plugin_routes.py` 对插件路由前缀、契约拒绝、隔离与鉴权的验收、`tests/test_event_subscribers.py` 对事件订阅的验收）。该文件以 `pytest.importorskip("camwatch_plugin_demo")` 保护，本地未装示例插件时自动跳过。

提交新插件前建议至少覆盖：工厂成功装配、契约不兼容被拒绝、`close()` 释放与管道端到端运行、事件订阅派发。`tests/test_registry.py` 的 `test_entry_point_detector_in_build_state` 与 `tests/test_event_subscribers.py` 的 `fake_events` 夹具展示了用临时 `dist-info/entry_points.txt` + `sys.path` 注入模拟第三方包的轻量做法。
