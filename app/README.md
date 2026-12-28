# camwatch · 家庭监控应用

> **完整总览、功能现状与部署运维请以 [`docs/OVERVIEW_AND_DEPLOY.md`](docs/OVERVIEW_AND_DEPLOY.md) 为准**（本文仅作入口与速查）。

camwatch 是一个可自托管的家庭监控应用，按「空间 → 摄像头 → 事件规则」组织，核心是一条按业务事件动态调速的采样管道：

```
OpenCV 拉流取帧 → YOLO 关联物检测 → 确定性初筛（姿态 / 人脸） → 加密采样 + 时序窗口
                                                       → VLM 多帧判定 → 事件落库
                                                       → 证据图 / 事件片段 / 标注 / 评估 / MQTT 通知
```

- **平时低频巡检，命中后加密采样**：周期、窗口、送 VLM 帧数全部可在界面配置，保存即热更新。
- **确定性初筛**：摔倒先用 `yolov8n-pose` 姿态几何确认倒地并持续确认；陌生人先与家人库人脸比对（需可选安装 insightface/onnxruntime），避免"有人就调 VLM"。
- **本地优先**：VLM 走 OpenAI 兼容接口（推荐本地 Ollama `qwen2.5vl:7b`）；可启用预触发小图、ROI 裁剪、跨帧身份跟踪（默认关）、C1 运动触发（默认开）、C2 候选先行（默认关）、C3 全局 VLM 队列（默认开）。
- **事件闭环**：事件检索/分页/CSV 导出、人工标注与批量标注、证据图、事件片段录像（ffmpeg，默认开）、通知策略（静默时段/去重/摘要）与 MQTT 发布、评估与漏报汇总、系统健康告警接口。
- **11 个管理页面**：运行状态、综合监控看板（最多 9 路）、空间管理、摄像头（含 ONVIF 发现与实时预览）、宠物（跨摄像头丢失/回家状态机）、区域（空间级 ROI 与规则状态持久化）、传感器（水浸/门窗外部输入与状态）、事件规则、事件记录、评估与漏报、家人库。

## 当前功能边界（速览）

| 范围 | 状态 |
|---|---|
| 空间/摄像头/规则 CRUD、热更新、测试流、ONVIF 发现、实时预览（快照/HLS）、看板 | 已实现 |
| 动态采样、预取小图、ROI、姿态初筛、人脸初筛、VLM 队列/重试/降级、故障重连 | 已实现（人脸/姿态/降级等按开关与依赖启用） |
| 事件落库、证据图、片段录像、标注、检索/导出、评估与漏报、健康告警接口 | 已实现 |
| MQTT 通知、静默/去重/摘要 | 已实现（默认关，需 broker） |
| 跨帧身份跟踪 | 已实现（默认关，可逐路覆盖） |
| 宠物丢失跨摄像头状态机（按空间+物种，`pet_lost`/`pet_returned`） | 已实现（可选 `PetRepository` 仓储能力；个体 re-ID 为 `camwatch.pet_reid` 插件扩展点，内置物种级） |
| 窗户/漏水空间级 ROI、规则状态持久化 | 已实现（区域多边形按摄像头+规则绑定裁剪、schedule 状态跨重启延续） |
| 水浸/门窗传感器 HTTP/MQTT 输入与 VLM 融合 | 已实现（可选 `SensorRepository` 仓储能力；`POST /api/sensors/events` 或 MQTT 订阅，active 强制复核/覆盖未命中、冲突标注；默认融合开、MQTT 订阅默认关） |
| 其它传感器协议直连 | 未实现（可经 Zigbee/Z-Wave/HA 转 MQTT 发布到 `<topic_prefix>/<space_id>/<sensor_id>`） |
| Home Assistant 原生集成 | 已实现（可选，默认关：MQTT Discovery 暴露传感器 `binary_sensor` 与事件 `event` 实体并支持 `POST /api/ha/discovery/refresh`；内置 `notifier.ha` 调用 HA REST 服务通知；不提供 HACS custom component） |
| 多品牌摄像头云台控制 | 已实现：`camwatch.camera_control` 扩展点并发加载各品牌/型号控制插件，按摄像头分别匹配；实时监控弹窗按驱动能力渲染方向键/停止/预置点/归位；包内默认实现 `camwatch/camera_control/dh_camera_control.py`（DH-E6A-5M Pro ONVIF PTZ，作为大华品牌默认控制方式） |
| 7×24 连续录像、多用户/角色/HTTPS/CSRF、凭据加密、人脸活体 | 未内置 / 未实现（连续录像可另开 MediaMTX 录像） |

