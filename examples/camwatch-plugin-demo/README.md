# camwatch-plugin-demo

camwatch 官方示例插件包，用最小代码演示：

- 通过 `[project.entry-points."camwatch.components"]` 被宿主自动发现；
- 在工厂函数与组件类上声明 `camwatch_contract = "1.1"`（P0-2 运行时协商）；
- 实现三个扩展点：`detector.demo`、`notifier.demo`、`face_gate.demo`；
- 可选实现 `close()`，由 `AppState.shutdown()` 统一释放。

## 四步跑通

前置：先安装宿主 camwatch（见 `app/README.md`），Python 3.11/3.12。

```bash
pip install --no-deps -e ./examples/camwatch-plugin-demo   # 1. 安装示例插件（须真正 pip install）
CAMWATCH_STUB=0 CAMWATCH_DETECTOR_IMPL=demo camwatch --check  # 2. 预检契约（不构造实例，关注 detector=demo 行）
CAMWATCH_DETECTOR_IMPL=demo camwatch                       # 3. 启动，检测已替换为帧差检测器
CAMWATCH_NOTIFIER_IMPL=demo DEMO_PLUGIN_OUT=/tmp/events.jsonl camwatch   # 4. 事件写入 JSONL
```

也可同时替换三类：`CAMWATCH_DETECTOR_IMPL=demo CAMWATCH_NOTIFIER_IMPL=demo CAMWATCH_FACE_GATE_IMPL=demo`。

## 三个扩展点的实现

| entry point | 类 | 行为 | 自有配置 |
|---|---|---|---|
| `detector.demo` | `FrameDeltaDetector` | numpy 帧差，相邻帧变化超过阈值报一个 `person`（首帧建基线） | `DEMO_DETECTOR_THRESHOLD`（默认 0.02） |
| `notifier.demo` | `JsonlNotifier` | 把 `Incident` 追加写为 JSONL 行 | `DEMO_PLUGIN_OUT`（留空则空操作） |
| `face_gate.demo` | `PassThroughGate` | 固定返回 `FaceGateDecision(KNOWN, passed=True)` | 无 |

示例插件使用 `DEMO_PLUGIN_*` 环境变量，不占用 `CAMWATCH_` 命名空间；**插件配置命名空间化（校验 + 热更新 + 统一文档入口）是 P1 项**，目前插件自行读取环境变量。

## 可选扩展点：FaceLibrary

本示例只演示识别无关的三类组件。若替换 `face` 组件，只实现 `camwatch.plugins.FaceRecognizer.recognize` 即可跑通管道；如需家人库管理页面（录入/改名/删除/重建索引），还需同时实现 `camwatch.plugins.FaceLibrary` 的五个方法（`list_people` / `add_person` / `reload_gallery` / `rename_person` / `delete_person`），否则管理接口返回 501 且前端显示只读提示。

## 许可

与宿主一致采用 AGPL-3.0-only；详见根目录 [LICENSE](../../LICENSE) 与 [NOTICE](../../NOTICE)。
