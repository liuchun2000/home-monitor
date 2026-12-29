# camwatch 项目总览与部署指南

> **文档定位**：本文是项目总览、功能现状与部署方式的**唯一现行口径**。
> 适用代码基线：`2026-12-25`（`camwatch.__version__ = 0.2.0`，单一来源见 `camwatch/__init__.py`），全量测试 `607 collected / 606 passed / 1 skipped`（跳过项为需要真实 MQTT broker 的 `--live` 测试；CI 真装 `examples/camwatch-plugin-demo` 后运行），CI（`.github/workflows/ci.yml`）分三类 job：`lint`（ruff + mypy + 前端 `node --check`，覆盖 125 个 Python 源文件，并校验 `requirements-*.lock` 与 `pyproject.toml` 一致）、`test` 矩阵（Ubuntu Python 3.11/3.12 + macOS 3.12 smoke，按 `--require-hashes` 锁文件安装）、`package`（构建 wheel 校验 PEP 639 许可元数据与 `project.urls`，干净环境安装后跑 `camwatch --check`）；覆盖率门禁 `--cov-fail-under=89` 仅在 Ubuntu + 3.12 主环境启用（当前基线 90.9%，见 §13.3）。
>
> 与 `README.md`、`REAL_MODE_SETUP.md`、`USER_GUIDE.md` 中旧内容冲突时，以**本文 + 当前代码**为准；功能状态、安装与部署运维以本文为准，参数/配置/界面/API 以 `USER_GUIDE.md` 为准，本机脚本与现场操作以 `USAGE.md` 为准，第三方组件扩展以 [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md) 为准；`docs/` 下其余文档保留为专题资料。
> 本文所有"状态"均按代码实际实现标注；"预置默认"与"线上库当前值"分开描述，避免把现场调过的参数当成代码默认。

---

## 1. 项目是什么

**camwatch** 是一个可自托管的家庭监控应用。它按「空间 → 摄像头 → 事件规则」组织，核心是一条**按业务事件动态调速的采样管道**：

```
OpenCV 拉流取帧 → YOLO 关联物检测 → 确定性初筛（姿态 / 人脸） → 加密采样 + 时序窗口
                                                      → VLM 多帧判定 → 事件落库
                                                      → 证据图 / 录像片段 / 标注 / 评估 / MQTT 通知
```

设计目标：

- **不是 7×24 全量分析**：平时低频巡检（如 5s/帧），命中关联物并通过初筛后才切到高频加密采样（如 0.25s/帧），把窗口内多帧交给 VLM 判定。
- **确定性初筛先挡住明显不是事件的帧**：摔倒先看人体姿态几何是否倒地并持续确认；陌生人先比对家人库人脸，确认"不是家人"才进入后续链路。
- **本地优先**：VLM 走 OpenAI 兼容接口，可指向本机 Ollama，截图不出户；YOLO/姿态/人脸均在本地推理。
- **配置即热更新**：空间、摄像头、规则、通知策略修改后自动同步运行中的 worker，无需重启。
- **单机自洽**：SQLite 持久化（WAL），不依赖外部数据库；MQTT、MediaMTX、ffmpeg、Ollama 均为可选或可替换组件。

**明确边界**：

- 应用本身**不是媒体服务器**，不接收 RTSP 推流；始终通过 OpenCV 拉流（摄像头直连或经 MediaMTX 中转）。
- 应用只录**事件触发前后片段**，不做 7×24 连续录像；需要连续录像请开启 MediaMTX 自带录像并配置保留时长。
- 默认**内置账号登录（admin/admin，首登强制改密）+ 会话 Cookie/CSRF + 可选服务级 Bearer 令牌**；但仍无多角色权限/HTTPS，默认只监听 `127.0.0.1`，不要直接暴露公网（MediaMTX 视频端口也需另行加固）。
- 预置规则不等于"现场已验证准确率"；仓库内测试均为 stub/合成流/临时目录，真实摄像头准确率需按现场样本验收。

### 1.1 预置事件规则（代码初始默认值）

唯一事实来源：`camwatch/rule_specs.py → PRESET_RULES`（首次启动写入数据库；之后界面修改或 `scripts/sync_rules.py` 会改变线上库的值）。

| 规则 ID | 名称 | 触发方式 | 关联物 | 巡检 / 加密 / 窗口 | 送 VLM 帧数 | 冷却 | 级别 | 初筛 |
|---|---|---|---|---|---:|---:|---|---|
| `fall` | 摔倒 | object | `person` | 5s / 0.25s / 4s | 8 | 30s | critical | 姿态：`pose_fall_threshold=0.6`，`pose_confirm_s=2.0` |
| `stranger` | 陌生人 | object | `person` | 3s / 0.5s / 3s | 6 | 60s | high | 人脸：`face_threshold=0.45`，`face_empty_as_stranger=true`，**`face_authoritative=false`** |
| `pet_appear` | 宠物出现 | object | `cat,dog` | 5s / 0.5s / 3s | 6 | 60s | medium | — |
| `window_open` | 窗户未关 | schedule | 无 | 120s 单帧快照 | 1 | 300s | medium | — |
| `water_leak` | 漏水 | schedule | 无 | 180s 单帧快照 | 1 | 600s | critical | — |

> **注意**：`face_authoritative` 在 `rule_specs.py` 中的初始值是 `false`（人脸不确定带交 VLM 参考照仲裁）；现场部署可在规则或摄像头 overrides 中改为 `true`（以人脸为最终裁决、不调用 VLM）。例如本仓库本地 `app/data/camwatch.db` 里 `stranger` 已被现场改为 `true`，这是**运行数据**，不是代码默认值。

其他规则默认值：`object_min_confidence=0.35`（fall 0.4 / stranger 0.45 / pet 0.35）、`confidence_threshold=0.6`、`trigger_mode=object`、`window_s=3.0`、`active_interval_s=0.3`、`vlm_max_frames=6`、`cooldown_s=10.0`、`use_pose=false`、`use_face=false`、`candidate_first=false`、`candidate_notify=true`。

---

## 2. 当前功能状态总表（与代码一致）

状态口径：

- **已实现**：代码、接口、界面或后台链路均已落地，并有对应自测。
- **已实现（默认关）**：功能完整，但需要显式配置/开关才启用。
- **已实现（需外部依赖）**：代码已接好，缺依赖时明确降级或提示。
- **部分实现**：只覆盖了链路中的一部分，文档中写明缺口。
- **未实现**：仓库当前没有对应代码。

