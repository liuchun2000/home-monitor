# camwatch-plugin-demo

camwatch 官方示例插件包，用最小代码演示：

- 通过 `[project.entry-points."camwatch.components"]` 被宿主自动发现；
- 在工厂函数与组件类上声明 `camwatch_contract = "1.1"`（运行时协商；刻意保持旧版本以演示与 1.5 宿主的向后兼容，按 1.5 契约构建的第三方插件同样声明 `"1.5"` 即可）；
- 实现三个组件扩展点：`detector.demo`、`notifier.demo`、`face_gate.demo`；
- 通过 `camwatch.routes` 注册 REST 路由与前端面板：`routes.demo`（`/api/plugins/demo/*` + 导航项「示例面板」）；
- 通过 `camwatch.events` 订阅事件：`incident.demo`（事件落库后经总线回调，可写 JSONL）；
- 使用宿主插件配置命名空间 `CAMWATCH_PLUGIN_DEMO_<KEY>`；
- 可选实现 `close()`，由 `AppState.shutdown()` 统一释放。

## 四步跑通

前置：先安装宿主 camwatch（见 `app/README.md`），Python 3.11/3.12。

```bash
pip install --no-deps -e ./examples/camwatch-plugin-demo   # 1. 安装示例插件（须真正 pip install）
CAMWATCH_STUB=0 CAMWATCH_DETECTOR_IMPL=demo camwatch --check  # 2. 预检契约（不构造实例，关注 detector=demo 与事件订阅 incident.demo 行）
CAMWATCH_DETECTOR_IMPL=demo camwatch                       # 3. 启动，检测已替换为帧差检测器
CAMWATCH_NOTIFIER_IMPL=demo CAMWATCH_PLUGIN_DEMO_OUT=/tmp/events.jsonl CAMWATCH_PLUGIN_DEMO_EVENTS_OUT=/tmp/sub-events.jsonl camwatch   # 4. 通知与事件订阅各写 JSONL
```

也可同时替换三类：`CAMWATCH_DETECTOR_IMPL=demo CAMWATCH_NOTIFIER_IMPL=demo CAMWATCH_FACE_GATE_IMPL=demo`。

## 扩展点的实现

| entry point | 类 / 函数 | 行为 | 自有配置 |
|---|---|---|---|
| `detector.demo` | `FrameDeltaDetector` | numpy 帧差，相邻帧变化超过阈值报一个 `person`（首帧建基线） | `CAMWATCH_PLUGIN_DEMO_THRESHOLD`（默认 0.02） |
| `notifier.demo` | `JsonlNotifier` | 把 `Incident` 追加写为 JSONL 行 | `CAMWATCH_PLUGIN_DEMO_OUT`（留空则空操作） |
| `face_gate.demo` | `PassThroughGate` | 固定返回 `FaceGateDecision(KNOWN, passed=True)` | 无 |
| `routes.demo` | `camwatch_plugin_demo.routes` | 提供 `GET /api/plugins/demo/ping` 与 `/ui.js`，并声明 `UI` 让前端导航出现「示例面板」 | 无 |
| `incident.demo` | `camwatch_plugin_demo.events:on_incident` | 事件落库后经 `EventBus` 回调，把事件追加写为 JSONL 行；模块声明 `camwatch_contract = "1.1"`、`camwatch_priority = 0` | `CAMWATCH_PLUGIN_DEMO_EVENTS_OUT`（留空则空操作） |

插件自有配置统一走宿主提供的命名空间 `CAMWATCH_PLUGIN_<插件名>_<键名>`：示例里 `build_notifier` 用 `settings.plugin("demo").get("out")`（等价于 `camwatch.plugins.plugin_config("demo").get("out")`），每次读取实时查环境变量，无需重启即可被新建组件感知；宿主不解析这些键，也不会在接口里暴露其值。

## 路由与前端面板

`camwatch.routes` 的入口值指向**模块**（不是对象）：模块暴露 `router: APIRouter`、可选 `camwatch_contract` 与可选 `UI = {"label": ..., "hint": ...}`。宿主会把 router 统一挂到 `/api/plugins/demo` 前缀下（插件内部只写相对路径），并自动套用登录鉴权与 CSRF 保护。声明 `UI` 后，前端启动时拉取 `/api/plugins`，在左侧导航追加「示例面板」，切过去时动态 `import('/api/plugins/demo/ui.js')` 并调用其 `mount(ctx)`。写一个带页面和接口的插件不需要改主仓任何代码，详见宿主 `docs/PLUGIN_DEVELOPMENT.md` §5。

## 事件订阅

`camwatch.events` 的入口名是 `<event>.<name>`，入口值指向**可调用对象**（不是模块）：`incident.demo = "camwatch_plugin_demo.events:on_incident"`。事件落库后，宿主 `EventBus` 先执行通知策略（优先级 100），再按 `camwatch_priority` 降序派发给第三方订阅者（本示例为 0）；`camwatch_contract` 可写在模块或 handler 上（handler 优先）。设置 `CAMWATCH_PLUGIN_DEMO_EVENTS_OUT` 后，`on_incident` 把事件以 JSON 行追加写入该文件，留空则空操作。契约不兼容或加载失败会被跳过并记入 `/api/health` 的 `plugins.event_errors`，已订阅清单见 `plugins.event_subscribers`，`camwatch --check` 会输出事件订阅预检行。详见宿主 `docs/PLUGIN_DEVELOPMENT.md` §6。

## 可选扩展点：FaceLibrary

本示例只演示识别无关的三类组件。若替换 `face` 组件，只实现 `camwatch.plugins.FaceRecognizer.recognize` 即可跑通管道；如需家人库管理页面（录入/改名/删除/重建索引），还需同时实现 `camwatch.plugins.FaceLibrary` 的五个方法（`list_people` / `add_person` / `reload_gallery` / `rename_person` / `delete_person`），否则管理接口返回 501 且前端显示只读提示。

## 许可

与宿主一致采用 AGPL-3.0-only；详见根目录 [LICENSE](../../LICENSE) 与 [NOTICE](../../NOTICE)。