完整状态表见 [docs/OVERVIEW_AND_DEPLOY.md §2](docs/OVERVIEW_AND_DEPLOY.md)。

## 安全边界（使用前必读）

- 默认只监听 `127.0.0.1`（`CAMWATCH_HOST`）；需要局域网访问时显式改监听地址，建议置于反向代理 + HTTPS 之后。
- **登录鉴权（方案 A，默认开启）**：独立登录页 `/login`（未登录访问首页自动跳转）；首次启动自动创建管理员 `admin / admin`，首次登录强制修改密码；浏览器走 HttpOnly + SameSite=Lax 会话 Cookie，写请求校验 CSRF 令牌。
- **服务令牌**：`CAMWATCH_API_TOKEN` 非空时，curl / `scripts/sync_rules.py` / 容器健康检查可带 `Authorization: Bearer <token>`（兼容 `X-API-Key`），免 CSRF、不受用户改密影响。
- **忘记密码**：在 `app/` 下运行 `.venv/bin/python scripts/reset_admin_password.py` 可把管理员重置回 `admin/admin`（恢复首次登录强制改密、解除失败锁定、吊销全部旧会话），无需停服务。
- 应用仍**无多用户/角色体系、无 HTTPS**；RTSP / VLM / MQTT 凭据以明文保存在 `.env` 中。MediaMTX 的 HLS(8888)/RTSP(8554) 默认匿名可读，对外暴露前请按 `docs/MEDIAMTX_GUIDE.md` 收紧。
- **仅适合本机或可信内网使用**，请勿直接暴露到公网。

## 快速开始

### 演示模式（无需摄像头与模型）

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate   # 需 Python 3.11/3.12，勿用系统默认 3.13
pip install -e .                                      # 核心依赖，演示模式无需 YOLO/torch
cp .env.example .env
CAMWATCH_STUB=1 python -m camwatch.cli
```

打开 http://127.0.0.1:8080 。合成视频源 + Stub 组件会自动跑通整条链路。

### 真实模式（本地 Python）

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate   # 需 Python 3.11/3.12，勿用系统默认 3.13
pip install -r requirements.txt          # 一条命令装齐：YOLO/torch、人脸比对、HEIC 解码与开发测试工具
ollama pull qwen2.5vl:7b                 # 或任意 OpenAI 兼容 VLM
python -m camwatch.cli --check           # 依赖 / 权重 / 人脸组件 / VLM 可达性 / failover 链与五组插件扩展点自检（加 --deep 构造组件并校验形状/签名）
python -m camwatch.cli --port 8080       # 默认只监听 127.0.0.1
```

`requirements.txt` 已包含 `insightface==0.7.3`、`onnxruntime==1.20.1`、`pillow-heif==1.9.0` 与 `pytest` / `ruff` / `mypy`，无需再单独安装；`buffalo_l` 模型许可限制见 [NOTICE](NOTICE) 第 3 节。仅需核心运行时（演示/插件宿主）时用 `pip install -e .`，此时人脸组件显式判为不可用并退回纯 VLM。

最小 `.env` 与摄像头/模型准备见 [docs/OVERVIEW_AND_DEPLOY.md §6、§9](docs/OVERVIEW_AND_DEPLOY.md)。