| 领域 | 能力 | 状态 | 代码事实 / 说明 |
|---|---|---|---|
| 空间 | 空间增删改查 | 已实现 | `api/routes/spaces.py`；删除时仍有关联摄像头、宠物档案或区域返回 400，防止悬空引用 |
| 摄像头 | 增删改查、4 种来源（`direct`/`mediamtx`/`file`/`device`） | 已实现 | `api/routes/cameras.py`；`mediamtx` 且 `pull_url` 为空时按 `ingest_path` 自动拼接 |
| 摄像头 | 测试流（probe，带硬超时） | 已实现 | `POST /api/cameras/{id}/probe`；`VideoStream.probe()` |
| 摄像头 | 独立连接寿命 `stream_max_age_s` | 已实现 | 摄像头字段，默认 `0`=不周期重建；在界面编辑，不再由全局开关主导 |
| 摄像头 | 规则绑定与按机位参数覆盖 | 已实现 | `CameraRule.overrides` 白名单：`face_min_px`、`face_threshold`、`use_face`、`face_authoritative` |
| 摄像头 | 摄像头级通知策略 | 已实现 | `Camera.notify_policy`（静默/去重/摘要），未配置沿用全局默认 |
| 摄像头 | ONVIF 发现与获取 RTSP 地址 | 已实现 | 匿名扫描 `GetServices` + WS-Security `GetStreamUri`；凭据不落库、不写日志 |
| 摄像头 | 实时预览 | 已实现（需外部条件） | `GET /api/cameras/{id}/snapshot` 复用 worker 共享帧（JPEG 轮询 5fps）；HLS 需 MediaMTX 开 `hls: yes` 并用 `/vendor/hls.min.js`，`CAMWATCH_PREVIEW_MODE=auto` 失败回退快照 |
| 看板 | 综合监控看板最多 9 路 | 已实现 | `GET/PUT /api/dashboard` 持久化；每格独立预览，支持放大/移除 |
| 摄像头 | 删除级联清理 | 已实现 | 停 worker → 删除事件/标注/漏报/冷却 → 清理证据图、片段及摄像头目录 |
| 管道 | `object` / `schedule` / `motion` 三种触发 | 已实现 | `TriggerMode`；`motion` 为 C1 运动分级触发，需规则选 motion 且 `CAMWATCH_MOTION_ENABLED=1`（代码默认开） |
| 管道 | 两阶段动态采样、预触发小图、VLM 续帧 | 已实现 | `pipeline/sampler.py` + `worker_parts/*`；`prefetch` 默认开，`vlm_keepalive` 默认 1.0s |
| 管道 | 热更新与手动同步 | 已实现 | 写操作后自动 `supervisor.sync()`；`POST /api/pipeline/sync` |
| 管道 | 冷却按「摄像头 + 规则」记录/重置 | 已实现 | SQLite `cooldowns` 表；`CAMWATCH_COOLDOWN_PERSIST` 默认 0 仅控制启动时是否恢复，写入始终进行 |
| 管道 | 长跑流健康与自动重连 | 已实现 | 连续失败/失败突发/画面卡死/连接寿命四类信号；参数见 `PipelineSettings` |
| 视觉 | YOLO 目标检测 | 已实现 | `vision/detector.py`；`yolov8n.pt`，CPU/GPU 可配 |
| 视觉 | 摔倒姿态初筛 | 已实现 | `vision/pose.py`；`yolov8n-pose.pt`，姿态几何 + 持续确认 + 关键点误报防护 + ROI |
| 视觉 | 陌生人家人库初筛 | 已实现（需外部依赖） | `vision/face/`（recognizer / gallery / stub）；需 `insightface==0.7.3` + `onnxruntime==1.20.1`，缺失时 `/api/health` 标 `face_ready=false` 并自动退回纯 VLM；支持相似度地板、不确定带、跨帧投票、远景小脸二次放大 |
| 视觉 | ROI 裁剪 | 已实现 | `vision/roi.py`；人框小且放大收益足够时裁剪后检测，VLM 仍看全幅 |
| 视觉 | 跨帧身份跟踪（ByteTrack + 锚点） | 已实现（默认关） | `vision/identity.py` + `YOLO.track()`；全局 `CAMWATCH_TRACK_ENABLED=0`，可按摄像头三态覆盖（沿用/强制开/强制关） |
| 视觉 | 家人库管理 | 已实现 | 列表/多图上传/删除照片/重命名/删除/重建索引；支持 Pillow 解码 HEIC（`pillow-heif`） |
| VLM | OpenAI 兼容多帧判定 | 已实现 | `vision/vlm/`（client / parsing / contract / errors / stub）；支持别名/字符串布尔/百分号置信度/markdown 等宽松归一化 + `vlm_schema` 校验 |
| VLM | 上下文预算裁帧与 400 自愈 | 已实现 | 按 `CONTEXT - OUTPUT_RESERVE - PROMPT` 预算提交前主动抽帧；识别上下文超限后帧数减半重试 |
| VLM | 错误分类与有限重试 | 已实现 | 瞬态（超时/429/5xx/408/网络）有限重试；确定性（4xx/缺依赖/非 JSON/契约不匹配）直接失败；`vlm_retries`/`vlm_hard_failures` 计数 |
| VLM | 全局优先级队列 C3 | 已实现（默认开） | `vision/vlm_executor.py`；按 severity 优先级、有界队列、并发上限默认 1、等待超时 240s、深度趋势与积压告警 |
| VLM | 未命中退避 | 已实现 | 代码默认 `CAMWATCH_VLM_MISS_BACKOFF_S=0`（不退避）；`.env.example` 模板给出的推荐值是 `20` |
| VLM | VLM 失败降级为姿态告警 | 已实现（默认关） | `CAMWATCH_VLM_FALLBACK_TO_POSE=0`；开启后仅 `use_pose` 规则硬失败时用姿态几何兜底，并周期探测 VLM 恢复 |
| 事件 | 事件落库、证据图、结构化 evidence | 已实现 | SQLite schema v6（`PRAGMA user_version=6`），`Incident` 含 `event_ts`/`created_ts`/`evidence`/`frame_path`/`clip_path` |
| 事件 | 候选先行 C2 | 已实现（规则级默认关） | `candidate_first=true` 时门控通过先落 `<rule>_candidate`；`candidate_notify` 控制粗判是否立即告警；复核状态 `confirmed/false_positive/pending/coarse_only/failed/superseded/pose_fallback` |
| 事件 | 人工标注（单条/批量/历史时间线） | 已实现 | 标注标签 `unreviewed/confirmed/false_positive/ignored/needs_review`；`annotations` 审计表；保留旧 `note` 接口 |
| 事件 | 事件检索、分页、CSV 导出 | 已实现 | `GET /api/incidents/search`（摄像头/空间/类型/级别/标注/复核态/时间范围/排序/分页）；`GET /api/incidents/export.csv` 上限 5000 行并带截断头 |
| 事件 | 删除/批量删除/清空全部 | 已实现 | 同步删除证据图与片段；清空全部还会清理 `clips_dir` 下孤儿/临时片段与空目录 |
| 录音片段 | 事件触发前后视频片段 | 已实现（需 ffmpeg） | `recording/`（manager / encoder / handle）；默认开，前 5s/后 15s/补尾 2s/最长 30s，640px@10fps H.264 MP4；缺 ffmpeg 自动停用不阻塞主链路 |
| 录音片段 | 保留策略与回放 | 已实现 | 按 7 天 / 10GB 最旧优先清理；`GET /api/incidents/{id}/clip` 支持 Range 206 |
| 通知 | MQTT 事件发布 | 已实现（默认关） | `notify.py` + `paho-mqtt`；主题 `<prefix>/<camera_id>/<incident_type>`，JSON 含 `timezone`；未启用/缺 paho 自动 Noop；策略裁决（静默/去重/摘要）在 `notify_policy.py` |
| 通知 | 静默时段 / 去重聚合 / 窗口摘要 | 已实现 | `PolicyNotifier`：摄像头级 `quiet_windows`（跨天、按起始日、`allow_critical` 穿透）、`dedup_window_s`、`dedup_scope=rule/type/camera`、`summary_notify`；决策写回 `evidence.notify_decision`，默认不静默不去重 |
| 通知 | 邮件 / 手机推送 | 未实现 | 当前内置 MQTT 与 HA 服务通知；邮件 / 手机推送可由第三方 `notifier` 插件或 Node-RED 订阅 MQTT 主题实现 |
| 通知 | Home Assistant 原生集成（M7） | 已实现（可选，默认关） | `camwatch/ha.py`：`HaDiscoveryService` 通过 MQTT Discovery（保留消息）发布传感器 `binary_sensor`（`device_class=moisture/window`）与事件 `event` 实体配置、状态/属性与 availability（LWT `offline`），支持 `POST /api/ha/discovery/refresh` 全量重发与清理失效 retained；`HaNotifier` 作为内置 `notifier` 实现 `ha`（`CAMWATCH_NOTIFIER_IMPL=ha` 或 `CAMWATCH_NOTIFIER_IMPLS=mqtt,ha`）调用 HA REST `POST /api/services/<domain>/<service>` 推送通知（默认 `persistent_notification.create`）；`/api/health` 新增 `home_assistant`（`discovery` / `notify`）段 |
| 评估 | 漏报/负样本区间标记 | 已实现 | `miss_reports` 表；类型 `missed` / `no_event_interval`；接口增删查 |
| 评估 | 汇总指标与导出 | 已实现 | `/api/evaluation/summary` 按摄像头/规则分层输出标注分布、召回率、误报率、延迟统计；`/api/evaluation/export` 支持 CSV/JSONL |
| 扩展 | 第三方插件路由与前端面板 | 已实现 | `camwatch.routes` entry_points 挂载到 `/api/plugins/<name>`（统一鉴权、契约校验、失败隔离、白名单过滤），插件名白名单校验、同名入口全部拒绝、路径不得越界/重复注册，`UI` 仅允许 `label`/`hint` 且必须提供 `GET /ui.js`（入口固定不可改写）；`GET /api/plugins` 清单 + 前端导航动态挂载 `ui.js`；`--check` 预检（不挂载）；示例插件内置「示例面板」 |
| 扩展 | 第三方事件订阅 | 已实现 | `camwatch.events` entry_points（`<event>.<name>`，如 `incident.demo`）在事件落库后经进程内事件总线 `EventBus` 派发；`camwatch_contract` 契约校验、`camwatch_priority` 排序（宿主通知策略 100）、失败隔离记入 `plugins.event_errors`、`/api/health` 暴露 `plugins.event_subscribers`；`--check` 预检 |
| 扩展 | 宠物 re-ID 解析器 | 已实现（默认物种级） | `camwatch.pet_reid` entry_points（入口名 `<name>`，如 `acme`），入口值为带 `resolve(observation) -> str \| None` 的对象、同签名函数或零参类；`camwatch_contract` 协商、受 `CAMWATCH_PLUGIN_ALLOWLIST`（目标 `pet_reid.<name>`）约束；未配置/失败/不兼容回退内置 `SpeciesOnlyResolver`，`/api/health` 的 `pets.resolver` 暴露生效解析器；`--check` 预检 |
| 扩展 | 多品牌摄像头云台控制 | 已实现（按插件装配） | `camwatch/camera_control/` 包内默认实现与外部 `camwatch.camera_control` entry_points（`<brand>.<key>` 或单段名）并发加载，按摄像头型号精确匹配 > 品牌默认解析；新增/修改摄像头后台尽力获取 ONVIF 设备信息入库，打开实时监控时按已有信息（或按需探测）自动检测并仅在有匹配驱动时开放控制条（方向键/停止/预置点/归位，按住连续移动、松开自动停）；`/api/camera-control/*` 统一鉴权；`CAMWATCH_PLUGIN_ALLOWLIST`（如 `dahua.*`）过滤、`--check` 预检；包内默认实现 `dh_camera_control.py`（DH-E6A-5M Pro ONVIF PTZ，大华默认控制方式） |
| 存储 | 可选仓储能力 `ZoneRepository`（M5） | 已实现 | 区域 / 绑定 / 规则状态（schema v6 `watch_zones` / `zone_bindings` / `zone_states`）；**不并入** `Storage` 必选协议，存储未实现时 `/api/zones*` 503、`/api/health` `zones.available=false`，worker 退回全幅与内存状态 |
| 存储 | 可选仓储能力 `SensorRepository`（M6） | 已实现 | 传感器历史读数 / 最新状态（schema v6 `sensor_events` / `sensor_states`）；**不并入** `Storage` 必选协议，存储未实现时 `/api/sensors*` 503、`/api/health` `sensors.available=false`，融合与状态恢复降级 |
| 传感器 | 外部水浸/门窗传感器输入与 VLM 融合（M6） | 已实现 | `camwatch/sensors.py::SensorFusionService`：`POST /api/sensors/events` 或 MQTT（`CAMWATCH_SENSOR_MQTT_ENABLED=1`，订阅 `<prefix>/#`）输入 `water_leak`（`wet`/`dry`）与 `window`（`open`/`closed`）读数，落 `sensor_events`（历史）并 upsert `sensor_states`（PK 空间+传感器）；`ZoneEvaluator` 按「空间+启用绑定同类型区域+schedule 规则」镜像到 worker 运行态（active 置强制复核、翻转触发复核）；`fuse_verdict` 在 `CAMWATCH_SENSOR_FUSION_ENABLED=1` 时融合 VLM 判定（开启覆盖未命中 / 一致 / 关闭冲突标注）；状态可 `DELETE /api/sensors/states/{space_id}/{sensor_id}` 清除并重置运行态 |
| 健康 | 组件真实可用性与 VLM 探测 | 已实现 | `/api/health` 区分声明启用与 `pose_ready/face_ready/detector_ready`、`vlm_reachable`、存储与录制统计；`components` 暴露 `contract_version`、`impls`、`contracts`、`validation`（结构化校验报告）、`sources`（实现来源）、`guards`（守卫/熔断状态与 failover/fanout 统计）、`members`、`allowlist`、`available`、`capabilities`（如 `face_library`）与 `errors`；`plugins` 暴露第三方路由/事件订阅者清单、白名单及失败原因；`event_bus` 暴露事件总线模式与派发统计；`home_assistant` 暴露 MQTT Discovery 与 HA 通知通道状态 |
| 健康 | 系统健康告警接口 | 已实现（接口） | `/api/health/alerts`：摄像头离线、画面卡死、VLM 不可达、磁盘水位（80% warning / 95% critical），需持续 `CAMWATCH_HEALTH_SUSTAIN_S` 秒；**只提供接口，无页面展示/无主动推送** |
| 运维 | 时区、日志文件与轮转 | 已实现 | `CAMWATCH_TIMEZONE` 默认 `Asia/Shanghai`；单文件 10MB 轮转、最多 5 个备份、总量 50MB 上限 |
| 安全 | 登录鉴权（方案 A） | 已实现 | 默认账号 `admin/admin` 首登强制改密；浏览器 Session Cookie（HttpOnly/SameSite=Lax）+ 写请求 `X-CSRF-Token`；保护全部 `/api`（白名单：`/api/health`、`/api/auth/login\|me\|logout`）与 `/docs`、`/redoc`、`/openapi.json` |
| 安全 | 服务级 Bearer 令牌 | 已实现 | `CAMWATCH_API_TOKEN` 非空时供 curl/脚本/健康检查使用（`Authorization: Bearer` 或 `X-API-Key`），免 CSRF、不受改密影响；首页静态资源放行，证据图走鉴权接口 |
| 安全 | 多用户/角色/HTTPS | 未实现 | 仅单管理员；建议内网/VPN 使用，或置于带认证的反向代理之后 |
| 安全 | RTSP 凭据加密、日志脱敏 | 未实现 | 凭据可能明文存在于 `.env`、摄像头 `pull_url`（DB JSON）中；注意文件权限与备份保护 |
| 安全 | 人脸活体检测 | 未实现 | 照片/屏幕可能被当成真人 |
| 事件类型 | 宠物出现检测 | 已实现 | 预置 `pet_appear`（object + VLM） |
| 事件类型 | 宠物丢失/回家（跨摄像头状态机） | 已实现 | `camwatch/pets.py::PetPresenceService`：按「空间+物种」聚合跨摄像头观测（优先读 worker 记录的 `gates.hit_classes`），`unknown → home`（首次看到）→ `lost`（空间内超过阈值无观测，派发 `pet_lost`）→ `home`（再次看到，派发 `pet_returned`），事件落 `pet_events` 并上事件总线；可选仓储能力协议 `PetRepository`（默认 SQLite schema v4），存储未实现时降级（`/api/pets*` 503、`/api/health` `pets.available=false`）；个体 re-ID 走可选插件 `camwatch.pet_reid`，内置仅物种级；支持 `/api/pets/observe` 手动观测与 `/api/pets/evaluate` 立即评估 |
| 事件类型 | 窗户未关 | 已实现（含外部传感器融合，M6） | 定时快照 + VLM + 长周期静止门控（默认仅 `idle_interval_s≥60s` 启用，最多 600s 强制复核）+ 状态翻转才告警；支持空间级区域 ROI（`WatchZone`/`ZoneBinding`，schedule 规则按区域裁剪送 VLM）与规则状态持久化（`ZoneState`，跨重建/重启延续翻转基线）；可选接入门窗传感器输入（`POST /api/sensors/events` / MQTT，`SensorFusionService` 镜像运行态与 `fuse_verdict` 融合，见 §6.1） |
| 事件类型 | 漏水/积水 | 已实现（含外部传感器融合，M6） | 定时快照 + VLM + 同上静止门控；支持空间级区域 ROI 裁剪与状态持久化（同窗户口径）；可选接入水浸传感器输入（HTTP/MQTT，`water_leak` 的 `wet`/`dry` 翻转触发强制复核并参与 VLM 融合，见 §6.1） |
| 视频 | 7×24 连续录像 | 未内置 | 可选用 MediaMTX `record: yes`（示例 `mediamtx.yml` 默认 `record: no`），务必自行设置 `recordDeleteAfter` |
| 验证 | 真实摄像头/准确率验收 | 待现场完成 | 仓库自测全绿只证明代码链路；摔倒/陌生人/窗户/漏水召回率与误报率需按现场样本实测，当前不能当唯一安全报警器 |

---

## 3. 核心工作原理

### 3.1 状态机与触发模式

每条启用的摄像头对应一个独立 worker，状态：`stopped`、`connecting`、`idle`、`triggered`、`vlm`、`cooldown`、`error`。

| 模式 | 行为 | 适用 |
|---|---|---|
| `object` | YOLO 命中 `trigger_classes` 且通过门控后，按 `active_interval_s` 加密采样，累积 `pre_buffer_s + window_s` 窗口后送 VLM | 摔倒、陌生人、宠物 |
| `schedule` | 无关联物，按 `idle_interval_s` 取单帧送 VLM；状态翻转才产生事件；长周期规则带画面无变化门控 | 窗户、漏水 |
| `motion` | 门控与窗口流程同 `object`；额外用缩略帧灰度差产生运动信号，运动期把评估节拍提到 `active_interval_s`，静止后回退 `idle_interval_s` 兜底 | 降低发现延迟（需新建/改规则触发方式为 motion） |

硬约束（`EventRule` 模型校验，违反返回 400）：`object`/`motion` 要求 `window_s > 0`；`window_s > 0` 时 `active_interval_s < window_s`；`verdict_key`/`confidence_key` 必须存在于 `vlm_schema.properties`；boolean 判定字段要求 `verdict_value` 为布尔。

### 3.2 确定性初筛与调用量治理

- **姿态（fall）**：`assess_pose()` 用 COCO-17 关键点算 0~1 倒地分（躯干角 0.50 + 框宽高比 0.30 + 髋部高度 0.20）；需 `score ≥ pose_fall_threshold` 且持续 `pose_confirm_s`；默认要求躯干角可算且有效关键点 ≥4（`CAMWATCH_POSE_REQUIRE_ANGLE`/`CAMWATCH_POSE_MIN_KEYPOINTS`）。可通过 `use_pose=false` 或 `CAMWATCH_POSE_ENABLED=0` 关闭。
- **人脸（stranger）**：与家人库逐脸余弦相似度分三档——明确陌生人 `< 阈值-band`、不确定带 `[阈值-band, 阈值)`、家人 `≥ 阈值`；低于 `CAMWATCH_FACE_MIN_SIMILARITY=0.10` 视为非人脸纹理误检；明确陌生人需连续 `CAMWATCH_FACE_VOTE_FRAMES=2` 帧（窗口 8s）确认。`face_authoritative` 决定不确定带是"不告警不调 VLM"还是"附参考照交 VLM 仲裁"；缺依赖自动退回纯 VLM。支持 `face_empty_as_stranger` 等开关。
- **预触发小图**：独立取帧线程以 4fps 抓 320px 小图进环形缓冲，触发窗口前段由小图拼接；`CAMWATCH_PREFETCH_ENABLED=0` 可关。
- **ROI**：人框占画面小于一半且放大收益足够时裁剪放大后做姿态/人脸检测，坐标映射回原帧评分；VLM 仍看全幅。
- **空间级区域 ROI（M5）**：空间下可建归一化多边形区域（`WatchZone`），按「摄像头 + 规则」绑定（`ZoneBinding`，一条规则一路最多一个）；schedule 规则（窗户/漏水）命中启用绑定时先裁剪到区域外接矩形（外扩 `CAMWATCH_ZONE_ROI_PAD`）再做无画面变化门控与送 VLM，证据 `evidence.gates.zone` 记录区域与裁剪框；未绑定/停用/`CAMWATCH_ZONE_ROI_ENABLED=0` 时退回全幅。
- **外部传感器输入与 VLM 融合（M6）**：外部水浸/门窗传感器经 `POST /api/sensors/events` 或 MQTT（`CAMWATCH_SENSOR_MQTT_ENABLED=1`，复用 `CAMWATCH_MQTT_*` 连接，订阅 `<CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX>/#`）上报 `kind=water_leak`（`wet`/`dry`）或 `window`（`open`/`closed`）读数；`SensorFusionService` 校验空间/区域引用与类型匹配（`zone_id` 可空）、历史落 `sensor_events`（迟到读数仅留历史）、最新状态 upsert `sensor_states`（同空间 `sensor_id` 唯一），并经事件总线派发 `sensor` 事件。`ZoneEvaluator` 把读数镜像到「同空间 + 启用同类型区域绑定 + schedule 规则」的运行态：active 或翻转时置强制复核（跳过无画面变化门控），区域改绑时清空运行态。`fuse_verdict`（`CAMWATCH_SENSOR_FUSION_ENABLED=1` 默认开）在 VLM 判定后融合：传感器 active 且 VLM 未命中 → 强制命中（`confidence` 抬到规则阈值、`raw.sensor_fusion.override=true` 保留原判）；active 且命中 → 一致；inactive 且命中 → 保留事件并标注 `conflict`；inactive 且未命中 → 一致；结论写入 `evidence.gates.sensor`。
- **Home Assistant 原生集成（M7）**：`HaDiscoveryService`（`CAMWATCH_HA_DISCOVERY_ENABLED=1` 启用，复用 `CAMWATCH_MQTT_*` 连接）通过 MQTT Discovery 把传感器与事件暴露给 HA：传感器实体 `binary_sensor`（主题 `<prefix>/binary_sensor/<node>/<object_id>/config`，state 主题 `camwatch/ha/<node>/sensor/<space>/<sensor>/state` 发布 `ON`/`OFF`，`device_class=moisture`（水浸）/`window`（门窗），属性主题同前缀 `/attributes`），事件实体 `event`（主题 `<prefix>/event/<node>/<object_id>/config`，state 主题 `camwatch/ha/<node>/incident/state` 发布 `{"event_type": ...}`，`event_types` 取数据库规则 id 去重、缺省回退预置 5 类，遇新事件类型自动补发配置）。availability 主题 `camwatch/ha/<node>/availability` 发布会话 `online`，LWT（遗嘱消息）设置为 `offline`；全部 config/state/属性以 QoS 1、retain 发布，`refresh()` / `POST /api/ha/discovery/refresh` 全量重发并向已失效实体的 retained 主题发布空载荷清理。`HaNotifier` 注册为内置 `notifier.ha`（`CAMWATCH_HA_URL` + `CAMWATCH_HA_TOKEN` 任一为空则退回 `NoopNotifier`），`publish(incident)` 调 `POST <CAMWATCH_HA_URL>/api/services/<domain>/<service>`（`CAMWATCH_HA_NOTIFY_SERVICE` 默认 `persistent_notification.create`，`Authorization: Bearer <token>`，超时 `CAMWATCH_HA_NOTIFY_TIMEOUT_S`），失败只计数并记录 `last_error`（不泄露令牌）返回 `False`；`/api/health` 的 `home_assistant` 段暴露 discovery（enabled/running/connected/entities/published/errors/last_error 等）与 notify（enabled/service/url_configured/token_configured/published/failed/last_error/last_ok_ts）统计。
- **VLM 全局队列（C3）**：所有 worker 共享 `GlobalVlmExecutor`，按规则 `severity` 定优先级（critical/high 优先），默认并发 1、等待位 8、排队超时 240s、连续 4 次深度上升告警；`/api/health`、`/api/status` 与运行状态页均可见 `queued/inflight/backlog_alert/wait_timeouts` 等。
- **重试与退避**：瞬态错误对同一帧窗口重试（默认最多 2 次），确定性错误直接失败；`object` 未命中短退避由 `CAMWATCH_VLM_MISS_BACKOFF_S` 控制（代码默认 0）；长周期 `schedule` 规则画面无变化直接跳过本轮 VLM（最多 `CAMWATCH_SCHEDULE_MAX_INTERVAL_S=600s` 强制复核一次）。
- **候选先行（C2）**：默认关；开启后门控通过先发候选事件，VLM 返回后更新 `review_status`；`candidate_notify=false` 时粗判只落本地记录、不告警，VLM 命中才升级正式事件并补发通知。

