# camwatch 插件开发指南

> 适用基线：`camwatch 0.2.0`，公开契约版本 `CONTRACT_VERSION = "1.2"`（见 `camwatch.plugins`；1.1 新增可选管理能力 `FaceLibrary`，1.2 新增 `stream` / `tracker` / `clip_encoder` 三类结构扩展点）。
> 本文是第三方扩展组件与 REST 路由域的现行口径；功能与部署总览见 [OVERVIEW_AND_DEPLOY.md](OVERVIEW_AND_DEPLOY.md)。

## 1. 扩展方式

> **官方示例插件**：仓库根 [examples/camwatch-plugin-demo](../../examples/camwatch-plugin-demo/README.md) 是可直接 `pip install` 跑通的参考实现（detector / notifier / face_gate + 契约声明），见 §6 三步跑通。

camwatch 通过 Python 标准 `importlib.metadata.entry_points` 发现第三方组件，无需修改主仓代码：

```toml
# 第三方包 pyproject.toml
[project.entry-points."camwatch.components"]
detector.acme = "acme_camwatch:build_detector"
vlm.acme = "acme_camwatch:build_vlm"
face_gate.acme = "acme_camwatch:build_face_gate"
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

REST 路由域另有自动发现机制：在 `camwatch/api/routes/` 下新增 `<domain>.py` 并定义 `router = APIRouter(prefix="/api")` 即被聚合；这属于主仓内二次开发，不走 entry_points。

## 2. 公开契约与版本

**所有插件只应导入 `camwatch.plugins` 与 `camwatch.registry`**，不要依赖 `camwatch.vision.*`、`camwatch.pipeline.*`、`camwatch.api.*` 等内部实现路径（它们是 0.x 阶段可重构的内部结构）。

```python
from camwatch.plugins import (
    CONTRACT_VERSION, COMPONENT_KINDS, Factory,
    Detector, Detection, TrackableDetector,
    VlmAnalyzer, VlmVerdict,
    PoseEstimator, FallAssessment,
    FaceRecognizer, FaceAssessment, FaceLibrary, supports_face_library,
    Notifier,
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

装配前由 `registry.check_contract` 校验，宿主契约为 `CONTRACT_VERSION`（单一定义源在 `camwatch.registry`，`camwatch.plugins` re-export）。兼容规则（单主版本号整数比较）：

| 插件声明 | 宿主 1.2 | 结果 |
|---|---|---|
| `1.0` / `1.1` / `1.2` | ✅ | 兼容，记录声明值（`/api/health` 的 `components.contracts` 可见） |
| `1.3` | ❌ | 插件按更新的契约构建，拒绝并提示升级 camwatch |
| `2.0` / `0.9` | ❌ | 主版本不兼容，拒绝并提示升级 camwatch 或适配插件 |
| 未声明 | ⚠️ | 1.x 期间按兼容处理并告警一次，`contracts` 记 `"undeclared"`；**2.0 起改为直接拒绝** |

不兼容的插件**不会被构造实例**（工厂体不执行），记入 `component_errors` 并走既有降级路径：关键组件退回内置默认，可选组件置 `None`。若工厂未声明而组件类声明了不兼容契约，则先调用可选 `close()` 再拒绝。

启动前可用 `camwatch --check` 预检（`registry.preflight`，不构造实例），输出每类实现的契约与 `[可用]` / `[不兼容]`，任一不兼容即返回退出码 1。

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

## 3. 九类扩展点

| kind | 配置键 | 默认实现 | 契约方法 | 装配时机 |
|---|---|---|---|---|
| `detector` | `CAMWATCH_DETECTOR_IMPL` | `yolo` | `detect(frame) -> list[Detection]` | 进程级单例，多路共享 |
| `vlm` | `CAMWATCH_VLM_IMPL` | `openai_compatible` | `analyze(frames, prompt, schema, *, ...) -> VlmVerdict` | 进程级单例，经 `GlobalVlmExecutor` 包装 |
| `pose` | `CAMWATCH_POSE_IMPL` | `yolo` | `estimate(frame, boxes=None) -> FallAssessment \| None` | `CAMWATCH_POSE_ENABLED=1` 时装配 |
| `face` | `CAMWATCH_FACE_IMPL` | `insightface` | `recognize(frame, boxes=None, *, threshold=None, reference_top_k=0, min_face_px=None) -> FaceAssessment`；可选管理能力 `FaceLibrary`（见下） | `CAMWATCH_FACE_ENABLED=1` 时装配 |
| `notifier` | `CAMWATCH_NOTIFIER_IMPL` | `mqtt` | `publish(incident) -> bool`、`close()` | 经 `PolicyNotifier` 包装 |
| `face_gate` | `CAMWATCH_FACE_GATE_IMPL` | `three_band` | `decide(ctx) -> FaceGateDecision` | 进程级单例，演示模式也生效 |
| `stream` | `CAMWATCH_STREAM_IMPL` | `video` | `read(*, latest=True)`、`close()`、`health() -> dict`（可选 `ensure_fresh`），见 `StreamSource` | 每路摄像头独立构造，演示模式固定合成流 |
| `tracker` | `CAMWATCH_TRACKER_IMPL` | `yolo` | `track(frame, *, persist=True) -> list[Detection]`，见 `Tracker` | `CAMWATCH_TRACK_ENABLED=1` 且该路开启跟踪时构造 |
| `clip_encoder` | `CAMWATCH_CLIP_ENCODER_IMPL` | `ffmpeg` | `write(frame)`、`close()`，见 `ClipEncoder` | 每个事件录像片段独立构造 |

工厂签名（`settings` 是 `camwatch.config.Settings`，Pydantic 模型，包含全部 `CAMWATCH_*` 配置项）：

| 类别 | 工厂签名 |
|---|---|
| `detector` / `vlm` / `pose` / `face` / `notifier` / `face_gate` | `(settings) -> 组件实例` |
| `stream` / `tracker` | `(settings, camera) -> 实例`（`camera` 为 `camwatch.models.Camera`） |
| `clip_encoder` | `(settings, path, width, height, fps) -> 实例` |

关键契约约定：

- **Detector / TrackableDetector**：帧为 OpenCV BGR `numpy.ndarray`；`Detection(class_name, confidence, bbox=(x1,y1,x2,y2), track_id=-1)`。若要支持跨帧身份跟踪（`CAMWATCH_TRACK_ENABLED=1`），组件需额外实现 `track(frame, *, persist=True) -> list[Detection]` 并填充 `track_id`；否则 camwatch 会**关闭该路跟踪并告警，绝不会静默回退到内置 YOLO 检测器**。
- **VlmAnalyzer**：`frames` 为 BGR 帧列表，`schema` 为规则声明的 JSON Schema；需返回 `VlmVerdict(is_event, confidence, reason, raw, ...)`。失败时务必按语义填写 `error`、`error_class`（`http_transient` / `http_permanent` / `network` / `parse` / `config` / `contract_mismatch` / `queue_*`）与 `retryable`，否则会影响重试、降级与状态统计。
- **FaceRecognizer / FaceLibrary**：`recognize` 签名为 `(frame, boxes=None, *, threshold=None, reference_top_k=0, min_face_px=None)`；参数含义与内置 `InsightFaceRecognizer` 一致，管道会以完整关键字参数调用。**家人库管理是可选能力**：`FaceLibrary` 协议包含 `list_people()`、`add_person(name, image, save=True)`、`reload_gallery()`、`rename_person(old, new)`、`delete_person(name)` 五个方法（`supports_face_library(face)` 判定）。只实现 `FaceRecognizer` 时，`/api/faces` 返回 `library_capable: false`，写接口（录入/改名/删除/重建索引）返回 **501** 并提示缺少 `FaceLibrary`；实现了全部五个方法则管理页面与内置实现等价。
- **StreamSource / Tracker / ClipEncoder**（1.2 结构扩展点）：`StreamSource.read(*, latest=True)` 返回 BGR 帧或 `None`，`health()` 返回含 `reconnects` / `last_frame_age_s` 等键的字典（宿主同步到 `/api/status`），`close()` 释放连接；`Tracker.track(frame, *, persist=True)` 返回带 `track_id` 的 `Detection` 列表，显式配置的 tracker 优先于 detector 自带的 `track()`；`ClipEncoder` 由 `RecordingManager` 逐片段调用 `write(frame)` / `close()`，使用第三方编码器时不检查系统 ffmpeg。三者契约不兼容或构造失败时分别退回内置 `video` / `yolo` / `ffmpeg` 并告警。
- **FaceGatePolicy**：`decide(ctx)` 为纯计算，不写 `RuleRuntime`、不打日志，返回 `FaceGateDecision(decision, passed, reason, note, log)`；决策值与历史证据 JSON 兼容（`stranger` / `uncertain` / `known` / `skip`）。规则级阈值随 `FaceGateContext` 传入，策略对象保持无状态。

## 4. 生命周期与降级

- 组件可选实现 `close() -> None`：应用关闭时 `AppState.shutdown()` 会对 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notifier`（经 `PolicyNotifier` 转调）统一调用，异常只记日志、不阻断其它资源释放。建议释放模型、网络连接与后台线程。
- 工厂抛异常时会记入 `component_errors` 并可经 `/api/health` 查看；关键组件（`detector` / `vlm` / `notifier` / `face_gate`）退回内置默认，可选初筛（`pose` / `face`）置 `None` 并退回纯 VLM 判断。
- 演示模式（`CAMWATCH_STUB=1`）固定使用 Stub 视觉组件，`*_impl` 仅对 `notifier` 与 `face_gate` 生效。
- `/api/health` 的 `components` 字段暴露 `contract_version`、`impls`（九类实际生效实现名，未装配/关闭为 `null`，装配失败回退时显示默认实现名）、`contracts`（每类实际生效实现声明的契约版本，当前宿主为 `"1.2"`，另有 `"1.0"`/`"1.1"`/`"undeclared"`/`null`）、`available`（每类可用实现列表）、`capabilities`（组件可选能力，目前为 `{"face_library": bool}`）与 `errors`，可用于确认插件是否真正装配成功。

## 5. 安全与许可

- `entry_points` 是**进程内代码执行**，第三方插件等同被信任的代码，只应安装来源可靠的包。
- 主仓采用 AGPL-3.0-only；以网络服务形式提供 camwatch 时须遵守第 13 节向交互用户提供源码。第三方插件若与 camwatch 形成结合作品，其许可兼容性需自行评估（见根目录 [NOTICE](../../NOTICE)）。
- 默认人脸实现依赖的 `insightface buffalo_l` 预训练模型仅限非商业学术研究，商用需自行取得模型授权或关闭人脸比对；替换为人脸组件时请同样核对模型许可。

## 6. 官方示例插件与本地验证

仓库根 `examples/camwatch-plugin-demo/` 是官方示例包，演示 `entry_points` 发现、契约版本声明、三个扩展点与 `close()` 生命周期。从仓库根三步跑通：

```bash
pip install --no-deps -e ./app                            # 1. 安装宿主（如已装可跳过）
pip install --no-deps -e ./examples/camwatch-plugin-demo   # 2. 真装示例插件（必须 pip install）
CAMWATCH_STUB=0 CAMWATCH_DETECTOR_IMPL=demo camwatch --check  # 3. 预检契约，确认 [可用] detector=demo (契约 1.1)
```

启动后可用 `CAMWATCH_DETECTOR_IMPL=demo` / `CAMWATCH_NOTIFIER_IMPL=demo` / `CAMWATCH_FACE_GATE_IMPL=demo` 替换对应组件；示例插件的 `DEMO_PLUGIN_*` 配置见其 [README](../../examples/camwatch-plugin-demo/README.md)。

CI 在 `ruff` / `mypy` 之后用 `pip install --no-deps` 真装宿主与示例插件，再跑全量 `pytest`（含 `tests/test_example_plugin.py` 的 5 例：发现、装配与 `close()`、管道调用、JSONL 通知、`/api/health`）。该文件以 `pytest.importorskip("camwatch_plugin_demo")` 保护，本地未装示例插件时自动跳过。

提交新插件前建议至少覆盖：工厂成功装配、契约不兼容被拒绝、`close()` 释放与管道端到端运行。`tests/test_registry.py` 的 `test_entry_point_detector_in_build_state` 展示了用临时 `dist-info/entry_points.txt` + `sys.path` 注入模拟第三方包的轻量做法。