### 以可安装包方式运行（二次开发 / 扩展组件）

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate   # 需 Python 3.11/3.12，勿用系统默认 3.13
pip install -e .                       # 核心依赖，演示模式开箱即用
pip install -e ".[vision,notify]"      # 真实模式：YOLO + ByteTrack 跟踪 + MQTT
pip install -e ".[face]"               # 可选：人脸比对（insightface / onnxruntime）
camwatch --check                       # 与 python -m camwatch.cli --check 等价
camwatch
```

`pyproject.toml` 以兼容范围（`>=x,<y`）声明依赖而不精确钉版，便于与第三方插件共享依赖环境；可复现的精确版本由带 hash 的锁文件保证：`requirements-runtime.lock`（核心运行时，不含重依赖）与 `requirements-dev.lock`（核心 + pytest/ruff/mypy，CI 使用），二者由 `scripts/update_locks.sh` 生成并固定解析结果（`--check` 校验漂移）。`requirements.txt` 是现场与 Docker 的全量依赖清单（含 ultralytics/torch、insightface/onnxruntime、pillow-heif 与 dev 测试工具，版本与两份锁一致），`pip install -r requirements.txt` 一条命令装齐。十类组件（detector/vlm/pose/face/notifier/face_gate/notify_policy + 1.2 新增的 stream/tracker/clip_encoder）可按 `CAMWATCH_<KIND>_IMPL` 经 `camwatch/registry.py` 与 `camwatch.plugins` 公开契约扩展（指南见 [docs/PLUGIN_DEVELOPMENT.md](docs/PLUGIN_DEVELOPMENT.md)），其中 `face_gate` 为人脸门控判定策略（默认 `three_band`）、`notify_policy` 为通知策略（默认 `default`：静默/去重/摘要），`notifier` 另支持多通道广播 `CAMWATCH_NOTIFIER_IMPLS`（内置通道 `mqtt` 与新增 `ha`）；契约 1.5 新增 `CAMWATCH_DETECTOR_IMPLS`/`CAMWATCH_VLM_IMPLS` 多实现 failover、运行期 `ComponentGuard` 返回值校验与熔断、`CAMWATCH_PLUGIN_ALLOWLIST` 插件白名单（统一过滤 `camwatch.components` / `camwatch.events` / `camwatch.pet_reid` / `camwatch.routes` / `camwatch.camera_control`）、`Camera.component_overrides` 按摄像头覆盖，以及 `POST /api/admin/components/reload` 组件热重载；第三方插件路由通过 `camwatch.routes` entry_points 挂到 `/api/plugins/<name>`（可带前端面板），事件落库后可从 `camwatch.events` entry_points 订阅（`<event>.<name>`，契约 1.4，`/api/health` 的 `plugins.event_subscribers` / `event_errors` 可观测，`camwatch --check` 预检），宠物个体 re-ID 可注册 `camwatch.pet_reid` entry_points（`CAMWATCH_PET_REID_IMPL=<name>`，默认物种级），多品牌云台控制驱动可注册 `camwatch.camera_control` entry_points（全部并发加载、按品牌/型号分别匹配，实时监控弹窗渲染控制条；包内默认实现见 `camwatch/camera_control/dh_camera_control.py`），主仓内新路由域放入 `camwatch/api/routes/` 即自动发现。

### 一键部署（Docker Compose：应用 + MediaMTX + Ollama + 可选 MQTT）

```bash
cd app
cp deploy/.env.deploy.example .env
docker compose -f deploy/docker-compose.yml --env-file .env up -d --build
```

详见 [docs/OVERVIEW_AND_DEPLOY.md §7](docs/OVERVIEW_AND_DEPLOY.md) 与 [`deploy/README.md`](deploy/README.md)。

### 预置规则（代码初始默认值，来源 `camwatch/rule_specs.py`）

| 规则 ID | 名称 | 触发 | 关联物 | 巡检 / 加密 / 窗口 | VLM 帧 | 冷却 | 级别 | 初筛 |
|---|---|---|---|---|---:|---:|---|---|
| `fall` | 摔倒 | object | person | 5s / 0.25s / 4s | 8 | 30s | critical | 姿态 0.6 / 确认 2s |
| `stranger` | 陌生人 | object | person | 3s / 0.5s / 3s | 6 | 60s | high | 人脸 0.45，`face_authoritative=false`（可在规则/摄像头覆盖） |
| `pet_appear` | 宠物出现 | object | cat,dog | 5s / 0.5s / 3s | 6 | 60s | medium | — |
| `window_open` | 窗户未关 | schedule | 无 | 120s 快照 | 1 | 300s | medium | — |
| `water_leak` | 漏水 | schedule | 无 | 180s 快照 | 1 | 600s | critical | — |

## 目录结构

```
app/
├── README.md                本入口
├── pyproject.toml           可安装包定义与可选依赖组（core/vision/face/notify/dev）
├── requirements.txt         全量依赖清单（运行时 + 人脸比对 + HEIC + 开发测试工具）
├── requirements-runtime.lock 核心运行时依赖锁（带 hash，跨平台 universal）
├── requirements-dev.lock    核心 + 开发/测试/CI 依赖锁（带 hash，跨平台 universal）
├── .env.example             全量配置模板（含注释）
├── mediamtx.yml             MediaMTX 示例配置（RTSP + HLS）
├── docs/                    统一总览与部署（OVERVIEW_AND_DEPLOY.md）及专题文档
├── deploy/                  Dockerfile / Compose / 部署环境变量模板
├── scripts/                 一键启动/停止、推流、探针、规则同步、人脸标定
├── tests/                   pytest 测试（stub/合成流/临时目录，无需真实硬件；--live 除外）
├── ../examples/             官方插件示例包（camwatch-plugin-demo，真装冒烟）
└── camwatch/
    ├── config.py + config_parts/   配置聚合与分片
    ├── models.py / db.py / rule_specs.py   领域模型、db.py 持久层顶层导入面、规则单一来源
    ├── storage/               分域存储协议（protocols.py，含可选能力协议 PetRepository / ZoneRepository / SensorRepository）+ SQLite 实现（sqlite/ 按域 mixin）
    ├── streaming/ vision/ pipeline/        拉流、检测/姿态/人脸/ROI/VLM 队列/跟踪、采样管道
    │                                          （vision/vlm/ 与 vision/face/ 为按职责划分的子包，统一导出契约符号与 logger）
    ├── recording/             事件录像子包（manager.py 生命周期与清理 / encoder.py ffmpeg / handle.py 句柄与路径）
    ├── notify.py / notify_policy.py / health.py / evaluation.py / discovery.py / logrotate.py
    ├── plugins/               公开插件契约（组件协议、配置命名空间、结构/人脸/通知策略）
    ├── registry.py            组件注册点与契约版本协商（CONTRACT_VERSION 1.5）与插件白名单
    ├── validation.py / guards.py / failover.py   结构化校验、运行期守卫/熔断、多实现 failover
    ├── reload.py / overrides.py                   组件热重载与按摄像头覆盖校验
    ├── events.py              进程内事件总线（D2，sync/queue、统计）与事件订阅扩展点（camwatch.events，1.4）
    ├── pets.py                宠物跨摄像头状态机（空间+物种、pet_lost/pet_returned、可选仓储降级）与 re-ID 扩展点（camwatch.pet_reid）
    ├── zones.py               空间级区域 ROI（多边形裁剪/绑定刷新）与 schedule 规则状态持久化
    ├── sensors.py             外部传感器输入与 VLM 规则融合（SensorFusionService / ZoneEvaluator / fuse_verdict）
    ├── sensor_mqtt.py         传感器 MQTT 订阅器与主题解析（默认关）
    ├── ha.py                  Home Assistant 原生集成（MQTT Discovery 发布/清理 + HA REST 服务通知 notifier.ha）
    ├── api/                    FastAPI 入口（main.py）、状态（state.py）、装配（bootstrap.py）、路由（routes/）与插件路由
    ├── web/                    单页界面（index.html + static/modules/*.js + hls.min.js）
    └── cli.py                  启动器与 --check
```

## 自测

```bash
cd app
# 开发/测试依赖（带 hash）；仅用于干净的测试/CI 环境，现场运行 venv 直接用 requirements.txt 装齐
.venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy camwatch
bash scripts/check_js.sh   # 前端 ES module 语法校验（需要 node；vendor 跳过）
.venv/bin/python -m pytest -q --cov --cov-report=term-missing   # 覆盖率：当前基线 90.9%（线程时序小幅抖动），CI 门禁 --cov-fail-under=89
# 当前基线（2026-12-25）：607 collected, 606 passed, 1 skipped（需要真实 MQTT broker 的 --live 用例；examples 示例插件已真装；本机无 node 时前端语法用例会额外跳过）
# mypy 覆盖全部 125 个生产文件（pipeline/vision/streaming/api/routes 均纳入，仅排除 tests）

# 有本机 MQTT broker 时手动补跑 --live 回环（默认 127.0.0.1:60102，可用 CAMWATCH_MQTT_HOST/PORT 覆盖）
.venv/bin/python tests/test_mqtt_notify.py --live
```

## 相关文档

- **[docs/OVERVIEW_AND_DEPLOY.md](docs/OVERVIEW_AND_DEPLOY.md)** — 统一项目总览、功能状态、部署/配置/运维/安全与验收（现行口径）
- [docs/PLUGIN_DEVELOPMENT.md](docs/PLUGIN_DEVELOPMENT.md) — 插件开发指南：公开契约、十类组件扩展点、REST 路由面板、事件订阅（camwatch.events）、生命周期与许可
- [docs/USER_GUIDE.md](docs/USER_GUIDE.md) — 使用手册：界面、规则参数、完整配置、REST API、排查
- [docs/TRACK_ENABLED_GUIDE.md](docs/TRACK_ENABLED_GUIDE.md) — 跨帧身份跟踪开关说明
- [docs/MEDIAMTX_GUIDE.md](docs/MEDIAMTX_GUIDE.md) — MediaMTX 推流/拉流/认证/录像指南
- [docs/USAGE.md](docs/USAGE.md) — 本机操作速查：启停脚本、本地视频推流、emqx 告警订阅
- [deploy/README.md](deploy/README.md) — Docker Compose 部署速查
- 许可证与第三方声明：[../LICENSE](../LICENSE)（AGPL-3.0-only）、[../NOTICE](../NOTICE)（含 Ultralytics / hls.js / insightface 模型限制）

> 真实模式部署步骤见 `docs/REAL_MODE_SETUP.md`；与代码冲突时以 `docs/OVERVIEW_AND_DEPLOY.md` 和代码为准。