### 3.3 事件证据与后续闭环

- 证据图经 `GET /api/incidents/{id}/frame` 读取（不静态挂载目录）；片段经 `GET /api/incidents/{id}/clip` 回放。
- 事件时间 `ts`/`event_ts` 由窗口首帧墙钟推算，`created_ts` 为落库时刻；证据含门控依据、延迟拆分（`analysis_delay_s`、`vlm_queue_wait_s`、`vlm_inference_s`）等。
- 人工标注与机器复核态分离存储；评估页基于"人工标注 + 漏报区间"计算召回率/误报率/延迟。
- 落库后触发通知策略层（静默/去重/摘要）→ MQTT 发布（若启用）。

---

## 4. 架构与代码地图

```mermaid
flowchart LR
    CAM[摄像头 / NVR RTSP] -->|direct 拉流| APP[camwatch worker]
    CAM -->|推流| MTX[MediaMTX :8554]
    MTX -->|RTSP 拉流| APP
    MTX -->|HLS :8888| BROWSER[管理界面]
    APP --> RING[共享帧源 / 帧环 / 预取小图]
    RING --> YOLO[YOLO 检测 / 可选 ByteTrack]
    YOLO --> GATE[姿态 / 人脸初筛]
    GATE --> WIN[加密采样 + 时序窗口]
    WIN --> VLM[VLM 全局队列 → OpenAI 兼容服务]
    VLM --> DB[(SQLite camwatch.db)]
    DB --> BUS[事件总线 EventBus D2]
    BUS --> NOTI[通知策略 → MQTT]
    BUS --> PLUG[第三方事件订阅 camwatch.events]
    DB --> WEB[管理页面 / REST API]
    DB --> REC[事件片段 ffmpeg]
    WEB --> EVAL[标注 / 漏报 / 评估导出]
```

| 路径 | 职责 |
|---|---|
| `camwatch/cli.py` | 启动器：`--check` / `--check --deep` 自检、`--host/--port/--reload/--env-file` |
| `camwatch/config.py` + `config_parts/` | `Settings` 聚合，按 core/media/vision/vlm/pipeline/notify/pets/zones/sensors/ha/service 分片 |
| `camwatch/models.py` | 空间/摄像头/规则/事件/标注/漏报/通知策略/状态模型与字段校验 |
| `camwatch/rule_specs.py` | 预置规则、默认 VLM 契约/prompt、规则字段 schema 单一来源 |
| `camwatch/db.py` | 持久层顶层导入面：导出 `camwatch.storage` 的 `Database` 等常用符号 |
| `camwatch/storage/` | 分域存储协议（`protocols.py`，含可选能力协议 `PetRepository`、`ZoneRepository`、`SensorRepository`，均**不并入** `Storage`）+ 后端装配与协议校验（`factory.py`：`build_storage` / `validate_storage`，注入点 D1）+ SQLite 实现（`sqlite/` 按域 mixin 组合 `Database`，schema v6，幂等迁移） |
| `camwatch/streaming/` | `VideoStream`（TCP/低缓冲/重连/健康判定）、`SyntheticStream`（演示） |
| `camwatch/events.py` | 进程内事件总线 `EventBus`（D2：优先级派发、异常隔离、sync/queue 双模式、统计与慢处理器告警）与事件订阅扩展点 `camwatch.events`（契约 1.4，`discover_event_subscribers` / `probe_event_subscriber`） |
| `camwatch/pets.py` | 宠物跨摄像头状态机 `PetPresenceService`（空间+物种聚合、unknown/home/lost 转换、`pet_lost`/`pet_returned` 派发、可选仓储 `PetRepository` 降级）与 re-ID 扩展点 `camwatch.pet_reid`（`load_pet_reid` / `SpeciesOnlyResolver`）；公开视图与协议在 `contracts.py` |
| `camwatch/zones.py` | 空间级区域 ROI 与规则状态持久化工具：区域外接矩形裁剪（含外扩/兜底）、按摄像头+规则加载与刷新绑定、schedule 规则状态恢复/持久化、`zone_health` 与删除清理 |
| `camwatch/sensors.py` | 外部传感器输入与 VLM 规则融合：`SensorFusionService`（读数校验/持久化/迟到丢弃/事件总线 `sensor` 派发/状态重置）、`ZoneEvaluator`（按空间+区域+规则类型镜像运行态与强制复核）、`fuse_verdict`（开启覆盖/一致/冲突/关闭一致）、规则状态恢复 `restore_rule_sensors` 与清理工具 |
| `camwatch/sensor_mqtt.py` | 传感器 MQTT 订阅器 `SensorMqttSubscriber` 与主题解析 `parse_sensor_message`（`<prefix>/<space_id>/<sensor_id>` 等；解析/处理失败计入 `rejected` 不中断订阅，默认关） |
| `camwatch/ha.py` | Home Assistant 原生集成（M7）：MQTT Discovery 发布/清理（`HaDiscoveryService`、实体主题与 payload 构造函数）与 HA REST 服务通知通道 `HaNotifier` / `build_ha_notifier`（内置 `notifier` 实现名 `ha`） |
| `camwatch/validation.py` / `guards.py` / `failover.py` | 契约 1.5：结构化校验报告与返回值轻量校验（`validate_component` / `validate_return` / `safe_default_for`）、组件守卫代理 `ComponentGuard`（异常归一化、熔断、close 超时）、`FailoverChain` 多实现故障转移 |
| `camwatch/reload.py` / `overrides.py` | 契约 1.5：组件热重载 `reload_components`（原子校验替换、重建 worker、关闭旧实例）与按摄像头覆盖 `Camera.component_overrides` 校验 |
| `camwatch/vision/` | 检测器、姿态、人脸、ROI、VLM 客户端、全局队列、跨帧身份跟踪 |
| `camwatch/pipeline/` | `FrameRing`、`CameraWorker`（`worker_parts/` 按门控/调度/流/证据/VLM 拆分，VLM 降级与探测在 `_vlm_fallback.py`）、`Supervisor` |
| `camwatch/recording/` | 事件录像子包：`manager.py`（录制/绑定/取消/保留清理/Range 回放）、`encoder.py`（ffmpeg 编码器）、`handle.py`（句柄与片段路径解析）；旧 `camwatch.recording` 导入路径不变 |
| `camwatch/notify.py` | 通知编排层（`PolicyNotifier` 通知策略外挂层、`CompositeNotifier` 多通道 fan-out、`parse_notifier_impls`）与 MQTT/Noop 发布 |
| `camwatch/notify_policy.py` | 通知策略契约与默认实现（`NotifyDecision` / `NotifyPolicy` / `DefaultNotifyPolicy`） |
| `camwatch/health.py` | 健康条件持续评估 |
| `camwatch/evaluation.py` | 评估累加器、汇总、CSV/JSONL 导出纯函数 |
| `camwatch/discovery.py` | ONVIF 扫描与取流地址 |
| `camwatch/logrotate.py` | 按大小与总量轮转日志 |
| `camwatch/api/` | `main.py` 应用入口 + `state.py`（AppState/单例/StateDep）+ `bootstrap.py`（装配）+ `routes/` 按域路由；`deps.py` 统一导出依赖注入符号 |
| `camwatch/web/` | 单页管理界面（`index.html` + `static/modules/*.js` 原生 ES Module + `vendor/hls.min.js`） |
| `deploy/` | Dockerfile、docker-compose、入口脚本、部署环境变量模板 |
| `scripts/` | 一键启动/停止、推流、拉流探针、规则同步、人脸阈值标定等 |
| `tests/` | pytest 用例（76 个测试文件，全部使用 stub/临时目录） |
| `docs/` | 本文 + 专题文档（使用说明、部署、MediaMTX、P1、跟踪、容量、评估等） |

### 4.1 数据库表（schema v6）

`spaces`、`cameras`、`rules`、`incidents`、`cooldowns`、`dashboard`、`annotations`、`miss_reports`、`pets`、`pet_states`、`pet_events`、`watch_zones`、`zone_bindings`、`zone_states`、`sensor_events`、`sensor_states`（`sqlite_sequence` 为自增锚点表）。`incidents` 含派生数值列与索引（`ts_epoch`、`space_id`、`annotation_label`、`review_status`、`is_candidate`）；`pets` 含 `space_id`/`species`/`updated_at`，`pet_states` 含 `space_id`/`state`/`last_seen_epoch`，`pet_events` 含 `pet_id`/`space_id`/`event_type`/`ts`/`ts_epoch` 与索引（`pet_id, ts_epoch DESC`、`space_id, ts_epoch DESC`）；`watch_zones` 含 `space_id`/`kind`/`enabled`，`zone_bindings` 含 `zone_id`/`camera_id`/`rule_id`/`enabled` 且唯一索引 `(camera_id, rule_id)`，`zone_states` 主键 `(camera_id, rule_id)` 含 `zone_id`/`last_verdict`；`sensor_events` 含 `space_id`/`zone_id`/`sensor_id`/`kind`/`state`/`active`/`ts`/`ts_epoch`/`data` 与索引（`space_id, ts_epoch DESC`、`sensor_id, ts_epoch DESC`、`zone_id`），`sensor_states` 主键 `(space_id, sensor_id)` 含 `zone_id`/`kind`/`state`/`active`/`source`/`last_ts`/`data`/`updated_at` 与索引（`space_id`、`updated_at DESC`）；`delete_pet` 级联清理其状态与事件，`delete_zone` 级联清理其绑定与状态，删除摄像头/规则同步清理绑定与状态，删除空间级联清理传感器状态与事件，清空全部事件不影响传感器状态。迁移由 `PRAGMA user_version` 幂等执行（v1→v6；v3/v4/v5/v6 新表 `CREATE TABLE IF NOT EXISTS` 后刷新版本号）。

> `PetRepository`（11 个方法）、`ZoneRepository`（13 个方法）与 `SensorRepository`（7 个方法）都是**可选仓储能力协议**（`@runtime_checkable` Protocol），刻意不并入 `Storage` 必选协议：现有/第三方 `Storage` 实现无需新增方法即可通过 `validate_storage`；启动/请求时按方法存在性探测仓储能力，缺失时宠物状态机降级（`available=False`、`/api/pets*` 503）、区域能力降级（`/api/zones*` 503，worker 退回全幅与内存状态）、传感器能力降级（`/api/sensors*` 503、`/api/health` `sensors.available=false`，融合与状态恢复跳过），其余功能不受影响。M7 Home Assistant 原生集成不新增数据表（schema 仍为 v6），只复用传感器状态/事件与规则列表。

### 4.2 管理界面（11 个页面）

运行状态、综合监控看板、空间管理、摄像头、宠物、区域、传感器、事件规则、事件记录、评估与漏报、家人库。
界面右上角显示时区、真实/演示模式、全局 VLM 队列标签（等待/容量 · 在途/上限）与刷新按钮；支持响应式与弹窗可访问性。宠物页按空间筛选展示各宠物档案的当前状态（unknown/home/lost）、最后见到的摄像头与已过时长、生效阈值，可新增/删除档案、重置状态、立即评估，并查看最近 `pet_lost`/`pet_returned` 事件；新增宠物与宠物规则编辑弹窗会对「丢失阈值 ≤ 已绑定宠物规则冷却」给出非阻断提示（`/api/pets/status` 各宠物行带 `cooldown_warnings`），因同空间多路摄像头可互补覆盖，不强制限制保存。区域页维护空间级多边形区域（`x,y; x,y; …` 归一化坐标）、按「区域+摄像头+规则」绑定、查看 schedule 规则持久化状态并单独清除。传感器页展示各传感器最新状态（空间/区域/类型/状态/来源/更新时间，支持清除状态）与最近 100 条读数历史（含来源与延迟）。

---

## 5. 部署前准备

### 5.1 环境要求

| 项目 | 要求 / 建议 |
|---|---|
| 操作系统 | macOS / Linux（Docker 方式任意支持 Compose 的系统） |
| Python | **3.11 或 3.12**（`pyproject.toml` 约束 `>=3.11,<3.13`；当前自测环境 3.12.8；numpy 2.x 在 3.11/3.12 均有预编译 wheel，3.13 下 `ultralytics` / `torch` / `insightface` 等重依赖未验证，暂不支持） |
| 内存 | 建议 ≥16 GB（本地 7B 视觉模型较吃内存） |
| 存储 | 预留 DB、证据图、片段（默认上限 10GB）、家人库、模型权重、Ollama 模型空间 |
| 外部命令 | `ffmpeg` 用于事件片段录像与本地推流脚本（缺失时录像自动停用，不影响主链路） |
| 可选服务 | MediaMTX（推流中转/HLS 预览）、Ollama 或任意 OpenAI 兼容 VLM、MQTT broker（如 EMQX） |
| 可选 Python 包 | `insightface==0.7.3` + `onnxruntime==1.20.1`（陌生人家人库比对）；`pillow-heif` 已在 requirements / `pyproject.toml` core 依赖中 |

### 5.2 端口约定

| 服务 | 默认端口 | 说明 |
|---|---|---|
| camwatch Web/API | 8080 | 默认仅绑定 `127.0.0.1` |
| MediaMTX RTSP | 8554 | 推流/拉流 |
| MediaMTX HLS | 8888 | 浏览器实时预览（需 `mediamtx.yml` 开启 `hls: yes`） |
| MediaMTX API | 9997 | 仅本机排错 |
| Ollama | 11434 | OpenAI 兼容端点路径为 `/v1` |
| EMQX（可选） | 1883 / 18083 | MQTT / Dashboard（Compose `mqtt` profile） |

### 5.3 数据目录

默认相对路径基于**启动时工作目录**（建议始终在 `app/` 下启动）：

```
app/data/
├── camwatch.db          # 配置、事件、标注、漏报、看板、冷却（WAL）
├── camwatch.log         # 运行日志（轮转）
├── evidence/            # 事件证据图
├── clips/               # 事件触发前后片段
├── known_faces/<姓名>/  # 家人库照片
├── test_videos/         # 推流测试视频（脚本默认查找）
└── recordings/          # MediaMTX 录像挂载（可选，Compose 用）
```

Docker Compose 中宿主机 `app/data/` 整体挂载到容器 `/app/data`，模型权重配置到 `/app/data/models/` 以便复用。

---

## 6. 部署方式 A：本地 Python 环境（推荐用于验证/开发/单机）

### 6.1 安装

```bash
cd app
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

可选（陌生人家人库初筛可用）：

```bash
pip install insightface==0.7.3 onnxruntime==1.20.1
```

> 有 NVIDIA GPU 时先按 PyTorch 官方指引安装对应 CUDA 版 torch/torchvision，再装 requirements，避免被覆盖为 CPU 版；Apple Silicon 使用 `CAMWATCH_YOLO_DEVICE=cpu`。

#### 可安装包方式（二次开发 / 扩展组件）

`app/pyproject.toml` 提供标准包元数据、`camwatch` 命令行入口与分组依赖（依赖声明的唯一来源），并据此生成带 hash 的跨平台锁文件：

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e .                       # 核心依赖，演示模式开箱即用
pip install -e ".[vision,notify]"      # 真实模式：YOLO + ByteTrack 跟踪 + MQTT
pip install -e ".[face]"               # 可选：人脸比对（insightface / onnxruntime）
pip install -e ".[dev]"                # 可选：pytest / ruff / mypy 等开发与 CI 依赖
camwatch --check                       # 与 python -m camwatch.cli --check 等价
camwatch --check --deep                # 追加构造组件校验形状与签名（有副作用：加载模型/重依赖）
```

`--check` 除配置/依赖/存储/权重/VLM 可达性外，还按实际配置预检 `detector` / `vlm` 的 `*_IMPLS` failover 链逐成员，以及五组第三方扩展点（`camwatch.components`、`camwatch.events`、`camwatch.routes`、`camwatch.pet_reid`、`camwatch.camera_control`）的白名单、契约与结构；路由预检只校验不挂载。

依赖声明与文件分工：
- `pyproject.toml`：核心依赖与 extras 用**兼容范围**声明（`>=x,<y`，0.x 以下一 minor、`>=1.0` 以下一 major 为兼容边界，numpy 固定 `2.x`：`>=2.1,<2.8`，兼容 insightface 传递依赖与 ultralytics 8.4.x），不精确钉版，便于第三方插件与宿主共享依赖环境；
- `requirements-runtime.lock`：把兼容范围解析结果**固定为精确版本**并带 sha256 hash、universal 解析（Ubuntu/macOS、Python 3.11/3.12），仅核心运行时依赖（不含 ruff / mypy / torch / ultralytics / insightface），安装用 `pip install --require-hashes -r requirements-runtime.lock`；部署确定性由锁文件承担；
- `requirements-dev.lock`：核心依赖 + `dev` 组（pytest / pytest-cov / coverage / ruff / mypy 等）的锁定结果，同样带 hash，CI 与干净的本地测试环境用 `pip install --require-hashes -r requirements-dev.lock`；带 hash 的锁安装不要在已装 insightface / ultralytics / torch 的真实运行 venv 上直接执行，以免锁版本覆盖现场依赖；
- `requirements.txt`：现场部署与 Docker 的全量依赖清单，含 ultralytics/torch、insightface/onnxruntime、pillow-heif 与 dev 测试工具，`pip install -r requirements.txt` 一条命令装齐；与两份锁重合的包版本保持一致，torch 按平台/CUDA 选择 wheel 不纳入 hash 锁；
- 两份锁文件由 `cd app && bash scripts/update_locks.sh` 生成（`uv pip compile`，uv 版本在 CI 固定为 `0.14.0`）：脚本以现有锁文件为版本偏好，已锁版本保持不变，只随 `pyproject.toml` 变更做增量调整，避免上游发新版本导致 `--check` 漂移；`bash scripts/update_locks.sh --check` 校验漂移，CI `lint` 任务在 pyproject 改动未同步锁文件时直接失败；主动升级依赖用 `bash scripts/update_locks.sh --upgrade` 重新解析到最新兼容版本，提交新锁并跑全量测试（`tests/test_coverage_gate.py` 校验每个锁版本落在声明范围内）。

包元数据按 PEP 639 声明 `license = "AGPL-3.0-only"` 与 `license-files = ["LICENSE", "NOTICE"]`：`app/LICENSE`、`app/NOTICE` 与仓库根同名文件逐字节一致（由 `tests/test_packaging_metadata.py` 守护），wheel 元数据含 `License-Expression`、`License-File`、`Project-URL`（Homepage/Repository/Issues/Documentation）与 classifiers，许可文件随 wheel 安装到 `dist-info/licenses/`；Docker 构建上下文为 `app/`，这些许可文件也会随镜像分发。

#### 组件扩展点（entry_points）

`camwatch/registry.py` 提供 `register / resolve / available / resolve_checked / build_component_info / build_component / validate_component / preflight / component_source / plugin_allowlist / parse_component_impls`、`CONTRACT_VERSION` 与 `DEFAULT_IMPL`：先查内置实现，再查 `importlib.metadata.entry_points(group="camwatch.components")`（按 `CAMWATCH_PLUGIN_ALLOWLIST` 过滤），注册名约定为 `<kind>.<name>`。契约解析与校验统一经 `resolve_checked` / `build_component_info`（`api/bootstrap.py` 与预检均复用）。十类组件（七类算法 + `stream` / `tracker` / `clip_encoder` 三类结构组件，后者工厂签名带构造上下文）均可在真实模式下替换，算法组件工厂签名为 `(settings) -> 组件实例`，结构组件 `stream` / `tracker` 为 `(settings, camera)`、`clip_encoder` 为 `(settings, path, width, height, fps)`；默认实现与配置项如下：

| 组件 kind | 配置项 | 内置默认实现 |
|---|---|---|
| `detector` | `CAMWATCH_DETECTOR_IMPL` | `yolo` |
| `vlm` | `CAMWATCH_VLM_IMPL` | `openai_compatible` |
| `pose` | `CAMWATCH_POSE_IMPL` | `yolo` |
| `face` | `CAMWATCH_FACE_IMPL` | `insightface` |
| `notifier` | `CAMWATCH_NOTIFIER_IMPL` | `mqtt` |
| `face_gate` | `CAMWATCH_FACE_GATE_IMPL` | `three_band` |
| `notify_policy` | `CAMWATCH_NOTIFY_POLICY_IMPL` | `default` |
| `stream` | `CAMWATCH_STREAM_IMPL` | `video` |
| `tracker` | `CAMWATCH_TRACKER_IMPL` | `yolo` |
| `clip_encoder` | `CAMWATCH_CLIP_ENCODER_IMPL` | `ffmpeg` |

`notifier` 支持多通道广播（D3）：`CAMWATCH_NOTIFIER_IMPLS=mqtt,acme`（逗号分隔有序列表）与单实现 `CAMWATCH_NOTIFIER_IMPL` 互斥，冲突/空项/重复项在启动与 `--check` 显式报错；每个成员独立走契约版本协商与形状/签名校验，失败成员记入 `component_errors["notifier:<name>"]` 并跳过，全部失败退回默认通知器；策略层 `PolicyNotifier` 始终在最外层，先裁决一次再 fan-out 到各通道，`publish` 返回“任一通道成功”，`close` 逐个隔离关闭。`/api/health` 的 `components.members` 暴露每类实际生效实现名列表（`notifier` 为全部成员）。

契约 1.5 扩展能力（全部向后兼容，详见 [PLUGIN_DEVELOPMENT.md §3.1](PLUGIN_DEVELOPMENT.md)）：

- **多实现 failover（detector / vlm）**：`CAMWATCH_DETECTOR_IMPLS` / `CAMWATCH_VLM_IMPLS`（逗号分隔有序列表，与 `*_IMPL` 互斥）构建 `FailoverChain`：主实现异常/返回值违约/熔断打开时切换下一个，成员独立校验与守卫包装，失败成员跳过并记 `component_errors["<kind>:<name>"]`，全部失败回退默认实现；`/api/health` 的 `components.guards[kind]` 暴露 `mode="failover"`、`active`、`failovers` 与成员明细。
- **运行期守卫与熔断**：组件统一包 `ComponentGuard`（`CAMWATCH_COMPONENT_GUARD_THRESHOLD=3` / `COOLDOWN_S=30` / `CLOSE_TIMEOUT_S=2`），调用后轻量校验返回值，连续失败熔断并在冷却期返回安全默认值（不误报、不阻塞主链路），`close()` 带超时保护；`components.validation` / `components.sources` / `components.guards` 可观测。
- **插件白名单**：`CAMWATCH_PLUGIN_ALLOWLIST`（逗号分隔入口名/前缀，`*` 全放行）统一过滤 `camwatch.components`、`camwatch.events`、`camwatch.pet_reid`、`camwatch.routes` 与 `camwatch.camera_control` 五组 entry_points，`/api/health` 的 `components.allowlist` / `plugins.allowlist` 可见。
- **按摄像头覆盖**：`Camera.component_overrides`（`{kind: impl}`）可对 `stream` / `tracker` / `clip_encoder` / `pose` / `face` / `face_gate` 按路指定已安装实现，保存摄像头时校验（非法 400），随摄像头保存并在下次 `sync`/重建时热生效；构造失败告警并回退全局实现。
- **组件热重载**：`POST /api/admin/components/reload`（请求体 `{"impls": {"detector": "acme"}, "kinds": [...]}`，值可为字符串或列表）支持 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notify_policy` / `notifier`；先原子预解析+深校验+构造全部目标，再替换引用、更新元数据、重建 worker（保留未到期冷却）并关闭旧实例；全程与 `Supervisor.sync()` / `rebuild_all()` 共用 `Supervisor.component_lock`，与并发 reload 及按路覆盖串行化；任一目标失败返回 400 且旧组件不变。`stream` / `tracker` / `clip_encoder` 走按路覆盖或重启；升级已加载的第三方包代码仍需重启进程。
- **事件总线队列模式**：`CAMWATCH_EVENT_BUS_MODE=sync|queue`、`CAMWATCH_EVENT_BUS_MAX_QUEUE=256`、`CAMWATCH_EVENT_HANDLER_WARN_S=1.0`；`/api/health` 的 `event_bus` 暴露模式、队列深度、丢弃数、处理器耗时/错误统计，非法模式告警并退回 sync。

其中 `face_gate` 是人脸**门控判定策略**（接口 `FaceGatePolicy.decide(ctx)`，公开契约见 `camwatch.plugins`，默认实现见 `camwatch/pipeline/worker_parts/_gate_policy.py`；第三方开发指南见 [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md)），与 `face`（人脸识别器）是两个独立扩展点：`CAMWATCH_FACE_IMPL` 换「怎么识别」，`CAMWATCH_FACE_GATE_IMPL` 换「怎么把相似度判成陌生人/不确定/家人」。策略随规则上下文（`FaceGateContext`，含规则级 `face_threshold` / `face_empty_as_stranger` / `face_authoritative`）计算，不持有规则状态。

第三方替换示例（在自己的包中声明，无需修改宿主代码；装配在 `camwatch/api/bootstrap.py`）：

```toml
[project.entry-points."camwatch.components"]
detector.acme = "acme_camwatch:build_detector"
vlm.acme = "acme_camwatch:build_vlm"
face_gate.acme = "acme_camwatch:build_face_gate"
```

公开契约统一定义于 `camwatch.contracts`（由 `camwatch.plugins` 导出，内部实现引用同一份定义），工厂参数注解使用只读视图 `SettingsView` / `CameraView`，`Notifier` / `NotifyPolicy` 的 `publish` / `bind` / `decide` / `describe` 方法签名使用 `IncidentView` / `NotificationPolicyView`，`FaceGateContext` 的 `fa` / `hits` / `rule` / `settings` / `id_dec` 使用 `FaceAssessmentView` / `Detection` / `FaceRuleView` / `SettingsView` / `IdentityDecisionView`，第三方无需导入内部模型；`stream` 健康参数经可选协议 `ConfigurableStreamSource.configure_health(StreamHealthConfig)` 下发（健康判定参数经协议下发，不通过 `setattr` 注入内部字段）；详见 [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md)。然后在 `.env` 设置对应的 `CAMWATCH_<KIND>_IMPL=acme`。装配期先校验 `camwatch_contract` 版本协商（当前 `CONTRACT_VERSION = "1.5"`），构造后再按 kind 校验必需契约成员（`registry.check_shape`；成员清单由 `contracts.contract_methods` 从 `contracts.CONTRACT_PROTOCOLS` 自动派生；`stream.health` 兼容方法或 `@property`）与**宽松签名**（按宿主调用形式试绑定，兼容 `*args`/`**kwargs`），并使用 `registry.validate_component` 生成结构化校验报告（`components.validation`）；形状或签名不兼容时调用可选 `close()` 后拒绝；异常均记录到 `component_errors`：关键组件（detector/vlm/notifier/face_gate/notify_policy）退回默认实现，默认实现亦不可用时关闭该组件而不阻断启动；可选初筛（pose/face）置 None 退回 P0 行为。`camwatch --check` 默认不构造实例只校验契约版本，`--check --deep` 额外构造组件校验形状与签名并释放资源。演示模式（`CAMWATCH_STUB=1`）固定使用 Stub 视觉组件与合成流（健康接口 `impls.stream=synthetic`），`*_impl` 仅对 `notifier` / `face_gate` / `notify_policy` / `tracker` / `clip_encoder` 生效。验收用例见 `tests/test_registry.py`、`tests/test_gate_policy.py`、`tests/test_review_fixes.py`、`tests/test_preflight_deep.py`、`tests/test_validation_guard.py`。

#### 事件订阅扩展点（camwatch.events，契约 1.5 宿主）

事件落库后，宿主经进程内事件总线 `camwatch/events.py::EventBus` 派发 `incident` 事件：先执行宿主 `PolicyNotifier`（优先级 100，通知策略裁决并写回 `evidence.notify_decision`、放行时发布），再执行第三方订阅者（默认优先级 0；`camwatch_priority` 可调，`>100` 可先于通知策略）。第三方通过 entry_points 组 `camwatch.events` 注册，入口名 `<event>.<name>`，入口值指向可调用 handler：

```toml
[project.entry-points."camwatch.events"]
incident.acme = "acme_camwatch.events:on_incident"
```

```python
# acme_camwatch/events.py
from camwatch.plugins import IncidentView

camwatch_contract = "1.5"      # 可写在模块或 handler 上（handler 优先）
camwatch_priority = 0          # 可选整数，默认 0（宿主 PolicyNotifier 为 100）

def on_incident(incident: IncidentView) -> None: ...
```

装配期（`api/bootstrap.py::assemble_notify`）由 `events.discover_event_subscribers` 加载并校验：导入失败、入口非可调用、名称非法、不在 `CAMWATCH_PLUGIN_ALLOWLIST` 白名单或契约不兼容的订阅被跳过并记入 `/api/health` 的 `plugins.event_errors`（键为 `<event>.<name>`）；已订阅的 `{event, name, label, priority, contract}` 在 `plugins.event_subscribers` 可见；`camwatch --check` 输出「事件订阅（camwatch.events）」段落（不实际订阅、不执行 handler）。处理器抛异常由总线逐个隔离，不影响落库、其它订阅者与通知；默认同步派发在落库链路上执行（`CAMWATCH_EVENT_BUS_MODE=sync`），可切 `queue` 有界队列异步派发（`CAMWATCH_EVENT_BUS_MAX_QUEUE=256`、`CAMWATCH_EVENT_HANDLER_WARN_S=1.0`），`/api/health` 的 `event_bus` 暴露模式、队列深度、丢弃与处理器统计。演示模式下同样加载。开发指南见 [PLUGIN_DEVELOPMENT.md §6](PLUGIN_DEVELOPMENT.md)；官方示例 `incident.demo` 与验收用例 `tests/test_event_subscribers.py`。

#### 宠物跨摄像头状态机与 re-ID 扩展点（M4）

- **归组与观测**：按「空间 + 物种」归组（同一空间任一路摄像头看到即刷新 `last_seen`）。观测来自两处：① EventBus `incident` 订阅（`PET_OBSERVER_PRIORITY = 50`，在宿主通知策略 100 之后、第三方默认 0 之前；`pet_appear` 等宠物规则由 worker 在 `evidence.gates.hit_classes` 写入 YOLO 命中类，物种判定顺序为 evidence 显式 `species/pet_species` → 宠物事件（`pet_appear` 或规则触发类含 `cat/dog`）先按 VLM 结论/标题文本消歧 → `hit_classes ∩ 空间档案物种` → 规则 `trigger_classes`（`pet_appear` 兜底取 `cat/dog` 交集唯一项）；局部检测器把猫/狗类名误判时，文案明确物种优先且不误归到其它物种，文案无信息时命中类不匹配仍回退规则触发类）；② `POST /api/pets/observe` 手动/外部观测。`*_recovered` / `*_candidate` 事件不参与观测，迟到旧观测不回退状态。
- **状态机**：`unknown → home`（首次看到，不派发事件）→ `lost`（空间内超过阈值无观测：宠物档案 `lost_after_s` 优先，否则全局 `CAMWATCH_PET_LOST_AFTER_S`，派发 `pet_lost`）→ `home`（再次看到，派发 `pet_returned`）。每次转换写 `pet_events` 并经 `EventBus.emit(event_name, payload)` 派发（载荷字段：`event`、`event_id`、`pet_id`、`pet_name`、`species`、`space_id`、`state`、`camera_id`、`last_seen_ts`、`last_seen_camera_id`、`lost_since_ts`、`lost_after_s`、`ts`），第三方可按 `<event>.<name>` 订阅 `pet_lost.*` / `pet_returned.*`；停用档案不更新不判丢。
- **可选仓储边界**：`PetPresenceService` 启动时探测 `PetRepository`（11 个方法：`list_pets` / `get_pet` / `save_pet` / `delete_pet` / `list_pet_states` / `get_pet_state` / `save_pet_state` / `delete_pet_state` / `add_pet_event` / `list_pet_events` / `delete_pet_events`）。后端未实现时 `available=False`、`repository_error` 记录原因、查询返回空、写操作抛 `RuntimeError`、`/api/pets*` 返回 503、`/api/health` 的 `pets.available=false`；内置 SQLite `Database` 已实现（`storage/sqlite/pets.py`）。测试可整体包装 `Database` 屏蔽这些方法验证降级。
- **re-ID 插件**：`CAMWATCH_PET_REID_IMPL=<name>` 从 entry_points 组 `camwatch.pet_reid` 加载入口名 `<name>`（入口值为带 `resolve(observation) -> str | None` 的对象、同签名函数或零参类；`camwatch_contract` 与 `registry.check_contract` 同口径，白名单项写 `pet_reid.<name>` / `pet_reid.*` / `*`）。解析出的 identity 与档案 `reid_key` 匹配时只更新对应个体档案，空值或异常回退物种级；未配置/加载失败/不兼容/非可调用时回退内置 `SpeciesOnlyResolver` 并记录原因，`/api/health` 的 `pets.resolver`（`name` / `builtin` / `contract` / `module` / `error`）可见。公开类型 `PetObservationView` / `PetIdentityResolver` 定义于 `camwatch.contracts`，`camwatch.plugins` re-export。开发指南见 [PLUGIN_DEVELOPMENT.md §6.1](PLUGIN_DEVELOPMENT.md)。
- **生命周期与开关**：`build_state` 构造 `PetPresenceService(s, db, event_bus)` 并 `start()`；`AppState.shutdown()` 先 `pets.close()`（停线程 + 取消订阅，幂等）再关闭事件总线与数据库。`CAMWATCH_PET_MONITOR_ENABLED=0` 时不订阅事件总线、不起后台线程，但手动 `observe` / `evaluate` 与 API 仍可用。
- **REST 接口**：`GET/POST /api/pets`、`PUT/DELETE /api/pets/{pet_id}`、`POST /api/pets/{pet_id}/reset`、`GET /api/pets/status`、`GET /api/pets/events`、`POST /api/pets/observe`、`POST /api/pets/evaluate`；保存/更新时校验空间存在、同空间+物种+`reid_key` 唯一、空间下仍有宠物档案时禁止删除空间；更新空间/物种/`reid_key` 会重置该宠物状态（保留事件）。验收用例 `tests/test_pets.py`（13 例）。

#### 空间级区域 ROI 与规则状态持久化（M5）

- **区域与绑定**：`WatchZone` 归属空间（`space_id`、`name`、`kind=region/window/water_leak`、归一化多边形 `points` 3~32 点且面积 >0、`enabled`）；`ZoneBinding` 把区域绑定到「摄像头 + 规则」（须同空间，一条规则一路最多一个区域，唯一索引 `(camera_id, rule_id)`）。`delete_zone` 级联清绑定与引用它的状态；删除摄像头/规则自动清理绑定与状态；空间下仍有区域时禁止删除（400）。
- **裁剪与门控**：schedule 规则每次巡检刷新绑定（改绑/停用/删除热生效）：启用时按 `zone_bbox(points)` + `CAMWATCH_ZONE_ROI_PAD` 外扩裁剪帧，再做无画面变化门控并送 VLM，`evidence.gates.zone` 记录 `zone_id`/`zone_name`/`zone_kind`/`bbox_norm`/`crop_px`/`frame_wh`/`pad`；裁剪失败（无 shape/区域过小/假帧）或 `CAMWATCH_ZONE_ROI_ENABLED=0` 退回全幅。区域 id 变化会重置内存 `last_verdict`，避免沿用旧区域的状态基线。
- **规则状态持久化**：schedule 规则每次判定把 `last_verdict`/`last_ts`/`zone_id` 写入 `zone_states`（`CAMWATCH_RULE_STATE_PERSIST=1` 默认开，0 退回仅内存）；worker 启动时按摄像头+规则恢复 `last_verdict`，worker 重建/进程重启后已开窗不重复告警、翻转/关窗恢复不漏报；写入失败只告警不影响判定与事件链。`DELETE /api/zone-states/{camera_id}/{rule_id}`（页面「清除状态」）清库并同步清空运行中 worker 的内存 `last_verdict`（下一次判定视为首次）。重新绑定/改绑自动清该摄像头+规则旧状态。
- **可选仓储边界**：`ZoneRepository`（13 个方法：区域/绑定/状态 CRUD 与按摄像头清理）为 `@runtime_checkable` 可选协议，**不并入** `Storage`；存储未实现时 `/api/zones*` / `/api/zone-bindings*` / `/api/zone-states*` 返回 503、`/api/health` 的 `zones.available=false` 并给出 `error`，worker 退回全幅 + 内存状态。内置 SQLite `Database` 已实现（`storage/sqlite/zones.py`，schema v6）。
- **REST 接口**：`GET/POST /api/zones`、`PUT/DELETE /api/zones/{zone_id}`、`GET/POST /api/zone-bindings`、`PUT/DELETE /api/zone-bindings/{binding_id}`、`GET /api/zone-states`、`DELETE /api/zone-states/{camera_id}/{rule_id}`；`/api/health` 新增 `zones`（`available` / `zones` / `bindings` / `states` / `error` / `roi_enabled` / `rule_state_persist`）。验收用例 `tests/test_zones.py`（9 例）。

#### 外部传感器输入与 VLM 融合（M6）

- **输入通道**：HTTP `POST /api/sensors/events`（请求体即 `SensorReadingBase`，非法字段 422、引用/业务校验失败 400）与 MQTT 订阅（`CAMWATCH_SENSOR_MQTT_ENABLED=1` 时启动 `SensorMqttSubscriber`，复用 `CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`，客户端 ID `CAMWATCH_SENSOR_MQTT_CLIENT_ID`、QoS `CAMWATCH_SENSOR_MQTT_QOS`，订阅 `<CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX>/#`）；主题支持 `<prefix>/<space_id>/<sensor_id>`、`<prefix>/<sensor_id>`（payload 补 `space_id`）与 `<prefix>`（payload 补两者），非 JSON/缺字段/层级错误计入 `rejected` 并告警不中断订阅。
- **读数与持久化**：`SensorReadingBase`（`space_id`、`sensor_id`、`kind=water_leak|window`、`state` 按类型限定 `wet|dry` / `open|closed`、`active` 为派生计算字段、`zone_id` 可空、`source="http"|"mqtt"`、`ts` 本地化、`data` 扩展字典）。`SensorFusionService.ingest` 校验空间存在、`zone_id`（若给出）存在且同空间且区域 `kind` 与传感器类型映射一致，写 `sensor_events`（历史审计，同 id 幂等覆盖），迟到读数（`ts_epoch` 早于该传感器最新 `last_ts`）仅留历史并返回 `stale=true` 不更新状态不派发；否则 upsert `sensor_states`（PK `space_id+sensor_id`）并派发事件总线 `sensor` 事件。
- **融合与运行态**：`ZoneEvaluator.targets(reading)` 匹配「同空间 + 启用绑定 + 启用同 `kind` 区域 + 启用 schedule 规则」（读数带 `zone_id` 时限定该区域）；`apply` 镜像到运行中 worker（`sensor_active`/`sensor_id`/`sensor_kind`/`sensor_state`/`sensor_zone_id`/`sensor_ts`）：首次 active、active→inactive 翻转且上次 VLM 判定为命中、或区域变化时置 `sensor_force_check`（跳过无画面变化门控，立即复核），否则保持常规节拍；`_apply_zone` 区域切换时清空传感器上下文与 `gate_notes.sensor`。VLM 判定完成后 `fuse_verdict`（`CAMWATCH_SENSOR_FUSION_ENABLED=1` 默认开）：active 且 VLM 未命中 → 强制命中（`confidence` 抬到规则 `confidence_threshold`、`reason` 标注、`raw.sensor_fusion.override=true` 保留原判）；active 且命中 → `agree`；inactive 且命中 → 保留事件并标 `conflict`；inactive 且未命中 → `consistent`；结论写 `evidence.gates.sensor`（`active`/`forced`/`conflict` 与传感器上下文）。关闭融合仅记录状态/事件不参与规则判定。
- **状态恢复与清理**：worker 初始化 `restore_rule_sensors(db, camera_id, runtimes)` 按空间取同类型最新状态（无 `zone_id` 或与绑定区域一致才恢复，不置强制复核标记）；`DELETE /api/sensors/states/{space_id}/{sensor_id}` 删除状态（保留 `sensor_events` 历史）并重置匹配 worker 运行态的传感器上下文；删除空间级联清理 `sensor_events` 与 `sensor_states`（`cleanup_space_sensors`）。
- **可选仓储边界**：`SensorRepository`（7 个方法：`add_sensor_event` / `list_sensor_events` / `list_sensor_states` / `get_sensor_state` / `save_sensor_state` / `delete_sensor_state` / `delete_sensors_for_space`）为 `@runtime_checkable` 可选协议，**不并入** `Storage`；存储未实现时 `/api/sensors*` 返回 503、`/api/health` `sensors.available=false` 并给出 `error`，融合跳过；内置 SQLite `Database` 已实现（`storage/sqlite/sensors.py`，schema v6）。
- **REST 接口**：`GET /api/sensors/events`（`space_id`/`zone_id`/`sensor_id`/`kind`/`limit`）、`POST /api/sensors/events`、`GET /api/sensors/states`（`space_id`/`zone_id`/`kind`）、`DELETE /api/sensors/states/{space_id}/{sensor_id}`；`/api/health` 新增 `sensors`（`available` / `enabled` / `fusion_enabled` / `repository_error` / `states` / `events` / `ingested` / `stale` / `emitted` / `fusion_forced` / `last_error` / `last_ingest_ts` / `mqtt`）。验收用例 `tests/test_sensors.py`（11 例）。

#### Home Assistant 原生集成（M7）

- **MQTT Discovery（A）**：`CAMWATCH_HA_DISCOVERY_ENABLED=1` 时启动 `HaDiscoveryService`（复用 `CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`，client_id `<node>-ha`），连接成功后发布 availability `online`（LWT 预设 `offline`）并全量发布实体：每个传感器 `binary_sensor`（`<prefix>/binary_sensor/<node>/<object_id>/config`，`state_topic` 为 `camwatch/ha/<node>/sensor/<space>/<sensor>/state` 发 `ON`/`OFF`、`json_attributes_topic` 同前缀 `/attributes`、`device_class` 水浸 `moisture` / 门窗 `window`、`unique_id=object_id`、`device` 由 `identifiers=["camwatch_<node>"]` 关联）与事件 `event`（`<prefix>/event/<node>/<object_id>/config`，`state_topic` 为 `camwatch/ha/<node>/incident/state` 发 `{"event_type": ...}`，`event_types` 由规则 id 去重、缺省回退 `fall/stranger/pet_appear/water_leak/window_open`）。所有 config/state/属性主题以 QoS 1、retain 发布；总线收到 `sensor` / `incident` 事件时增量更新状态，未见过的传感器或新事件类型自动补发配置。
- **刷新与清理**：`refresh()`（REST `POST /api/ha/discovery/refresh`）在已连接时全量重发实体/状态/属性，并对已不在当前期望集合中的旧 retained 主题（config/state/attributes）发布空载荷清理；未启用返回 400，未连接/故障返回 503 并在 `error` 说明。断开连接后忽略总线事件，重连自动全量对齐；`close()` 发布 `offline` 并停止客户端。
- **HA 服务通知（B）**：内置通知器实现 `ha`（`CAMWATCH_NOTIFIER_IMPL=ha` 或 `CAMWATCH_NOTIFIER_IMPLS=mqtt,ha`）由 `build_ha_notifier` 构造：`CAMWATCH_HA_URL` 与 `CAMWATCH_HA_TOKEN` 任一为空退回 `NoopNotifier`；启用时 `HaNotifier.publish(incident)` 调 `POST <CAMWATCH_HA_URL>/api/services/<domain>/<service>`（默认服务 `persistent_notification.create`，超时 `CAMWATCH_HA_NOTIFY_TIMEOUT_S`，Bearer 令牌），载荷 `title="camwatch · <标题或类型>"`、`message` 汇总类型/摄像头（空间）/级别/时间/说明；非 2xx 或网络异常只累加 `failed` 与 `last_error` 并返回 `False`，不抛异常、不泄露令牌。
- **可观测与降级**：`/api/health` 新增 `home_assistant` 段，含 `discovery`（`enabled`/`running`/`connected`/`prefix`/`node_id`/`availability_topic`/`entities`/`published`/`errors`/`last_error`）与 `notify`（`enabled`/`service`/`url_configured`/`token_configured`/`published`/`failed`/`last_error`/`last_ok_ts`）；未启用 Discovery 时仅挂载禁用状态，`start()`/`close()` 幂等；上述开关在启动时加载，修改需重启生效。验收用例 `tests/test_ha_integration.py`（11 例）。

#### 存储后端选择与注入（D1）

- 生产路径：`api/bootstrap.py::build_state` 经 `storage.factory.build_storage(settings)` 按 `CAMWATCH_STORAGE_BACKEND` 选择后端（当前内置仅 `sqlite`；未知值在启动与 `camwatch --check` 显式报 `StorageConfigError`，不静默降级），构造后经 `validate_storage` 校验 `Storage` 协议（58 个公开方法的成员存在性与宽松签名绑定）。
- 注入路径（测试/嵌入）：`build_state(settings, db=...)` / `create_app(settings, db=...)` 直接传入 `Storage` 实现，同样经 `validate_storage` 校验；所有权移交 `AppState` 并在 `shutdown()` 关闭。
- `camwatch --check` 输出存储段落（`[可用] 存储后端 sqlite (schema v6)`，schema 版本不匹配报错并返回退出码 1）。验收见 `tests/test_storage_injection.py`。

#### REST 路由扩展（自动发现）

`camwatch/api/routes/__init__.py` 通过 `discover_routers()` 自动聚合同包下所有非下划线开头的子域模块中的 `router`，并跳过不含 `router` 的工具模块（如 `_common.py`）。新增路由域只需在 `camwatch/api/routes/` 下新建 `<domain>.py` 并定义 `router = APIRouter(prefix="/api")`，无需修改 `__init__.py`；验收用例见 `tests/test_route_discovery.py`。

### 6.2 演示模式（无需摄像头/模型，约 5 分钟）

```bash
cd app
CAMWATCH_STUB=1 .venv/bin/python -m camwatch.cli
```

打开 `http://127.0.0.1:8080`。合成视频源 + Stub 检测器/姿态/人脸/VLM 会自动跑通"巡检 → 命中 → 初筛 → 加密采样 → VLM → 落库"，右上角显示"演示模式 (stub)"。

### 6.3 真实模式

1. 编辑 `app/.env`（不要设 `CAMWATCH_STUB=1`），最小配置示例：

```ini
CAMWATCH_DB=data/camwatch.db
CAMWATCH_EVIDENCE_DIR=data/evidence
CAMWATCH_MEDIA_RTSP_BASE=rtsp://127.0.0.1:8554

CAMWATCH_YOLO_MODEL=yolov8n.pt
CAMWATCH_YOLO_DEVICE=cpu
CAMWATCH_POSE_MODEL=yolov8n-pose.pt
CAMWATCH_FACE_DIR=data/known_faces

CAMWATCH_VLM_BASE_URL=http://127.0.0.1:11434/v1
CAMWATCH_VLM_API_KEY=ollama
CAMWATCH_VLM_MODEL=qwen2.5vl:7b

CAMWATCH_CLIPS_ENABLED=1
CAMWATCH_CLIPS_DIR=data/clips
```

2. 准备模型与服务：

```bash
# 本地 Ollama（或任意 OpenAI 兼容服务，改 BASE_URL/API_KEY/MODEL）
ollama pull qwen2.5vl:7b
curl http://127.0.0.1:11434/v1/models

# YOLO / 姿态权重：首次推理自动下载到当前目录，离线环境可手动放到 app/ 下
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt'); YOLO('yolov8n-pose.pt')"
```

3. 自检并启动：

```bash
cd app
.venv/bin/python -m camwatch.cli --check     # 依赖、权重完整性、人脸组件、VLM 可达性；失败返回非 0
.venv/bin/python -m camwatch.cli --port 8080
```

打开 `http://127.0.0.1:8080`（不要用 `localhost` 以免 IPv6 解析问题；服务默认只监听 IPv4 回环）。
首次启动会在工作目录下自动创建 `data/camwatch.db`、`data/evidence/`、`data/clips/`、`data/known_faces/` 与日志文件；**工作目录必须是 `app/`**，因此实际落盘位置是 `app/data/`（仓库根目录下的 `data/` 不是运行目录）。

### 6.4 局域网访问与鉴权

```ini
CAMWATCH_HOST=0.0.0.0
CAMWATCH_API_TOKEN=请换成足够长的随机令牌   # 可选：供脚本/健康检查使用
```

- 默认开启登录鉴权（`CAMWATCH_AUTH_ENABLED=1`）：未登录访问 `http://<host>:8080/` 会自动跳转到独立登录页 `/login`，用 `admin / admin` 登录，**首次登录强制修改密码**（至少 8 位、不能与用户名相同）；改密后需用新密码重新登录，顶栏「修改密码」进入 `/login?change=1`。
- 浏览器登录后由服务端下发 HttpOnly + SameSite=Lax 会话 Cookie；Cookie 会话的写请求需带 `X-CSRF-Token`（前端自动附带），Bearer 调用免 CSRF。
- 全部 `/api`（白名单：`/api/health`、`/api/auth/login|me|logout`）与 `/docs`、`/redoc`、`/openapi.json` 受保护；`/login` 登录页与首页静态资源放行但不含敏感数据，未登录访问 `/` 返回 302 到 `/login`，证据图/人脸图/录像只能经鉴权接口读取。
- 脚本/curl 使用 `Authorization: Bearer <CAMWATCH_API_TOKEN>`（兼容 `X-API-Key`），不依赖用户密码与改密；`CAMWATCH_API_TOKEN` 留空只表示不启用服务令牌，不会关闭登录鉴权。
- 忘记管理员密码：在 `app/` 下执行 `.venv/bin/python scripts/reset_admin_password.py`（可用 `--db` 指定库；默认取 `CAMWATCH_DB`）重置回 `admin/admin`，同时恢复首次登录强制改密、解除失败锁定并吊销该账号全部会话，无需停服务。
- 当前为单管理员、无 HTTPS、无角色权限；跨网访问请走 VPN 或带认证的反向代理，**不要把 8080 裸露公网**。MediaMTX 的 HLS(8888)/RTSP(8554) 默认匿名可读，需另行按 `docs/MEDIAMTX_GUIDE.md` 收紧。

---

## 7. 部署方式 B：Docker Compose（应用 + MediaMTX + Ollama + 可选 MQTT）

相关文件：`deploy/Dockerfile`、`deploy/docker-compose.yml`、`deploy/entrypoint.sh`、`deploy/.env.deploy.example`。

### 7.1 三步启动

```bash
cd app
cp deploy/.env.deploy.example .env        # 按需修改端口、令牌、模型等
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build

# 查看构建/拉模型进度
docker compose -f deploy/docker-compose.yml --env-file .env logs -f camwatch ollama-init
```

打开 `http://127.0.0.1:8080`（或 `.env` 中 `CAMWATCH_PORT` 指定端口）。
首次启动会构建镜像并拉取 `qwen2.5vl:7b`（`ollama-init` 一次性容器，完成后退出），耗时较长；之后重启不再重复。

### 7.2 服务与端口

| 服务 | 作用 | 宿主机端口 |
|---|---|---|
| `camwatch` | 应用 + 管理界面 | `${CAMWATCH_PORT:-8080}` → 容器 8080 |
| `mediamtx` | RTSP 媒体网关 + HLS 预览 | 8554、8888 |
| `ollama` | VLM 推理 | 11434（可选调试） |
| `emqx` | 可选 MQTT broker（`--profile mqtt`） | 1883、18083 |
| `ollama-init` | 一次性拉取模型 | 无 |

Compose 为 `camwatch` 注入的覆盖值：`CAMWATCH_HOST=0.0.0.0`、`CAMWATCH_PORT=8080`、`CAMWATCH_MEDIA_RTSP_BASE=rtsp://mediamtx:8554`、`CAMWATCH_VLM_BASE_URL=http://ollama:11434/v1`，以及容器内持久化路径 `/app/data/*`、模型路径 `/app/data/models/yolov8n*.pt`。
容器入口先以 root 准备目录并 `chown` 给 `camwatch`（uid 10001）再 `gosu` 降权；启动前会等待 Ollama（`CAMWATCH_WAIT_OLLAMA=1`，最多约 120s）并执行 `--check`（`CAMWATCH_ENTRYPOINT_CHECK=1`，失败不阻塞启动）。
`camwatch` 健康检查每 30s 请求 `http://127.0.0.1:8080/api/health`（该端点免登录放行）。

### 7.3 持久化与模型权重

宿主机 `app/data/` 挂载到 `/app/data`：

- `camwatch.db`、`evidence/`、`clips/`、`known_faces/`、`test_videos/`、`recordings/`
- `models/`：YOLO/姿态权重（首次推理自动下载；离线环境请提前放入 `app/data/models/yolov8n.pt` 与 `yolov8n-pose.pt`）
- `ollama/`：Ollama 模型文件

> `deploy/.env.deploy.example` 默认 `CAMWATCH_CLIPS_ENABLED=1`、`CAMWATCH_PREVIEW_MODE=auto`、`CAMWATCH_MQTT_ENABLED=0`、`CAMWATCH_STUB=0`。Compose 挂载 `mediamtx.yml`（已开启 HLS 8888，默认不录像）。

### 7.4 启用 MQTT 通知（可选）

```ini
# .env
CAMWATCH_MQTT_ENABLED=1
CAMWATCH_MQTT_HOST=emqx
CAMWATCH_MQTT_PORT=1883
```

```bash
docker compose -f deploy/docker-compose.yml --env-file .env --profile mqtt up -d
```

`emqx` 默认 `admin/public` 仅用于本地调试，启用后请修改密码或不要暴露 18083。通知去重/静默/摘要通过摄像头 `notify_policy` 或全局 `CAMWATCH_NOTIFY_DEDUP_S` / `CAMWATCH_NOTIFY_SUMMARY` 配置。

### 7.5 GPU 与安全说明

- 需要 GPU 加速时先安装 nvidia-container-toolkit，再取消 `docker-compose.yml` 中 `ollama.deploy.resources` 注释；同时按需调整 `CAMWATCH_YOLO_DEVICE`/`CAMWATCH_POSE_DEVICE` 与 GPU 传递（当前 camwatch 镜像默认未配置 GPU 资源预留）。
- **不要把 8080 直接暴露公网**；首次登录后立即修改 `admin` 默认密码，按需设置 `CAMWATCH_API_TOKEN` 并限制来源，或走 VPN/认证反向代理。
- 宿主机数据目录权限问题：入口会尝试 chown `/app/data`；rootless Docker 仍报错时把宿主机 `app/data` 属主改为 10001 或临时以 root 运行。

---

## 8. 部署方式 C：仓库一键脚本（已有本地容器环境）

`scripts/start_all.sh` 面向已存在 `mediamtx` / `emqx` 容器的本机环境，**不负责创建容器**；默认不推流。它会体检依赖、探测/启动容器、按需推流、前台启动应用并在 Ctrl+C 时清理推流。

```bash
cd app
./scripts/start_all.sh                 # 真实模式，不推流（使用 .env 已配置的摄像头/外部推流）
./scripts/start_all.sh --stub          # 演示模式（不推流、关闭 MQTT）
./scripts/start_all.sh --push          # 真实模式 + 本地视频推流一遍
./scripts/start_all.sh --loop          # 推流并循环（隐含 --push）
./scripts/start_all.sh --push --video fall_mix_input.mp4 --path cam_front_door
./scripts/start_all.sh --no-broker     # 跳过 emqx 检查
./scripts/start_all.sh --no-push       # 显式关闭推流
./scripts/start_all.sh --port 9000
./scripts/start_all.sh --check         # 只体检不启动
```

- 默认容器端口约定：MediaMTX 宿主机 RTSP `58554`、EMQX 宿主机 MQTT `60102`（可用 `CAMWATCH_RTSP_PORT` / `CAMWATCH_MQTT_PORT` / 容器名环境变量覆盖）。
- 推流视频目录：`CAMWATCH_VIDEO_DIR` 或 `.env` 的 `CAMWATCH_VIDEO_DIR`，默认 `app/data/test_videos`；默认视频 `fall_mix_input.mp4`。
- 辅助脚本：`scripts/push_ctl.sh`（独立起停推流）、`scripts/push_to_mediamtx.sh`、`scripts/probe_stream.sh`（OpenCV 读 5 帧验证拉流）、`scripts/stop_all.sh`（异常残留清理）、`scripts/sync_rules.py`（把线上规则同步到 `rule_specs.py` 定义，支持 dry-run/`--apply`/`--delete`/`--full` 且写前自动备份 DB）、`scripts/calibrate_face_threshold.py`、`scripts/export_face_baseline.py`。
- 如果只是普通单机部署，优先使用第 6 或第 7 节方式，不依赖这些本地容器约定。

---

## 9. 视频接入、模型与初始化

### 9.1 视频接入（最终都体现为一个 `pull_url`）

- **方式 A：摄像头/NVR 直连**（推荐先跑通）：摄像头管理页来源类型 `direct`，`pull_url` 填完整 RTSP 地址；先用 `ffprobe` 验证：

```bash
ffprobe -v error -rtsp_transport tcp \
  -i "rtsp://账号:密码@摄像头IP:554/码流路径" \
  -show_entries stream=codec_name,width,height -of default=nw=1
```

常见路径：海康 `/Streaming/Channels/101`（主）/`102`（子）；大华 `/cam/realmonitor?channel=1&subtype=1`；Reolink `/h264Preview_01_main`。密码中的 `@ # : /` 需 URL 编码；建议先用低分辨率 H.264 子码流。

- **方式 B：MediaMTX 中转**：启动 MediaMTX（`cp mediamtx.yml ... && ./mediamtx mediamtx.yml`，或 Compose 的 `mediamtx` 服务）；摄像头/ffmpeg 推流到 `rtsp://<主机>:8554/<路径>`；camwatch 侧来源类型 `mediamtx`，`ingest_path=<路径>`，`pull_url` 留空自动拼接。无摄像头时可用 `scripts/push_to_mediamtx.sh` 或 ffmpeg 推测试视频。
- **ONVIF 自动发现**：摄像头页「ONVIF 发现」→ 填网段（默认取本机出口 IP /24，可用 `CAMWATCH_ONVIF_NETWORK` 指定）匿名扫描 → 选设备填账号密码 → 获取主/子码流地址 → 填入表单。设备须支持 ONVIF 且与管理端同二层网络、时间同步；凭据不落库。
- **实时预览**：默认 `CAMWATCH_PREVIEW_MODE=auto`，摄像头走 MediaMTX 且网关开启 HLS 时浏览器优先播放 HLS（`:8888`），失败自动回退 `/api/cameras/{id}/snapshot` 5fps 轮询；`snapshot` 模式强制只用快照。

### 9.2 模型与依赖

- **YOLO 权重**：默认 `yolov8n.pt`；自定义模型类别名须与规则 `trigger_classes` 一致。
- **姿态权重**：默认 `yolov8n-pose.pt`；`CAMWATCH_POSE_ENABLED=0` 可整体关闭姿态初筛。
- **人脸组件**：安装 `insightface==0.7.3` + `onnxruntime==1.20.1` 后首次识别会下载 `buffalo_l`（约 300 MB）；Apple Silicon 编译问题可先 `pip install cmake`，装不上就保持依赖缺失状态（自动纯 VLM）或 `CAMWATCH_FACE_ENABLED=0`。可用 `scripts/calibrate_face_threshold.py` 现场标定阈值/不确定带。
- **VLM**：推荐本地 Ollama `qwen2.5vl:7b`，或任意 OpenAI 兼容端点（`CAMWATCH_VLM_BASE_URL` 必须含 `/v1`）。首次启动可运行 `--check` 验证可达性；本地 Ollama 若需并发 >1，需同时修改 Ollama 侧 `OLLAMA_NUM_PARALLEL` 与本项目 `CAMWATCH_VLM_MAX_CONCURRENCY`（显存不够保持 1）。

### 9.3 界面初始化与链路验证

1. 空间管理：建空间（如客厅大门、楼梯、走廊、卧室1、卧室2、卫生间）。
2. 摄像头：建摄像头、选空间/来源、填 `pull_url` 或 `ingest_path`、勾选规则，点「测试流」确认返回分辨率/帧率。
3. 事件规则：按需调整预置规则参数或新建规则；保存即热更新管道。
4. 家人库：录入每位家人 3~5 张正脸/侧脸/不同光线照片（同一人多角度放在同一姓名下），点「重建索引」。
5. 运行状态：确认 `state=idle`、采样帧增长 → 人入镜 YOLO 命中增长 → 触发后 VLM 调用增长 → 事件记录出现结果/证据图/可回放片段。
6. 若接入了 `GET /api/health/alerts`，确认健康状态正常（无持续告警）。

---

## 10. 关键配置速查（代码默认值）

完整清单见 `app/.env.example`（每项带注释）与 `docs/USER_GUIDE.md §8`；组件实现选择 `CAMWATCH_*_IMPL` 见 [§6.1 组件扩展点](#61-安装)。`.env` **只在同名环境变量未设置时生效**；相对路径基于启动工作目录（统一在 `app/` 下启动，即相对 `app/`，如 `data/camwatch.db` → `app/data/camwatch.db`）。以下为**代码内默认值**，与 `.env.example` 模板不同处已单独标注：

| 配置 | 默认值 | 说明 |
|---|---|---|
| `CAMWATCH_TIMEZONE` | `Asia/Shanghai` | 存储为带偏移 ISO 8601，界面/推送按此时区 |
| `CAMWATCH_DB` / `CAMWATCH_EVIDENCE_DIR` | `data/camwatch.db` / `data/evidence` | 存储路径 |
| `CAMWATCH_STORAGE_BACKEND` | `sqlite` | 存储后端选择；当前内置仅 `sqlite`，未知值启动/`--check` 显式报错；测试可经 `build_state(..., db=...)` / `create_app(..., db=...)` 注入 `Storage` 实现 |
| `CAMWATCH_CLIPS_ENABLED` / `CAMWATCH_CLIPS_DIR` | `1` / `data/clips` | 事件片段录像开关与目录；缺 ffmpeg 自动停用 |
| `CAMWATCH_CLIP_PRE_S` / `POST_S` / `TAIL_S` / `MAX_S` | `5` / `15` / `2` / `30` | 片段时长参数（秒） |
| `CAMWATCH_CLIPS_RETENTION_DAYS` / `MAX_BYTES` | `7` / `10737418240` | 片段保留天数与总量上限（10GB） |
| `CAMWATCH_MEDIA_RTSP_BASE` | `rtsp://127.0.0.1:8554` | MediaMTX 基地址，用于拼接 mediamtx 来源 `pull_url` |
| `CAMWATCH_PREVIEW_MODE` / `HLS_BASE_URL` | `auto` / 空 | 预览模式 `auto`/`hls`/`snapshot`；HLS 基地址为空时按浏览器主机名 + `:8888` 推导 |
| `CAMWATCH_HOST` / `CAMWATCH_PORT` | `127.0.0.1` / `8080` | 监听地址与端口 |
| `CAMWATCH_AUTH_ENABLED` | `1` | 登录鉴权总开关（默认开启；仅测试/排障时置 0，生产勿关） |
| `CAMWATCH_SESSION_TTL_S` | `86400` | 浏览器会话 Cookie 有效期（秒）；`0`=不过期（浏览器会话 Cookie） |
| `CAMWATCH_API_TOKEN` | 空 | 非空时启用服务级 Bearer 令牌（脚本/健康检查用，免 CSRF，不受改密影响）；留空不会关闭登录鉴权 |
| `CAMWATCH_AUTO_START` | `1` | 启动时自动拉起已启用摄像头管道 |
| `CAMWATCH_STUB` | 未设置（按 `== "1"` 启用） | 演示模式，替换真实视频源与组件 |
| `CAMWATCH_YOLO_MODEL` / `CONF` / `IOU` / `DEVICE` | `yolov8n.pt` / `0.35` / `0.45` / `cpu` | YOLO 检测 |
| `CAMWATCH_POSE_ENABLED` / `MODEL` / `CONF` / `FALL_THRESHOLD` | `1` / `yolov8n-pose.pt` / `0.35` / `0.6` | 姿态初筛；`REQUIRE_ANGLE=1`、`MIN_KEYPOINTS=4` |
| `CAMWATCH_FACE_ENABLED` / `FACE_DIR` / `THRESHOLD` / `MODEL` | `1` / `data/known_faces` / `0.45` / `buffalo_l` | 人脸初筛；`MIN_PX=48`、`DET_SIZE=640`、`DET_THRESHOLD=0.5`、`MIN_SIMILARITY=0.10`、`UNKNOWN_BAND=0.24`、`VOTE_FRAMES=2`、`VOTE_WINDOW_S=8.0`、`INDEPENDENT=1` |
| `CAMWATCH_TRACK_ENABLED` | `0` | 跨帧身份跟踪全局默认（摄像头可三态覆盖）；`ANCHOR_MIN_PX=96`、`ANCHOR_MIN_DET=0.6`、`ANCHOR_TOPK=3`、`MAX_AGE_S=3.0`、`GRACE_S=2.0` |
| `CAMWATCH_VLM_ENABLED` / `BASE_URL` / `MODEL` / `TIMEOUT` | `1` / `http://127.0.0.1:11434/v1` / `qwen2.5vl:7b` / `180` | VLM 客户端；`ERROR_RETRY_S=2.0` |
| `CAMWATCH_VLM_ERROR_CLASSIFY` / `MAX_RETRIES` | `1` / `2` | 瞬态错误分类与重试 |
| `CAMWATCH_VLM_GLOBAL_QUEUE` / `MAX_CONCURRENCY` / `QUEUE_MAX` | `1` / `1` / `8` | C3 全局队列；`QUEUE_WAIT_TIMEOUT=240`、`BACKLOG_STREAK=4` |
| `CAMWATCH_VLM_CONTEXT_TOKENS` / `OUTPUT_RESERVE_TOKENS` / `TOKENS_PER_IMAGE` / `PROMPT_TOKENS` | `8192` / `512` / `2000` / `800` | 上下文预算；`CONTEXT_OVERFLOW_RETRIES=1`、`RESPONSE_FORMAT=0` |
| `CAMWATCH_VLM_MISS_BACKOFF_S` | `0` | 未命中退避（**`.env.example` 模板设为 `20`**，复制模板后会按 20 生效） |
| `CAMWATCH_VLM_FALLBACK_TO_POSE` / `PROBE_INTERVAL_S` | `0` / `30` | VLM 失败降级姿态（仅 `use_pose` 规则） |
| `CAMWATCH_FRAME_WIDTH` / `JPEG_QUALITY` / `RING_MAX_FRAMES` | `640` / `80` / `300` | 帧处理 |
| `CAMWATCH_VLM_KEEPALIVE_INTERVAL` | `1.0` | 全规则在 VLM 时低频续帧（0 关闭） |
| `CAMWATCH_PREFETCH_ENABLED` / `FPS` / `WIDTH` | `1` / `4.0` / `320` | 预触发小图缓存 |
| `CAMWATCH_MOTION_ENABLED` / `FPS` / `DIFF_WIDTH` | `1` / `4.0` / `160` | C1 运动检测（仅存在 motion 规则时计算） |
| `CAMWATCH_ROI_ENABLED` / `PAD` / `MIN_GAIN` | `1` / `1.2` / `0.5` | ROI 裁剪；人脸二次放大 `ROI_FACE_BOOST=1`（`MIN_SIDE=192`、`MAX_SCALE=6.0`、`TRIGGER_PX=96`），基础 `ROI_MIN_SIDE=256`、`ROI_MAX_SCALE=4.0` |
| `CAMWATCH_SCHEDULE_CHANGE_THRESHOLD` / `GATE_MIN_INTERVAL_S` / `MAX_INTERVAL_S` | `0.01` / `60` / `600` | schedule 静止门控（阈值 0 关闭） |
| `CAMWATCH_STREAM_BUFFER_S` | `0` | 流缓冲延迟（**`.env.example` 模板设为 `2.0`**） |
| `CAMWATCH_STREAM_MAX_AGE_S` | `0` | 仅作为摄像头对象缺少 `stream_max_age_s` 时的兜底值；正常以摄像头字段为准（**`.env.example` 模板设为 `180`**） |
| `CAMWATCH_STREAM_MAX_FAILURES` / `FAILURE_BURST` / `FAILURE_WINDOW_S` / `FROZEN_S` | `3` / `5` / `60` / `90` | 流健康判定与重连 |
| `CAMWATCH_COOLDOWN_PERSIST` | `0` | 启动时是否从 SQLite 恢复未到期冷却（写入始终进行） |
| `CAMWATCH_MQTT_ENABLED` / `HOST` / `PORT` / `TOPIC_PREFIX` / `QOS` | `0` / `127.0.0.1` / `1883` / `camwatch/incident` / `1` | MQTT 发布（可选用户名/密码） |
| `CAMWATCH_NOTIFY_DEDUP_S` / `CAMWATCH_NOTIFY_SUMMARY` | `0` / `0` | 全局默认通知策略（摄像头 `notify_policy` 优先） |
| `CAMWATCH_NOTIFIER_IMPL` / `CAMWATCH_NOTIFIER_IMPLS` | 空（默认 `mqtt`） / 空 | 通知器单实现与多通道广播（D3，逗号分隔有序列表，如 `mqtt,acme`）；两者互斥，冲突/空项/重复项启动与 `--check` 显式报错；多通道先经通知策略裁决一次再 fan-out |
| `CAMWATCH_DETECTOR_IMPLS` / `CAMWATCH_VLM_IMPLS` | 空 | 1.5 多实现 failover（逗号分隔有序链，与各自 `*_IMPL` 互斥）；主实现异常/违约/熔断时切换下一个，全部失败回退默认实现 |
| `CAMWATCH_PLUGIN_ALLOWLIST` | 空（不过滤） | 1.5 插件白名单：逗号分隔 entry point 入口名或前缀（如 `detector.acme,incident.demo,notifier.*,routes.acme`），`*` 全放行；统一过滤 `camwatch.components`、`camwatch.events`、`camwatch.pet_reid` 与 `camwatch.routes` |
| `CAMWATCH_COMPONENT_GUARD_THRESHOLD` / `COOLDOWN_S` / `CLOSE_TIMEOUT_S` | `3` / `30` / `2` | 1.5 组件守卫：连续失败熔断阈值、冷却秒数、`close()` 超时保护秒数 |
| `CAMWATCH_EVENT_BUS_MODE` / `MAX_QUEUE` / `HANDLER_WARN_S` | `sync` / `256` / `1.0` | 1.5 事件总线派发模式（`sync` 同步 / `queue` 有界队列异步、满时丢最旧）、队列上限与慢处理器告警阈值 |
| `CAMWATCH_PET_MONITOR_ENABLED` / `PET_LOST_AFTER_S` / `PET_EVAL_INTERVAL_S` | `1` / `1800` / `30` | M4 宠物丢失状态机：总开关、默认丢失阈值秒数（0~604800，档案 `lost_after_s` 可覆盖）、后台评估周期秒数（0.05~3600） |
| `CAMWATCH_PET_REID_IMPL` | 空 | M4 宠物个体 re-ID 解析器入口名（`camwatch.pet_reid` entry_points，如 `acme`；留空=内置物种级 `SpeciesOnlyResolver`） |
| `CAMWATCH_ZONE_ROI_ENABLED` / `ZONE_ROI_PAD` | `1` / `0.1` | M5 空间级区域 ROI：开启后绑定区域的 schedule 规则按外接矩形（外扩比例 0~1）裁剪送 VLM 与门控；关闭回退全幅 |
| `CAMWATCH_RULE_STATE_PERSIST` | `1` | M5 schedule 规则 `last_verdict` 持久化到 `zone_states`（0=仅内存旧行为） |
| `CAMWATCH_SENSOR_FUSION_ENABLED` | `1` | M6 传感器与 VLM 判定融合开关：开启时 active 读数可覆盖 VLM 未命中（`sensor_fusion.override`）、inactive 与命中冲突标注 `conflict` 并触发强制复核；`0` 仅记录状态/历史不参与规则融合 |
| `CAMWATCH_SENSOR_MQTT_ENABLED` | `0` | M6 传感器 MQTT 订阅开关：开启且存储可用时订阅 `<topic_prefix>/#`（复用 `CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`） |
| `CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX` / `CLIENT_ID` / `QOS` | `camwatch/sensor` / `camwatch-sensor` / `1` | M6 传感器 MQTT 主题前缀（`<prefix>/<space_id>/<sensor_id>` 等）、客户端 ID、QoS（0~2） |
| `CAMWATCH_HA_DISCOVERY_ENABLED` | `0` | M7 Home Assistant MQTT Discovery 开关：开启且 MQTT 连接可用时发布 HA 实体配置（传感器 `binary_sensor` / 事件 `event`）、状态与 availability；默认关 |
| `CAMWATCH_HA_DISCOVERY_PREFIX` | `homeassistant` | M7 HA Discovery 主题前缀（自动去首尾 `/`） |
| `CAMWATCH_HA_NODE_ID` | `camwatch` | M7 本机节点标识（用于 `unique_id`、主题路径与 `camwatch/ha/<node>/*`；非字母数字归一化为 `_`） |
| `CAMWATCH_HA_URL` | 空 | M7 Home Assistant 基地址（如 `http://homeassistant.local:8123`，末尾 `/` 自动去除）；留空则 `notifier.ha` 退回 Noop |
| `CAMWATCH_HA_TOKEN` | 空 | M7 Home Assistant 长期令牌（`Authorization: Bearer`）；留空则 `notifier.ha` 退回 Noop，令牌值不出现在健康统计/错误/日志 |
| `CAMWATCH_HA_NOTIFY_SERVICE` | `persistent_notification.create` | M7 HA 通知服务（`<domain>.<service>` 或 `<domain>/<service>`，非法值启动/`--check` 校验报错） |
| `CAMWATCH_HA_NOTIFY_TIMEOUT_S` | `5` | M7 HA 通知 REST 请求超时秒数（0.5~60） |
| `CAMWATCH_HEALTH_SUSTAIN_S` / `DISK_WARN` / `DISK_CRITICAL` | `60` / `0.8` / `0.95` | 健康告警阈值 |
| `CAMWATCH_ONVIF_NETWORK` / `PORTS` / `TIMEOUT` / `CONCURRENCY` / `MAX_HOSTS` | 本机网段 `/24` / `80` / `1.5` / `32` / `4096` | ONVIF 发现 |
| `CAMWATCH_LOG_LEVEL` / `LOG_FILE` | `INFO` / `data/camwatch.log` | 日志级别与文件（留空关闭文件日志） |
| `CAMWATCH_LOG_MAX_BYTES` / `BACKUP_COUNT` / `TOTAL_MAX_BYTES` | `10485760` / `5` / `52428800` | 日志轮转：10MB/文件、5 个备份、总上限 50MB |

---

## 11. 运维指南

### 11.1 备份与恢复

- 数据库启用 WAL；服务运行中备份请用 SQLite 在线备份（例如 `sqlite3 data/camwatch.db ".backup backup.db"` 或 `scripts/sync_rules.py` 同款 `sqlite3.Connection.backup`），不要仅复制单个主文件而忽略 `-wal/-shm`。
- 需要一并备份：`data/camwatch.db`、`data/evidence/`、`data/clips/`、`data/known_faces/`、`.env`。模型权重可按需重下。
- 恢复：停服务 → 替换数据目录/数据库 → 启动；启动时会按 `PRAGMA user_version` 自动迁移到 schema v6。

### 11.2 升级

```bash
cd app
# 1) 备份数据库与数据目录
# 2) 更新代码后：
source .venv/bin/activate && pip install -r requirements.txt
# 3) 规则定义更新（可选；默认仅同步 prompt/schema，不覆盖现场阈值）：
python scripts/sync_rules.py            # 先看计划
python scripts/sync_rules.py --apply    # 确认后应用（自动备份 DB）
# 4) 重启应用
```

### 11.3 日志与磁盘

- 日志默认同时输出终端与 `data/camwatch.log`，按 10MB 切分、保留最多 5 个备份、总量上限 50MB；`CAMWATCH_LOG_MAX_BYTES=0` 关闭轮转。
- 事件片段默认保留 7 天 / 10GB，最旧优先清理；证据图随事件删除/清空级联清理；建议定期检查 `data/` 占用。
- 常用诊断接口：`GET /api/health`（组件与队列/存储状态）、`GET /api/status`（每路状态、per-rule 状态、冷却、通知策略态、队列告警）、`GET /api/health/alerts`（持续条件告警）、`GET /api/schema/rules`（规则字段元数据）。

### 11.4 后台常驻

- **macOS launchd**：参见 `docs/REAL_MODE_SETUP.md §11` 的 plist 示例（注意其文档前置提示，路径按实际替换）。
- **Linux systemd** 示例：

```ini
[Unit]
Description=camwatch home monitor
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/home-monitor/app
EnvironmentFile=/opt/home-monitor/app/.env
ExecStart=/opt/home-monitor/app/.venv/bin/python -m camwatch.cli
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

> 使用 systemd 时注意 `.env` 中带注释/引号的写法与 `EnvironmentFile` 兼容性，必要时通过 `Environment=` 逐项设置；MediaMTX/Ollama 需另行配置自启。

---

## 12. 安全与隐私边界

- **已做**：默认只监听 `127.0.0.1`；内置登录鉴权（admin/admin 首登强制改密、scrypt 加盐哈希、登录失败 5 次锁 5 分钟、HttpOnly/SameSite=Lax 会话 Cookie、写请求 CSRF 令牌、登录 Origin 校验）；可选服务级 Bearer 令牌保护全部 `/api` 与文档端点；证据图不再静态挂载，只经鉴权接口读取；RTSP 密码在界面列表脱敏显示。
- **未做**：多用户/角色权限、HTTPS、RTSP 凭据加密存储、日志脱敏、人脸活体检测。请勿直接暴露公网，建议内网/VPN 或认证反向代理；MediaMTX 的 HLS/RTSP 端口默认匿名可读，需单独加固。
- **数据最小化**：VLM 指向本地 Ollama 可让截图不出户；云端 VLM 会把图发给第三方。卫生间建议只开摔倒/漏水，不开陌生人等描述类规则。
- **`.env` 与数据目录**：含 RTSP 凭据/VLM Key/家庭照片，不要提交 Git；`.gitignore` 已忽略 `.env`、`app/data/`、模型权重；部署时注意文件权限。
- **录像**：默认只录事件片段且按保留策略清理；需要 MediaMTX 连续录像时务必设置 `recordDeleteAfter`。

---

## 13. 已知限制与验收

### 13.1 当前未完成/限制（与代码一致）

- 宠物丢失状态机已实现（按「空间+物种」归组、跨摄像头 last_seen 超时判定丢失并派发 `pet_lost` / `pet_returned`）；个体级 re-ID 仅提供 `camwatch.pet_reid` 插件扩展点，内置 `SpeciesOnlyResolver` 为物种级归组，不带预训练宠物 ReID 模型。
- 窗户/漏水支持空间级区域 ROI（多边形按「摄像头+规则」绑定裁剪）、schedule 规则状态持久化（`zone_states` 跨重建/重启）与外部水浸/门窗传感器输入融合（M6：`POST /api/sensors/events` 或 MQTT 订阅，可选 `SensorRepository`、schema v6）；尚未内置其它传感器协议直连（Zigbee/Z-Wave/蓝牙）。
- Home Assistant 原生集成已实现（M7：可选 MQTT Discovery 暴露传感器/事件实体，内置 `notifier` 实现 `ha` 调用 HA REST 通知服务，`POST /api/ha/discovery/refresh` 刷新与清理）；不提供 HACS custom component，也不自动创建/管理 HA 长期令牌与用户账号，需在 HA 侧启用 MQTT 集成并手动配置令牌（`CAMWATCH_HA_TOKEN`）。
- 无内置 7×24 连续录像；无邮件/手机推送（MQTT/HA 通知可外接）；健康告警只有接口无页面/主动推送。
- 扩展点为**安装期发现**（`entry_points`）+ 装配期校验 + 1.5 组件热重载：安装/卸载插件或事件订阅者后仍需重启进程（热重载只切换已安装实现，不重新加载已导入的第三方包代码）；`CAMWATCH_*_IMPL` 改动在 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notify_policy` / `notifier` 上可经 `POST /api/admin/components/reload` 热生效，`stream` / `tracker` / `clip_encoder` 用 `Camera.component_overrides` 按路生效或重启；事件总线为进程内派发（`EventBus` 支持 sync/queue，不持久化不跨进程，跨进程仍用 MQTT 等组件）；组件支持多实现（`detector`/`vlm` failover、`notifier` fan-out）与按摄像头覆盖，其余仍单实现；宠物 re-ID 解析器 `CAMWATCH_PET_REID_IMPL`、区域 ROI、传感器与 Home Assistant 相关开关（`CAMWATCH_SENSOR_*` / `CAMWATCH_HA_*`）在启动配置时加载，修改需重启生效（区域/绑定 CRUD 下次巡检热生效，传感器读数经 HTTP/MQTT 实时生效）；存储后端注入点已具备但内置仅 SQLite。
- 无多角色/HTTPS/凭据加密/活体检测；登录鉴权为单管理员（admin），可配服务级 Bearer 令牌。
- 真实摄像头与真实 VLM 场景的误报率/漏报率/端到端延迟尚未由仓库内测试证明；本地测试全部使用 stub 与合成流，`test_mqtt_notify.py` 的 live broker 用例默认跳过。

### 13.2 自测与验收命令

```bash
cd app
.venv/bin/python -m camwatch.cli --check
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy camwatch
bash scripts/check_js.sh   # 前端 ES module 语法校验（需要 node；vendor 跳过）
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -q --cov --cov-report=term-missing   # 覆盖率（CI 门禁 --cov-fail-under=89）
# 当前基线（2026-12-25）：607 collected, 606 passed, 1 skipped（MQTT live 用例；示例插件已真装）
```

真实模式链路验收顺序：流可达（测试流/ffprobe）→ 采样帧增长 → YOLO 命中增长 → 触发加密采样 → VLM 调用与事件落库 → 证据图/片段/标注/通知符合配置 → 健康接口无持续告警。准确率建议用「评估与漏报」页记录人工确认与漏报区间后按分层指标实测，不达标不建议作为唯一安全报警器。

### 13.3 覆盖率基线与门禁

- 配置：`pyproject.toml` 的 `[tool.coverage.run]`（`source=["camwatch"]`、`branch=true`，`omit` 排除 `camwatch/web/*` 与 `__main__.py`）；本地默认 `pytest` 不加载覆盖率，只有显式 `--cov` 或 CI 才统计。
- 测量方式（2026-12-24 基线）：`cd app && .venv/bin/python -m pytest -q --cov --cov-report=term-missing`，结果 **总覆盖率 90.9%**（13127 语句；多次全量运行间存在约 0.5–0.8 个百分点的分支覆盖抖动，源于后台线程路径的时序差异，明细见 `term-missing`）；契约 1.5 新增模块 `guards.py` / `failover.py` / `validation.py` / `reload.py` / `overrides.py`、M4 新增模块 `pets.py`（95.4%）/ `api/routes/pets.py`（96.5%）/ `storage/sqlite/pets.py` / `config_parts/_pets.py`、M5 新增模块 `zones.py`（89.5%）/ `api/routes/zones.py`（89.9%）/ `storage/sqlite/zones.py` / `config_parts/_zones.py`、M6 新增模块 `sensors.py`（91.4%）/ `sensor_mqtt.py`（86.6%）/ `api/routes/sensors.py`（100%）/ `storage/sqlite/sensors.py`（100%）/ `config_parts/_sensors.py`（100%）与 M7 新增模块 `ha.py`（90.5%）/ `api/routes/ha.py`（100%）/ `config_parts/_ha.py`（100%）均已纳入统计（`tests/test_validation_guard.py`、`tests/test_reload_failover.py`、`tests/test_pets.py`、`tests/test_zones.py`、`tests/test_sensors.py`、`tests/test_ha_integration.py` 覆盖）。
- CI 门禁：仅在 Ubuntu + 3.12 主环境（`test` 矩阵中的一个组合）运行 `--cov --cov-report=term-missing --cov-fail-under=89`（阈值比基线低约 1.0 个百分点作缓冲，只拦回退，不强制新代码追高）；3.11 与 macOS 任务只跑功能用例。依赖 `pytest-cov==7.1.0` / `coverage==7.18.0` 已锁定在 `requirements-dev.lock` 与 `pyproject.toml` dev extras，不进入运行时依赖。
- 低覆盖模块清单（2026-12-24 M7 基线快照，< 85%；仅供后续补测排序）：`recording/manager.py` 71.8%、`reload.py` 75.9%、`pipeline/worker_parts/_evidence.py` 78.2%、`streaming/source.py` 80.5%、`vision/identity.py` 81.3%、`vision/vlm/contract.py` 82.6%、`streaming/shared.py` 83.4%、`pipeline/worker_parts/_schedule.py` 83.7%、`api/state.py` 83.8%、`config_parts/_env.py` 84.6%。低覆盖模块主要是长流程状态机（录像分段/调度规则/证据组装/流共享）与真实模式重依赖分支，可按此清单排序补测。
- 函数长度守卫：`tests/test_function_length_guard.py` 用 AST 检查 `camwatch/` 生产代码全部函数/方法 ≤120 行（无白名单）；目前最大函数为 117 行，`recognize` / `ThreeBandPolicy.decide` / `_step_rule` / `VlmClient.analyze` / `_finish_vlm` / `CameraWorker.__init__` / `build_state` / `create_app` 与 `RecordingManager._run` 均在限内。
- 一致性由 `tests/test_coverage_gate.py` 与 `tests/test_function_length_guard.py` 守护（配置 / 依赖锁定 / CI 阈值 / 文档基线 / 函数长度）。

### 13.4 部署完成检查清单

- [ ] `.env` 已配置且未启用 `CAMWATCH_STUB=1`；`.env` 权限仅服务账号可读
- [ ] `python -m camwatch.cli --check` 通过（或明确知道依赖缺失的降级行为）
- [ ] 媒体链路：测试流返回连接正常/分辨率，或 ONVIF 获取流地址成功
- [ ] 模型：YOLO/姿态权重可用；Ollama `/v1/models` 返回目标模型；人脸依赖按需安装
- [ ] 打开管理页（`http://127.0.0.1:8080` 或配置的地址），运行状态 `idle` 且采样帧增长
- [ ] 人/宠物入镜后 YOLO 命中、VLM 调用与事件记录按预期出现
- [ ] 家人库已录入并被 `/api/faces` 识别
- [ ] 事件记录页可查看证据图/片段/标注；需要时配置通知策略与 MQTT
- [ ] 首次登录已用 `admin/admin` 登录并**修改默认密码**（`must_change_password` 门禁解除）
- [ ] 需要脚本/健康检查带凭证时已设置 `CAMWATCH_API_TOKEN`（Bearer），且未暴露公网
- [ ] 已备份 `.env` 与 `data/`（数据库使用在线备份）
- [ ] 按现场样本完成准确率/延迟验收与阈值标定

---

## 14. 文档索引与维护约定

| 文档 | 定位 |
|---|---|
| **`docs/OVERVIEW_AND_DEPLOY.md`（本文）** | **唯一现行总览 + 功能状态 + 部署/运维口径** |
| `README.md` | 精简入口页，指向本文与专题文档 |
| `docs/PLUGIN_DEVELOPMENT.md` | 插件开发指南：公开契约与版本、十类扩展点、生命周期、降级与许可 |
| `docs/USER_GUIDE.md` | 使用手册：界面、规则参数、完整配置表、REST API、排查 |
| `docs/TRACK_ENABLED_GUIDE.md` | 跨帧身份跟踪开关、作用域、参数与回退 |
| `docs/MEDIAMTX_GUIDE.md` | MediaMTX 推流/拉流、认证、Docker、录像与排错 |
| `docs/REAL_MODE_SETUP.md` | 真实模式部署专题（照做版，部分内容可能滞后，安装口径以本文 §6.1 为准） |
| `docs/USAGE.md` | 本机操作速查：启停脚本、本地视频推流、emqx 告警订阅（安装/参数/排错见本文与 `USER_GUIDE.md`） |
| `deploy/README.md` | Docker Compose 部署速查 |

**维护规则**：代码改动影响功能状态、默认配置、接口、部署步骤时，同步更新本文；如与旧文档冲突，优先修本文并在旧文档标注/收敛，不新增并行口径。
