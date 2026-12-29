# camwatch 使用文档

> 适用版本：camwatch 0.2.0（单一来源见 `camwatch/__init__.py` 的 `__version__`，`FastAPI` 与 `/api/system` 均引用它）。
> 本文按**项目代码**与现有文档整理，配置项、规则字段、预置规则参数、API 路径均与代码一致。
> 若与早期文档中的示例值冲突，以本文（及 `camwatch/config.py`、`camwatch/db.py`、`camwatch/rule_specs.py`）为准；
> 项目总览、功能状态与部署以 [`OVERVIEW_AND_DEPLOY.md`](OVERVIEW_AND_DEPLOY.md) 为准。

---

## 目录

1. [产品简介](#1-产品简介)
2. [核心工作原理](#2-核心工作原理)
3. [快速开始](#3-快速开始)
4. [安装与部署](#4-安装与部署)
   - [4.6 二次开发：可安装包与组件扩展](#46-二次开发可安装包与组件扩展)
5. [管理界面使用](#5-管理界面使用)
6. [事件规则与采样参数](#6-事件规则与采样参数)
7. [家人库（陌生人判定）](#7-家人库陌生人判定)
8. [完整配置项参考](#8-完整配置项参考)
9. [REST API 参考](#9-rest-api-参考)
10. [自测与验收](#10-自测与验收)
11. [常见问题排查](#11-常见问题排查)
12. [安全与隐私](#12-安全与隐私)
13. [相关文档索引](#13-相关文档索引)

---

## 1. 产品简介

camwatch 是一个**可自托管的家庭监控应用**。它按"空间 → 摄像头 → 事件规则"组织，通过一条可动态调度的采样管道完成：

```
OpenCV 取帧 → YOLO 关联物初筛 → （姿态/人脸确定性初筛）→ 加密采样 + 时序窗口 → VLM 判定 → 事件落库 + 证据图
```

**支持的事件**（预置 5 类，均可改参数或新建）：摔倒、陌生人、宠物出现、窗户未关、漏水/地面积水。

**主要特性**：

- 两阶段动态采样：平时低频巡检（如 5s/帧），命中关联物后切到高频（如 0.25s/帧），周期全部可配置。
- 确定性初筛：摔倒先用姿态几何确认"确实倒地"，陌生人先用人脸库确认"不是家人"，再决定是否调用 VLM，显著降低误报与调用量。
- 预触发小图缓存 + ROI 裁剪：让 VLM 能看到"从站到倒"的完整过程，远处小人也能检测。
- 本地优先：VLM 可指向本地 Ollama，数据不出户。
- SQLite 单机持久化，热更新配置，无需改代码。
- 演示模式：无需摄像头和模型即可跑通整条链路。

**端口约定**：

| 服务 | 默认端口 | 说明 |
|---|---|---|
| camwatch Web/API | 8080 | 管理页面 + REST 接口 |
| MediaMTX RTSP | 8554 | 推流/拉流（可选） |
| MediaMTX API | 9997 | 仅本机排错用 |
| Ollama | 11434 | 本地 VLM |

---

## 2. 核心工作原理

### 2.1 采样管道

每个启用的摄像头对应一条独立管道（worker），状态机共 7 种：

| 状态 | 含义 |
|---|---|
| `stopped` | 已停止 |
| `connecting` | 正在连接视频流 |
| `idle` | 巡检中（按 `idle_interval_s` 取帧） |
| `triggered` | 命中关联物，加密采样中（按 `active_interval_s`） |
| `vlm` | 正在请求 VLM 判定 |
| `cooldown` | 命中后的冷却，防止重复告警（VLM 失败短重试；未命中可按 `CAMWATCH_VLM_MISS_BACKOFF_S` 短退避，人脸不确定带仲裁未命中至少冷却 `cooldown_s`） |
| `error` | 出错（详见运行状态页的错误信息） |

流程如下：

```mermaid
flowchart LR
    C[摄像头/编码器] -->|RTSP 推流| M[MediaMTX :8554]
    N[摄像头/NVR RTSP] -->|直接拉流| CV[OpenCV VideoStream]
    M -->|RTSP 拉流| CV
    CV --> R[共享帧缓冲 FrameRing]
    R --> Y[YOLO 关联物检测]
    Y -->|未命中| W[按 idle 周期继续巡检]
    W --> R
    Y -->|命中 person/cat/dog| G{确定性初筛}
    G -->|摔倒:姿态未倒地<br/>陌生人:是家人| W
    G -->|确认放行| A[切换 active 周期]
    A --> T[累积 预触发小图 + 触发后全尺寸帧]
    T --> V[VLM 多帧 JSON 判定]
    V --> I[事件落库 + 证据图]
    I --> CB[on_incident 回调（可扩展通知）]
```

### 2.2 两种触发模式

| 模式 | 说明 | 典型规则 |
|---|---|---|
| `object` | YOLO 命中 `trigger_classes` 中的关联物后才加密采样并送 VLM | 摔倒、陌生人、宠物出现 |
| `schedule` | 无关联物，按 `idle_interval_s` 定时快照送 VLM；只有开/关状态翻转才产生事件，不会重复告警 | 窗户未关、漏水 |

### 2.3 关键约定

- **一次推理，多规则共享**：一个摄像头的一帧只做一次 YOLO 推理，所有规则共享结果；各规则按自己的周期决定是否"消费"该帧，因此多规则叠加不会重复推理。
- **配置即热更新**：新增/修改/删除空间、摄像头、规则后，系统自动同步运行中的管道；修改摄像头或规则时对应 worker 会重建。也可手动点"同步管道配置"。
- **相对路径基于工作目录**：`data/camwatch.db`、`data/evidence`、`data/known_faces` 等相对路径都相对于**启动命令时的工作目录**，建议始终在 `app/` 下启动，否则会生成另一份数据库。
- **`.env` 只在同名环境变量未设置时生效**：若终端已 `export CAMWATCH_PORT=...`，会覆盖 `.env`。排查用 `env | grep CAMWATCH`。

---

## 3. 快速开始

### 3.1 演示模式（约 5 分钟，无需摄像头与模型）

用于先熟悉界面与链路。使用合成视频源 + stub 检测器/VLM，自动跑通"巡检 → 命中 → 加密采样 → VLM → 落库"。

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate   # 需 Python 3.11/3.12，勿用 3.13
pip install -r requirements.txt
cp .env.example .env
CAMWATCH_STUB=1 python -m camwatch.cli
```

打开 http://localhost:8080 。等待十几秒，即可在「运行状态」看到采样帧数、YOLO 命中、VLM 调用增长，在「事件记录」看到事件。

> 演示模式下界面右上角显示"演示模式 (stub)"，测试流会跳过真实拉流。

### 3.2 真实模式三步概览

1. **打通视频流**：摄像头直连 RTSP（方式 A），或用 MediaMTX 接收推流（方式 B）。
2. **准备模型**：YOLO 权重 + VLM 服务（推荐本地 Ollama）+（可选）姿态/人脸组件。
3. **界面初始化**：建空间 → 建摄像头（测试流）→ 调整规则 → 看运行状态与事件记录。

详细步骤见 [第 4 节](#4-安装与部署)。

---

## 4. 安装与部署

### 4.1 环境与依赖

- 常开的 macOS / Linux 主机，Python **3.11 或 3.12**（`pyproject.toml` 约束 `>=3.11,<3.13`；numpy 2.x 在 3.11/3.12 均有预编译 wheel，3.13 下 `ultralytics` / `torch` / `insightface` 等重依赖未验证，勿用系统默认 3.13）；建议 16 GB 内存（本地 7B 视觉模型较吃内存）。
- 摄像头与主机网络可达，优先 H.264 编码。
- 依赖固定在 `requirements.txt`（`pyproject.toml` 以兼容范围 `>=x,<y` 声明核心与 `vision` / `face` / `notify` / `dev` 分组，便于与第三方插件共享环境；精确版本由带 hash 的跨平台锁 `requirements-runtime.lock` / `requirements-dev.lock` 固定）：

| 包 | 版本 | 用途 |
|---|---|---|
| fastapi | 0.115.14 | 管理 REST API + 静态页面 |
| uvicorn[standard] | 0.34.3 | ASGI 服务器 |
| pydantic | 2.14.4 | 配置与领域模型校验 |
| opencv-python-headless | 4.14.0.94 | 拉流、取帧、JPEG 编码 |
| numpy | 2.5.5 | 帧数组运算（Python 3.11 由锁文件解析为 2.4.6） |
| ultralytics | 8.4.264 | YOLO 检测（额外安装 torch/torchvision；8.3.70 限制 `numpy<=2.1.1`） |
| httpx | 0.28.1 | 调 OpenAI 兼容 VLM |

可选：`insightface==0.7.3` + `onnxruntime==1.20.1`（陌生人家人库比对）。其传递依赖（scipy / tifffile / ml_dtypes / contourpy）要求 `numpy>=2.1`，因此核心依赖统一锁定 numpy 2.x；2026-12-28 由 numpy 1.26.4 迁至 2.x、ultralytics 由 8.3.70 迁至 8.4.264，消除与可选 face 依赖链的冲突。

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
python -c "import cv2, fastapi, pydantic, ultralytics, httpx; print('deps ok')"
```

> 有 NVIDIA GPU 时，先按 PyTorch 官方指引装好 CUDA 版 torch/torchvision，再执行 pip install，避免被覆盖为 CPU 版。Apple Silicon 目前用 `CAMWATCH_YOLO_DEVICE=cpu`。
> 仅跑测试/CI 可改用 `pip install --require-hashes -r requirements-dev.lock`（轻量依赖，含 ruff / mypy 静态检查，不含 torch / ultralytics / insightface）；核心运行时可用 `pip install --require-hashes -r requirements-runtime.lock`。带 `--require-hashes` 的锁安装仅用于干净的测试/CI 环境，不要在已装可选重依赖（insightface / ultralytics / torch）的真实运行 venv 上直接执行，以免锁版本覆盖现场依赖；二次开发与扩展组件见 [4.6](#46-二次开发可安装包与组件扩展)。

### 4.2 配置 `.env`

在 `app/` 下编辑 `.env`。真实模式推荐值（**注意不要设置 `CAMWATCH_STUB=1`**）：

```ini
CAMWATCH_DB=data/camwatch.db
CAMWATCH_EVIDENCE_DIR=data/evidence
CAMWATCH_MEDIA_RTSP_BASE=rtsp://127.0.0.1:8554

CAMWATCH_YOLO_MODEL=yolov8n.pt
CAMWATCH_YOLO_CONF=0.35
CAMWATCH_YOLO_IOU=0.45
CAMWATCH_YOLO_DEVICE=cpu

CAMWATCH_POSE_ENABLED=1
CAMWATCH_POSE_MODEL=yolov8n-pose.pt
CAMWATCH_POSE_CONF=0.35
CAMWATCH_POSE_FALL_THRESHOLD=0.6

CAMWATCH_FACE_ENABLED=1
CAMWATCH_FACE_DIR=data/known_faces
CAMWATCH_FACE_THRESHOLD=0.45
CAMWATCH_FACE_MODEL=buffalo_l
CAMWATCH_FACE_MIN_PX=48

CAMWATCH_VLM_BASE_URL=http://127.0.0.1:11434/v1
CAMWATCH_VLM_API_KEY=ollama
CAMWATCH_VLM_MODEL=qwen2.5vl:7b
CAMWATCH_VLM_TIMEOUT=180
CAMWATCH_VLM_CONTEXT_TOKENS=8192
CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS=512
CAMWATCH_VLM_TOKENS_PER_IMAGE=2000
CAMWATCH_VLM_PROMPT_TOKENS=800
CAMWATCH_VLM_MISS_BACKOFF_S=20

CAMWATCH_FRAME_WIDTH=640
CAMWATCH_JPEG_QUALITY=80
CAMWATCH_RING_MAX_FRAMES=300

CAMWATCH_HOST=127.0.0.1
CAMWATCH_PORT=8080
CAMWATCH_AUTO_START=1
CAMWATCH_LOG_LEVEL=INFO
```

全部配置项及默认值见 [第 8 节](#8-完整配置项参考)。

### 4.3 视频源接入（二选一）

camwatch 本身**不是媒体服务器，不接收 RTSP 推流**，始终通过 OpenCV 拉流。两种方式最终都体现为一个 `pull_url`。

**方式 A：直接拉摄像头 / NVR 的 RTSP（推荐先跑通）**

摄像头管理页 `source_type=direct`，`pull_url` 填其 RTSP 地址。先用 ffprobe 验证：

```bash
ffprobe -v error -rtsp_transport tcp \
  -i "rtsp://账号:密码@摄像头IP:554/码流路径" \
  -show_entries stream=codec_name,width,height -of default=nw=1
```

常见格式（以设备手册为准）：

```text
# 海康  主码流 /Streaming/Channels/101，子码流 /Streaming/Channels/102
# 大华  /cam/realmonitor?channel=1&subtype=1
# Reolink  /h264Preview_01_main
```

密码中的 `@`、`#`、`:`、`/` 需 URL 编码（如 `@` → `%40`）。建议先用低分辨率子码流。

**方式 B：MediaMTX 接收推流**

摄像头只支持主动推流、或要统一接入多路时使用。启动 MediaMTX：

```bash
cp mediamtx.yml /你的路径/mediamtx/mediamtx.yml
cd /你的路径/mediamtx && ./mediamtx mediamtx.yml
nc -vz 127.0.0.1 8554
```

摄像头推流到 `rtsp://<MediaMTX主机>:8554/<路径>`（如 `cam_front_door`）。camwatch 侧 `source_type=mediamtx`，`ingest_path=cam_front_door`，`pull_url` 留空，程序自动拼接（拼接逻辑：仅当 `source_type=mediamtx` 且 `pull_url` 为空时才用 `ingest_path`，填了完整 `pull_url` 则以它为准）。

没有摄像头时可用 ffmpeg 推一路测试视频：

```bash
ffmpeg -re -stream_loop -1 -i test.mp4 -c copy -f rtsp -rtsp_transport tcp \
  rtsp://127.0.0.1:8554/cam_front_door
```

来源类型共 4 种：`direct`（摄像头自带 RTSP）、`mediamtx`（推流中转）、`file`（本地视频）、`device`（`/dev/videoN`）。

### 4.4 准备模型

**YOLO 权重**（首次运行自动下载到 `app/`）：

```bash
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt'); print('yolo ok')"
```

**姿态权重**（摔倒初筛，可被自动下载）：

```bash
python -c "from ultralytics import YOLO; YOLO('yolov8n-pose.pt'); print('pose ok')"
```

> 自定义 YOLO 模型的类别名必须与规则 `trigger_classes` 一致（如规则写 `person`，模型类别名也必须是 `person`）。

**VLM（推荐本地 Ollama）**：

```bash
brew install ollama      # 或到官网下载 App
ollama serve             # App 已在运行并占用 11434 时不要重复执行
ollama pull qwen2.5vl:7b
curl http://127.0.0.1:11434/v1/models   # 应返回包含 qwen2.5vl:7b 的 JSON
```

任何 OpenAI 兼容服务（vLLM、云端 API）也可，改 `CAMWATCH_VLM_BASE_URL` / `CAMWATCH_VLM_API_KEY` / `CAMWATCH_VLM_MODEL` 即可。`CAMWATCH_VLM_BASE_URL` 必须包含 `/v1`。

**人脸比对依赖**（陌生人初筛可选）：

```bash
pip install insightface==0.7.3 onnxruntime==1.20.1
```

首次识别下载 `buffalo_l` 权重约 300 MB。App Store 版 Chrome 之外、Apple Silicon 上编译 insightface 可能需要先 `pip install cmake`，装不上就先不装依赖（组件会显式判为不可用并退回纯 VLM）或 `CAMWATCH_FACE_ENABLED=0`；`/api/health` 与「家人库」页会显示回退提示。

### 4.5 启动与自检

```bash
cd app
source .venv/bin/activate
python -m camwatch.cli --check                       # 只做配置/依赖自检
python -m camwatch.cli --port 8080                    # 正式启动（默认只监听 127.0.0.1）
```

命令行参数：

| 参数 | 说明 |
|---|---|
| `--host` | 监听地址，默认取 `CAMWATCH_HOST` |
| `--port` | 监听端口，默认取 `CAMWATCH_PORT` |
| `--reload` | 代码变更自动重载（开发用） |
| `--check` | 配置/依赖/组件可用性（含 failover 链）/五组插件扩展点/姿态权重/VLM 服务可达性自检后退出 |
| `--env-file` | 指定 `.env` 路径 |

打开 http://127.0.0.1:8080 （局域网其他设备用 `http://camwatch主机IP:8080`）。停止按 `Ctrl+C`。

首次启动会创建 `data/camwatch.db`、`data/evidence/`，以及按需下载的权重文件。

### 4.6 二次开发：可安装包与组件扩展

`app/pyproject.toml` 让 camwatch 可作为标准 Python 包安装，并提供 `camwatch` 命令行入口：

```bash
cd app
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e .                       # 核心依赖，演示模式开箱即用
pip install -e ".[vision,notify]"      # 真实模式：YOLO + ByteTrack 跟踪 + MQTT
pip install -e ".[face]"               # 可选：人脸比对（insightface / onnxruntime）
pip install -e ".[dev]"                # 可选：pytest / ruff / mypy 等开发与 CI 依赖
camwatch --check                       # 与 python -m camwatch.cli --check 等价
```

`requirements.txt` 是全量依赖清单（含 ultralytics/torch、insightface/onnxruntime、pillow-heif 与 pytest / ruff / mypy，`pip install -r requirements.txt` 一条命令装齐，现场与 Docker 使用）；`requirements-runtime.lock` 与 `requirements-dev.lock` 是由 `pyproject.toml` 经 `scripts/update_locks.sh` 生成的带 hash 跨平台锁（前者仅核心运行时，后者含 `dev` 组，供本地测试与 CI `--require-hashes` 安装）；版本号统一取自 `camwatch/__init__.py` 的 `__version__`。

替换组件无需修改宿主代码：`camwatch/registry.py` 先查内置实现，再查 `importlib.metadata.entry_points(group="camwatch.components")`，注册名约定为 `<kind>.<name>`。支持 `detector` / `vlm` / `pose` / `face` / `notifier` / `face_gate` / `notify_policy` 七类算法组件（工厂签名 `(settings) -> 组件实例`）与 `stream` / `tracker` / `clip_encoder` 三类结构组件（工厂签名分别为 `(settings, camera)` 与 `(settings, path, width, height, fps)`，见 `PLUGIN_DEVELOPMENT.md` §3）。其中 `face_gate` 是人脸门控判定策略（`decide(ctx)`，默认 `three_band`），与 `face` 识别器相互独立；`notify_policy` 是通知策略（`decide(incident, policy)`，默认 `default` 实现静默/去重/摘要），与 `notifier` 发布通道正交；公开契约见 `camwatch.plugins`（开发指南见 [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md)）。第三方包声明：

```toml
[project.entry-points."camwatch.components"]
detector.acme = "acme_camwatch:build_detector"
vlm.acme = "acme_camwatch:build_vlm"
face_gate.acme = "acme_camwatch:build_face_gate"
```

再在 `.env` 设置对应的 `CAMWATCH_<KIND>_IMPL=acme`（默认实现见 [8. 完整配置项参考](#8-完整配置项参考)）。装配失败会记入 `component_errors`：关键组件（detector/vlm/notifier/face_gate/notify_policy）退回默认实现，可选初筛（pose/face）置 None 退回 P0 行为；演示模式（`CAMWATCH_STUB=1`）固定使用 Stub 视觉组件。验收用例见 `tests/test_registry.py`、`tests/test_gate_policy.py`、`tests/test_structure_plugins.py`。

事件订阅、通知多通道与契约 1.5 运维能力：

- **事件订阅**：第三方包通过 `camwatch.events` entry_points 注册 `<event>.<name>` 处理器（入口值指向可调用对象，如 `incident.acme = "acme_camwatch.events:on_incident"`）。事件落库后经进程内 `EventBus` 派发：宿主通知策略优先级 100 先裁决，第三方默认 0 随后执行（`camwatch_priority` 可调）；`camwatch_contract` 可写在模块或 handler 上。加载失败/契约不兼容记入 `/api/health` 的 `plugins.event_errors`，已订阅清单见 `plugins.event_subscribers`；`camwatch --check` 输出「事件订阅（camwatch.events）」段落。详见 [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md) §6。
- **通知器多通道广播**：`CAMWATCH_NOTIFIER_IMPLS=mqtt,acme`（逗号分隔有序列表，与 `CAMWATCH_NOTIFIER_IMPL` 互斥）；先经通知策略裁决一次，再 fan-out 到各通道，失败通道跳过不影响其它通道。内置通道除 `mqtt` 外新增 `ha`（Home Assistant REST 服务通知，见 §5.10）。
- **多实现 failover（detector / vlm）**：`CAMWATCH_DETECTOR_IMPLS` / `CAMWATCH_VLM_IMPLS`（逗号分隔有序链，与对应 `*_IMPL` 互斥）；主实现异常、返回值违约或熔断时自动切换下一个，全部失败退回默认实现；`/api/health` 的 `components.guards` 显示当前活跃与切换次数。
- **组件守卫与白名单**：组件调用受 `ComponentGuard` 保护，连续失败熔断并按安全默认值降级（`CAMWATCH_COMPONENT_GUARD_THRESHOLD/COOLDOWN_S/CLOSE_TIMEOUT_S`）；`CAMWATCH_PLUGIN_ALLOWLIST` 可只放行指定第三方入口（逗号分隔入口名或前缀，`*` 全放行），统一作用于 `camwatch.components` / `camwatch.events` / `camwatch.pet_reid` / `camwatch.routes` / `camwatch.camera_control`。
- **按摄像头覆盖**：摄像头 JSON 的 `component_overrides: {kind: impl}` 可对 `stream` / `tracker` / `clip_encoder` / `pose` / `face` / `face_gate` 按路指定实现（未知 kind 或未安装实现保存时返回 400），无需重启即随管道重建生效。
- **热重载已装配组件**：`POST /api/admin/components/reload`，请求体 `{"impls": {"detector": "acme"}, "kinds": ["detector"]}`（值可为字符串或列表）；支持 `detector` / `vlm` / `pose` / `face` / `face_gate` / `notify_policy` / `notifier`。全部目标预校验并构造成功才切换，视觉组件变化会重建 worker（保留未到期冷却），旧实例被关闭；热重载期间与按路覆盖/摄像头配置变更共用同一把互斥锁串行执行；任一目标失败返回 400 且旧组件不变。
- **事件总线队列模式**：`CAMWATCH_EVENT_BUS_MODE=sync`（默认）或 `queue`（有界队列 + 后台线程，`CAMWATCH_EVENT_BUS_MAX_QUEUE`、`CAMWATCH_EVENT_HANDLER_WARN_S`）；`/api/health` 的 `event_bus` 可观察丢弃数与处理器耗时/错误。
- **存储后端**：`CAMWATCH_STORAGE_BACKEND`（当前内置仅 `sqlite`，未知值启动/`--check` 显式报错）；代码/测试可经 `build_state(settings, db=...)` / `create_app(settings, db=...)` 注入自定义 `Storage` 实现（同样经 `Storage` 协议校验）。

---

## 5. 管理界面使用

界面左侧共 11 个页面（运行状态、综合监控看板、空间管理、摄像头、宠物、区域、传感器、事件规则、事件记录、评估与漏报、家人库），本节重点说明配置与日常操作相关的页面；右上角显示运行模式标签（"真实模式" / "演示模式 (stub)"）与"刷新"按钮。运行状态每 2 秒自动刷新，事件记录每 5 秒自动刷新。

### 5.1 运行状态

每条管道一行，每 2 秒刷新，列包括：

| 列 | 说明 |
|---|---|
| 摄像头 | 名称 |
| 状态 | 巡检中 / 加密采样 / VLM 判定 / 冷却 / 连接中 / 已停止 / 错误 |
| 当前规则 / 消息 | 当前活跃规则；`message` 常写"未检出人脸""家人库为空""姿态未倒地"等跳过原因，排错优先看这里。下方逐规则显示状态；冷却中按 `cooldown_until_wall` 每秒实时倒计时，并显示"重置"按钮 |
| 采样 | `samples_total`，持续增长的采样帧数 |
| 预取 | `prefetch_frames`，P1-3 后台小图帧数（不含 YOLO 采样帧） |
| YOLO 命中 | `yolo_hits` |
| VLM | `vlm_calls` |
| 事件 | `incidents` |
| 候选数 / 复核完成数 / 复核误报数 | C2：`candidates_sent`（候选数）/ `reviews_done`（复核完成数）/ `false_positives`（复核误报数），未启用 C2 时恒为 0 |
| VLM 重试 | 块①：`vlm_retries`（瞬态重试次数）/ `vlm_hard_failures`（确定性失败或重试耗尽） |
| VLM 队列 | 块② C3：`/api/health` 的 `vlm_queue`（`queued/inflight/max_inflight/submitted/dropped/displaced/completed`） |

每行还有"启动""停止"按钮；某条规则冷却中时，该规则行末尾显示"重置"，点击立即清掉这条规则的冷却并恢复巡检（不影响其他规则）。若改了配置但状态没更新，可点右上角"刷新"或手动同步管道（见 [API](#9-rest-api-参考)）。

### 5.2 空间管理

按家庭物理区域划分，摄像头绑定到空间。新增时填"名称"（如客厅大门、楼梯、走廊、卧室1、卧室2、卫生间）和可选"说明"。列表显示名称、说明、绑定的摄像头数、创建时间，可删除；空间下仍有关联摄像头、宠物档案或区域时删除会返回 400，需先移除或改绑。

### 5.3 摄像头

新增摄像头字段：

| 字段 | 说明 |
|---|---|
| 名称 | 如"客厅-北" |
| 所属空间 | 从已建空间选择 |
| 来源类型 | `direct` / `mediamtx` / `file` / `device` |
| 拉流地址 pull_url | `direct` 填完整 RTSP；`mediamtx` 可留空由 `ingest_path` 拼接 |
| 推流路径 ingest_path | `mediamtx` 用，如 `cam_front_door` |
| 启用的事件规则 | 勾选该摄像头要启用的规则（新摄像头默认勾选预置的 5 类） |

列表中每行有"测试流""启用/停用""删除"。"测试流"会返回"连接正常 宽×高 @fps"或失败原因。**保存后管道自动热更新**。列表的"绑定规则"列每条事件规则固定占一行（不因冷却状态重置或文本伸缩而换行错位），规则多时纵向展开。

### 5.4 事件规则

列表显示每条规则的名称、ID、级别、触发方式、关联物、巡检/加密周期、窗口、送 VLM 帧数、P1 初筛标记（姿态/人脸）、置信阈值，以及"编辑""删除"按钮；底部"+ 新建规则"。

点"编辑"/"新建"弹出表单，可编辑字段（与 `RULE_FIELDS` 一致）见 [6.2](#62-两阶段采样参数)、[6.3](#63-vlm-判定参数)、[6.4](#64-p1-确定性初筛)、[6.7](#67-新建编辑规则)。**保存即热更新对应管道**。

表单顶部有"参数关联"提示，每个数字框标出合法范围并可悬停查看建议值；提交前前端校验，后端再做一次硬校验。数值边界与参数间关联详见 [6.2.1](#621-数值合法范围建议值与校验)、[6.2.2](#622-参数之间的关联约束)。

### 5.5 事件记录

显示最近 200 条事件，可按摄像头筛选。列包括：时间、摄像头、类型（含初筛依据 `gates.pose` / `gates.face`）、标题/依据、置信度、证据图缩略图（点击由 `/api/incidents/{id}/frame` 提供）。命中事件由 VLM 判定后落库。

### 5.6 家人库

陌生人判定的依据页。显示每个人名及有效人脸数；为空时提示"空的家人库不会触发陌生人告警"。可"录入家人"（填姓名 + 选正脸照片 + "上传并提取人脸"），以及"重建索引"（从目录重建人脸索引）。照片按姓名存到 `CAMWATCH_FACE_DIR`（默认 `data/known_faces/<姓名>/`），只用人脸向量，不保存原始画面用于比对。详见 [第 7 节](#7-家人库陌生人判定)。

### 5.7 宠物

跨摄像头追踪宠物状态，避免"这只猫在客厅摄像头消失后不知去向"：

- **新增宠物**：填名称、所属空间、物种（`cat` / `dog`，或 API 传自定义 ≤32 字符小写物种）、可选 re-ID 标签 `reid_key`、可选单独丢失阈值 `lost_after_s`（留空用全局 `CAMWATCH_PET_LOST_AFTER_S`，默认 1800s）。同一空间 + 物种 + `reid_key` 不可重复。若阈值不大于同空间已启用摄像头绑定的宠物规则冷却，新增表单与宠物列表阈值列、宠物规则编辑弹窗会提示可能误判丢失（仅提示、不阻止保存；同空间多路摄像头可互补刷新）。
- **状态说明**：`unknown` 尚未观测到；`home` 空间内看到过；`lost` 空间内超过阈值无观测（状态机派发 `pet_lost` 事件）。再次在空间内任一路摄像头被看到则回到 `home` 并派发 `pet_returned`。
- **观测来源**：启用 `pet_appear`（或任何 `trigger_classes` 含 `cat`/`dog` 的 object 规则）后，事件落库经事件总线自动刷新对应空间+物种的最后见到时间与摄像头；也可用 `POST /api/pets/observe` 手动/外部上报，`POST /api/pets/evaluate`（页面"立即评估"）立刻结算超时。
- **表格列**：名称、空间、物种、状态标签、最后见到（摄像头 + 时间 + 已过时长）、生效阈值、`reid_key`、说明、操作（"重置状态"清空该宠物状态但保留事件；"删除"同时清理状态与事件）。
- **事件记录**：下方列出最近 `pet_lost` / `pet_returned` 事件（时间、宠物、空间、摄像头、最后见到）。第三方插件也可订阅 `pet_lost.<name>` / `pet_returned.<name>`（见插件开发指南）。
- 存储后端未实现可选 `PetRepository` 能力时，页面与接口返回 503、`/api/health` 的 `pets.available=false`；内置 SQLite 已实现。`CAMWATCH_PET_MONITOR_ENABLED=0` 时不自动订阅事件/不起后台评估线程，但页面手动评估仍可用。

### 5.8 区域

给窗户/漏水这类固定机位规则圈定空间级 ROI（`WatchZone`），并按「摄像头 + 规则」绑定（`ZoneBinding`）：

- **新增区域**：填名称、所属空间、类型（`window` 窗户 / `water_leak` 漏水/地面 / `region` 通用）、说明与归一化多边形坐标（`x,y; x,y; …`，0~1 按画面宽高比例，至少 3 点且面积不为 0）。同一空间内区域名称不可重复。
- **区域列表**：显示名称、空间、类型、点数、启用状态与说明，可删除（删除会级联清理绑定与状态）。
- **区域绑定**：选区域、摄像头与规则（须同一空间；一条规则在一路摄像头上最多绑定一个区域）。绑定后该摄像头运行该 schedule 规则时，先按区域外接矩形（外扩比例 `CAMWATCH_ZONE_ROI_PAD`，默认 0.1）裁剪帧，再做「画面无变化门控」并送 VLM；证据 `evidence.gates.zone` 记录区域与裁剪框。关闭 `CAMWATCH_ZONE_ROI_ENABLED=0` 退回全幅（绑定保留不生效）。改绑/停用/删除区域会在下次巡检热生效并重置该规则状态基线。
- **规则状态**：schedule 规则每次判定把 `last_verdict` 持久化到 `zone_states`（`CAMWATCH_RULE_STATE_PERSIST=1` 默认开），worker 重建或进程重启后延续翻转基线：已开窗不会重复告警、关窗/恢复不会漏报。表格显示摄像头、规则、区域、最近判定与时间；点「清除状态」会同时清库与运行中 worker 的内存状态（下一次判定视为首次，已开窗会重新告警一次）。
- 存储后端未实现可选 `ZoneRepository` 能力时，区域接口返回 503、`/api/health` 的 `zones.available=false`，worker 退回全幅与内存状态；内置 SQLite 已实现（schema v6）。

### 5.9 传感器

展示外部水浸/门窗传感器上报的最新状态与读数历史，并可参与 schedule 规则（漏水/窗户）的 VLM 判定融合：

- **输入方式**：`POST /api/sensors/events`（`space_id`、`sensor_id`、`kind=water_leak|window`、`state`：水浸 `wet`/`dry`、门窗 `open`/`closed`，可选 `zone_id`、`source`、`data`），或开启 `CAMWATCH_SENSOR_MQTT_ENABLED=1` 后由 MQTT 发布到 `<CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX>/<space_id>/<sensor_id>`（payload 为读数 JSON；也接受 `<prefix>/<sensor_id>` 并在 payload 带 `space_id`，或 `<prefix>` 并在 payload 带两者）。同空间 `sensor_id` 唯一，`zone_id` 若给出须属于同空间且区域类型与传感器类型匹配（水浸→`water_leak` 区域、门窗→`window` 区域）。
- **状态与历史**：页面顶部列表显示各传感器最新状态（空间、区域、类型、状态、来源、更新时间），点「清除状态」`DELETE /api/sensors/states/{space_id}/{sensor_id}` 删除最新状态（保留历史）并同步清空运行中 worker 的传感器上下文；下方「事件历史」显示最近 100 条读数（时间、空间、传感器、类型、状态、来源，迟到读数仅入历史不更新状态）。删除空间时级联清理该空间的传感器状态与历史。
- **与规则融合**：`CAMWATCH_SENSOR_FUSION_ENABLED=1`（默认开）时，读数按「同空间 + 启用同类型区域绑定 + 启用 schedule 规则」镜像到 worker 运行态：`active`（`wet`/`open`）或状态翻转会触发强制复核（跳过画面无变化门控）；VLM 判定后若传感器 active 而 VLM 未命中则强制命中（`evidence.verdict.raw.sensor_fusion.override=true` 保留原判）；传感器关闭而 VLM 命中保留事件并标注 `conflict`；结论写入 `evidence.gates.sensor`。设 `0` 时只记录状态/历史，不参与判定。
- 存储后端未实现可选 `SensorRepository` 能力时，传感器接口返回 503、`/api/health` 的 `sensors.available=false`，融合与状态恢复跳过；内置 SQLite 已实现（schema v6）。

### 5.10 Home Assistant 集成（M7）

Home Assistant 原生集成分「自动发现」与「服务通知」两部分，均默认关闭，配置在 `.env` 中并在重启后生效：

- **MQTT Discovery（自动发现）**：在 HA 中启用 MQTT 集成并让本应用可连到同一 broker（复用 `CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`），设置 `CAMWATCH_HA_DISCOVERY_ENABLED=1`。应用连接后会发布 retained 发现配置：
  - 每个外部传感器一个 `binary_sensor` 实体（`device_class` 水浸为 `moisture`、门窗为 `window`，状态 `ON`/`OFF`，属性含 `space_id`/`sensor_id`/`kind`/`state` 等；实体 id 取自 `CAMWATCH_HA_NODE_ID`、空间与传感器标识）。
  - 一个 `event` 实体（HA 2024.8+ 支持）承载事件，`event_type` 为规则 id（如 `fall`、`window_open`），`event_types` 来自数据库规则列表（缺省回退预置 5 类），出现新事件类型时自动补发。
  - availability 主题 `camwatch/ha/<node>/availability`：连接在线 `online`，进程异常断开由遗嘱消息标为 `offline`；正常关停发布 `offline`。所有配置/状态以 QoS 1 retain 发布。
  - 实体路径：发现配置主题 `<CAMWATCH_HA_DISCOVERY_PREFIX>/binary_sensor/<node>/<object_id>/config` 与 `<prefix>/event/<node>/<object_id>/config`，状态主题 `camwatch/ha/<node>/sensor/<space>/<sensor>/state` 与 `camwatch/ha/<node>/incident/state`。
  - 需要强制重发或清理已删除传感器的旧 retained 主题时调用 `POST /api/ha/discovery/refresh`（未启用返回 400，未连接返回 503）。
- **HA 服务通知（`notifier.ha`）**：设置 `CAMWATCH_HA_URL`（如 `http://homeassistant.local:8123`）与 `CAMWATCH_HA_TOKEN`（HA 长期访问令牌）后，可将 `notifier` 设为 `ha` 或加入多通道广播：
  - 单通道：`CAMWATCH_NOTIFIER_IMPL=ha`；多通道：`CAMWATCH_NOTIFIER_IMPLS=mqtt,ha`（与单实现互斥）。
  - 通知调用 `POST <URL>/api/services/<domain>/<service>`，默认 `CAMWATCH_HA_NOTIFY_SERVICE=persistent_notification.create`（可改为 `notify.mobile_app_xxx` 等），`CAMWATCH_HA_NOTIFY_TIMEOUT_S` 默认 5 秒；请求失败只计数并记录 `last_error`，不影响其它通知通道。
  - `CAMWATCH_HA_URL` 或 `CAMWATCH_HA_TOKEN` 为空时该通道自动退回空操作，不报错；令牌不会出现在 `/api/health` 统计、错误或日志中。
- **可观测**：`/api/health` 的 `home_assistant` 段含 `discovery`（enabled/running/connected/prefix/node_id/availability_topic/entities/published/errors/last_error）与 `notify`（enabled/service/url_configured/token_configured/published/failed/last_error/last_ok_ts）。
- **边界**：不提供 HACS custom component，也不自动创建/管理 HA 令牌与账号；HA 侧需自行启用 MQTT 集成与创建长期令牌。

---

## 6. 事件规则与采样参数

### 6.1 触发模式

| `trigger_mode` | 说明 |
|---|---|
| `object` | YOLO 命中 `trigger_classes` 关联物后才加密采样并送 VLM |
| `schedule` | 无关联物，定时快照送 VLM；只在开/关状态翻转时产生事件，不重复告警 |
| `motion` | C1：门控逻辑同 object，但 IDLE 评估节拍由廉价运动信号动态决定（运动期高频、静止兜底），降低发现延迟 |

### 6.2 两阶段采样参数

| 参数 | 默认 | 含义 |
|---|---:|---|
| `idle_interval_s` | 5.0 | 巡检周期：未命中时每隔几秒取一帧 |
| `active_interval_s` | 0.3 | 触发周期：命中后每隔几秒取一帧（加密） |
| `pre_buffer_s` | 1.0 | 时序窗口包含触发前多少秒的帧 |
| `window_s` | 3.0 | 触发后继续采样多少秒，构成送 VLM 的时序窗口 |
| `vlm_max_frames` | 6 | 从窗口均匀抽几帧送 VLM（控 token） |
| `trigger_classes` | 空 | YOLO 关联物，如 `["person"]`、`["cat","dog"]` |
| `object_min_confidence` | 0.35 | YOLO 关联物最低置信度 |

#### 6.2.1 数值合法范围、建议值与校验

管理页编辑规则时，每个数字框都带 `min/max` 限制与鼠标悬停提示，并在表单顶部显示"参数关联"说明；提交前前端先校验一遍，后端 `EventRule` 模型再用 `Field(ge/le)` 做第二道硬校验（API 的 overrides 同样走这层）。两处数值保持一致。

**硬边界只拦"必然出错"的值**（如周期为 0/负数会让取帧循环空转、置信度 >1、帧数 <1），刻意不把业务建议值写成硬性下限——因为压测/自测会用极小周期加速。合理取值靠下面的"建议区间"和界面提示引导。

| 参数 | 硬边界（合法） | 建议区间 | 说明 |
|---|---|---|---|
| `idle_interval_s` | 0.01 ~ 3600 s | 实时事件 3~5 s；状态类 120~180 s | 必须 >0；=0 主循环 `wait` 恒 0 → CPU 空转 |
| `active_interval_s` | 0.01 ~ 60 s | 0.2~1 s | 必须 >0 且 < 窗口时长，否则窗口只有 1 帧 |
| `pre_buffer_s` | 0 ~ 300 s | 0~2 s | 超过 `ring_max_frames ÷ prefetch_fps`（默认 300÷4≈75s）会被截断 |
| `window_s` | 0 ~ 3600 s | object 2~4 s；schedule 用 0 | object 必须 >0；schedule 单帧快照用 0 |
| `vlm_max_frames` | 1 ~ 32 帧 | 1~8 帧 | 实际还会按 VLM token 预算再裁帧 |
| `cooldown_s` | 0 ~ 86400 s | 10~300 s | 过长会漏报窗口期内的第二次事件 |
| `pose_confirm_s` | 0 ~ 60 s | 1~3 s | 见下面关联②：受巡检节拍约束，太小无意义 |
| `pose_fall_threshold` / `face_threshold` / `object_min_confidence` / `confidence_threshold` | 0 ~ 1 | 0.35~0.6 | 归一化阈值 |

#### 6.2.2 参数之间的关联约束

以下关系由后端模型校验器强制（违反时 API 返回 400、界面保存前也会拦下），或属于需理解的语义耦合：

1. **触发方式与窗口**：`trigger_mode=object` 要求 `window_s > 0`——object 靠时序窗口让 VLM 判断"从直立到倒地的过程"，窗口为 0 就退化成单帧。单帧快照类事件（窗户、漏水）请用 `trigger_mode=schedule`，其 `window_s=0`、`active_interval_s`/`pre_buffer_s` 均被忽略。

2. **加密周期 < 窗口时长**：`active_interval_s < window_s`（当 `window_s>0`）。窗口帧数约等于 `window_s ÷ active_interval_s`；若加密周期 ≥ 窗口，窗口里只有 1 帧，VLM 拿不到时序信息。建议加密周期 ≤ 窗口的 1/3（如窗口 4s、加密 0.25s → 约 16 帧）。

3. **持续确认 与 巡检节拍（语义耦合，非硬校验）**：`pose_confirm_s`（姿态"持续倒地"时长）是在 IDLE 巡检评估点上累计的，每 `idle_interval_s` 才评估一次，并非连续采样。因此当 `pose_confirm_s < idle_interval_s` 时，至少要两个评估点才放行，真实确认延迟 ≈ 2×idle_interval_s（摔倒默认 5s 节拍下，2s 确认实测约 5~10s）。**想缩短发现延迟应靠运动触发（路线 C1），而不是把 `pose_confirm_s` 调小**——后者在低频巡检下没有意义。这条不设为硬约束，因为它是当前架构的已知延迟缺陷、且预设值本身合法。

4. **前置缓冲 与 环形容量**：`pre_buffer_s` 超过预取环形缓冲所能覆盖的时长（默认 `ring_max_frames(300) ÷ prefetch_fps(4) ≈ 75s`）后，多余部分取不到帧、自动截断，不报错但也不生效。

### 6.3 VLM 判定参数

| 参数 | 默认 | 含义 |
|---|---|---|
| `vlm_prompt` | 内置默认提示词 | 判定提示词 |
| `vlm_schema` | 内置 JSON schema | 要求 VLM 输出的结构（`is_event` / `confidence` / `reason` / `description`） |
| `verdict_key` | `is_event` | VLM JSON 中判定事件的字段 |
| `verdict_value` | `true` | 该字段等于此值算命中 |
| `confidence_key` | `confidence` | 置信度字段 |
| `confidence_threshold` | 0.6 | 置信度阈值 |
| `cooldown_s` | 10.0 | 命中后冷却 / 人脸不确定带仲裁未命中退避；其它未命中按 `CAMWATCH_VLM_MISS_BACKOFF_S` 短退避（0 则立即回巡检），VLM 失败短重试 |
| `severity` | `high` | 级别：`info`/`low`/`medium`/`high`/`critical` |
| `save_evidence` | `true` | 是否保存窗口关键帧为证据图 |

### 6.4 P1 确定性初筛

在 VLM 之前加一层便宜、可解释的判断，只有"值得看"才放行到加密采样 + VLM。

**摔倒（姿态几何）** — `use_pose=true`（摔倒规则默认开启）：

- `assess_pose()` 用 COCO-17 关键点算 0～1 的 `score`：躯干角(0.50) + 框宽高比(0.30) + 髋部高度(0.20)；缺关键点时按剩余项归一，区分"看不清"与"没倒地"。
- `score ≥ pose_fall_threshold` **且**连续 `pose_confirm_s` 秒都判倒地才放行。
- **误报防护**：肩/髋关键点不足时夹角项会被丢掉，分数退化成"只看 person 框"，站得靠下 + 框偏宽也可能凑够阈值。默认要求`躯干角度可算`且`有效关键点 ≥ 4`（`CAMWATCH_POSE_REQUIRE_ANGLE` / `CAMWATCH_POSE_MIN_KEYPOINTS`）才把该帧计入候选；两项关闭即放松姿态门槛。
- **可追溯**：门控放行会打印`姿态门控放行`（含 score/躯干角/宽高比/髋高/关键点/持续时长），`VLM 最终判定`末尾附`姿态门控依据=…`，事后可从日志回答"为什么这轮调了 VLM"。

| 参数 | 规则默认值 | 说明 |
|---|---:|---|
| `pose_fall_threshold` | 0.6 | 单帧倒地分阈值；误报多→0.7，漏报多→0.5 |
| `pose_confirm_s` | 2.0 | 连续确认时长；需更快响应→1.0 |

关掉方式：`use_pose=false`，或全局 `CAMWATCH_POSE_ENABLED=0`。

**陌生人（人脸库比对）** — `use_face=true`（陌生人规则默认开启）：

- 现场人脸向量与家人库逐个算余弦相似度，按 `face_threshold` 与 `CAMWATCH_FACE_UNKNOWN_BAND` 分三档（可用 `scripts/calibrate_face_threshold.py` 现场标定）：
  - **明确陌生人区** `sim < 阈值-带宽`：需跨帧投票（`CAMWATCH_FACE_VOTE_FRAMES`，现场 2）连续确认后才最终裁决；
  - **不确定带** `[阈值-带宽, 阈值)`：人脸模型自己也拿不准，不累计陌生人票；
  - **家人区** `sim >= 阈值`：不告警。
- **两条路线明确分层**（规则级开关 `face_authoritative`，也可在摄像头 overrides 里逐路覆盖）：
  - **开（现场推荐；代码初始默认 `face_authoritative=false`，可在规则或摄像头覆盖中设为 `true`）**：三档都以人脸为最终裁决，全程不调用 VLM。明确陌生人经多帧投票确认后直接告警（约 2~3s）；不确定带与家人都不告警、不调 VLM。低 sim 误报回到人脸侧治理：多帧投票、按标定调 band、每人补 3~5 张多角度照片、改善机位让脸更大。
  - **关（预置默认）**：明确陌生人经投票后仍送 VLM 复核可疑行为（VLM 判未命中也按人脸结论兜底为命中，且置信度抬到至少 `confidence_threshold`）；不确定带附 top1-2 家人参考照交 VLM 仲裁身份，**仲裁未命中会按 `cooldown_s` 冷却退避**，避免同一张脸反复占用全局单并发 VLM 队列。7B 模型在远景小脸上做身份比对可靠性有限，现场不建议走这条。
  - 人脸组件不可用时（D3）两种开关都自动退回纯 VLM 判断。
- 刻意跳过三种"没结论"的情况：没检出人脸、人脸太小/太糊（`< CAMWATCH_FACE_MIN_PX`）、家人库为空（`face_empty_as_stranger` 可改为"见到人即陌生人"）——宁可漏报也不刷屏。
- 人脸太小时默认会先做**二次增强放大**（`CAMWATCH_ROI_FACE_BOOST=1`）：对远景小脸再紧裁放大到约 192px 后重检，达到 `min_face_px` 才比对；仍不达标才跳过。关掉该开关后小脸直接跳过。

| 参数 | 规则默认值 | 说明 |
|---|---:|---|
| `face_threshold` | 0.45 | 余弦相似度阈值；家人被认成陌生人→优先补库/调 band，必要时再调低（如 0.38），反之调高 |
| `face_authoritative` | false（预置）/ true（现场） | 以人脸为最终裁决，不调用 VLM |

关掉方式：`use_face=false`，或全局 `CAMWATCH_FACE_ENABLED=0`。

事件证据 `evidence.gates` 会记录判断依据，便于回看误报是几何判错还是 VLM 判错：

```json
{"gates": {"pose": {"score": 0.87, "angle_deg": 78.4, "held_s": 5.0}}}
{"gates": {"face": {"similarity": 0.21, "threshold": 0.45, "faces": 1}}}
```

**调用量治理（2026-12-17）** — 针对"全局单并发 VLM 队列容易被周期性调用占满"：

- 长周期 `schedule` 规则（窗户/漏水）在画面无变化时跳过本轮 VLM，静止画面状态不可能翻转；为防渐变漏水被长期漏掉，最多隔 `CAMWATCH_SCHEDULE_MAX_INTERVAL_S` 强制复核一次。短间隔快照规则不受影响。
- `object` 规则 VLM 判未命中后按 `CAMWATCH_VLM_MISS_BACKOFF_S` 短退避；人脸不确定带仲裁未命中至少按规则 `cooldown_s` 冷却，避免同一张脸每 30~60s 重复提交、把摔倒等高优先级事件挡在队列后面。
- 每请求帧数按动态上下文预算（实际 prompt 长度 + 参考照数量）在提交前主动抽帧并保留首尾，不再出现"选 8 帧被裁成 7 帧"每次刷 WARNING、真实 token 略超估算就 400 丢事件。

### 6.4.1 C1 运动触发与 C2 候选先行（可选增强）

两项都是**默认关闭的可选增强**，用于降低端到端延迟，不改变既有 OBJECT/SCHEDULE 行为。

**C1 分级触发（`trigger_mode=motion`）** — 解决"发现被绑在低频巡检上"的延迟根因：

- 取帧线程用缩略帧做灰度帧差（纯像素运算，成本远低于 YOLO），检出运动就记一次时间戳；规则的 IDLE 评估节拍随之动态切换：**运动期**（或姿态门控正在累计倒地时）用 `active_interval_s` 高频发现，否则退回 `idle_interval_s` 兜底巡检。
- **静止倒地不漏检**：人摔倒后不动、运动信号消失，仍靠兜底巡检评估，只是回到 5s 节拍。运动保持窗口 `motion_hold_s`（默认 8s）应 ≥ 持续确认 + 窗口时长，避免确认中途被切回低频。
- 门控（姿态/人脸）、加密采样、VLM 判定全部复用 OBJECT 流程，`motion` 只改"评估节拍来源"，不改状态机。
- 全局开关 `CAMWATCH_MOTION_ENABLED`（默认 1）；只有存在 motion 模式规则时才真正计算帧差。相关配置还有 `CAMWATCH_MOTION_FPS`（帧差节拍，默认 4）、`CAMWATCH_MOTION_DIFF_WIDTH`（缩略宽度，默认 160）。
- 规则级参数：`motion_hold_s`、`motion_threshold`。注意 gating 仍与姿态串联，窗帘/光影误触发会被姿态门控挡下。
- 验收口径（详见 `ASSESSMENT §8`）：延迟分解中"等待巡检"一项接近 0、发现延迟降到亚秒级、误报不高于基线。

**C2 候选先行告警（`candidate_first=true`）** — 解决"慢 VLM 串行复核"的延迟：

- P1 门控通过后**立即**落库一条候选事件（独立类型 `<规则id>_candidate`，如 `fall_candidate`），把"候选到通知"压到 <3s；VLM 返回后更新这条事件：
  - VLM 命中 → `review_status=confirmed`，升级为正式事件；
  - VLM 未命中 → `review_status=false_positive`。
- **粗判是否发告警**由规则级 `candidate_notify` 决定（块③）：
  - `true`（默认）：门控通过即对外告警（`review_status=pending`），先发的通知不撤回，误报以复核状态记在事件里；
  - `false`：粗判**只落本地记录**（`review_status=coarse_only`、`coarse_notified=false`、**不发通知**）；VLM 命中后升级并**补发一条正式事件告警**（类型 `<规则id>`），未命中静默标 `false_positive`（误报零打扰）。
- **录像片段归属**：OBJECT 规则门控通过即启动录像；粗判不告警的 `coarse_only` 候选**不绑定片段**，等 VLM 命中后的正式告警事件再绑定，避免正式事件没有 clip；未命中/硬失败会立即取消未绑定录像并删除临时文件。`schedule` 规则不再预录，只有 VLM 命中或状态翻转真正发事件时才补启录像，未命中零编码。
- 事件增加一等字段 `is_candidate` / `review_status` / `coarse_notified`（不再只藏在 `evidence` 里，API/前端可直接筛选与显示徽标）。
- 复核由 `_reconcile_candidate` 完成；相关计数在 `/api/status`：`candidates_sent`/`reviews_done`/`false_positives`。
- **竞态修复（块①）**：发新候选前，若上一轮候选仍悬挂（异常路径残留），先标记 `superseded`，杜绝其永远 `pending`。
- 验收口径：候选到通知 P95 ≤ 3s、最终误报不高于基线、VLM 调用量 ≤ P0 的 30%。

**块① VLM 错误分类重试** — 只对瞬态错误重试，确定性错误直接判失败：

- 错误按来源分类（`vision/vlm/errors.py:classify_vlm_error`）：HTTP `429/5xx/408`、网络超时/连接失败 → **瞬态，可重试**；`400/401/403/404`、缺依赖、JSON 解析失败 → **确定性，不重试**；未知错误保守仍走有限重试（由 `CAMWATCH_VLM_MAX_RETRIES` 兜底，默认 2 次）。
- 瞬态失败 → 短冷却后**对同一帧窗口重提交 VLM**（复用缓存帧，不重走门控、不重发候选）；确定性失败或重试耗尽 → 硬失败：先在发的候选标 `failed`、回巡检（不永久静默）。
- 配置：`CAMWATCH_VLM_ERROR_CLASSIFY`（默认 1 开启分类）、`CAMWATCH_VLM_MAX_RETRIES`（默认 2）、`CAMWATCH_VLM_ERROR_RETRY_S`（默认 2.0s）。计数：`vlm_retries` / `vlm_hard_failures`。

**块② C3 全局 VLM 队列 + 并发上限** — 把多路并发在客户端收敛，从根上消除"并发过载→超时→重试"雪崩：

- 所有 worker 共享一个全局调度器（`vision/vlm_executor.py:GlobalVlmExecutor`），按规则 `severity` 定优先级（`critical/high > medium > low`，摔倒/漏水优先），有界队列满时高优先级可挤占低优先级、否则返回可重试的 `queue_full`；并发上限 `CAMWATCH_VLM_MAX_CONCURRENCY`（默认 **1**，对齐 Ollama 默认 `OLLAMA_NUM_PARALLEL=1` 串行；设 2 需配套 `OLLAMA_NUM_PARALLEL=2` 且显存足够）。
- **默认 `CAMWATCH_VLM_GLOBAL_QUEUE=1`**。关闭时并发直接压到 Ollama 内部排队，客户端不可见、无上限、无等待超时；设 0 则由各 worker 各自并发。
- 队列观测同时出现在 `/api/health` 与 `/api/status`（每条摄像头状态都带 `vlm_queue`、`queue_alert`、`delay_queue`）：除 `queued/inflight/max_inflight/submitted/dropped/displaced/completed` 外，还有 `depth_history`（深度时序）、`depth_trend`（rising/falling/flat）、`rising_streak`（连续上升次数）、`growth_per_s`、`backlog_alert`（连续 N 次上升且深度过半即告警）、`oldest_wait_s`、`wait_timeouts`。流延迟队列另有 `delay_queue_len/cap/high_water/fill_pct/dropped`。运行状态页顶部标签与 VLM 列会直接显示积压告警。
- `CAMWATCH_VLM_QUEUE_WAIT_TIMEOUT`（默认 240s）给 `fut.result()` 加排队等待上限，超时返回可重试的 `queue_timeout` 并取消该次提交，避免"8 个等待位 × 100s"的不可见长挂起。`CAMWATCH_VLM_BACKLOG_STREAK`（默认 4）控制连续上升告警阈值。
- 关于"批量"：Ollama 的 batch 是 token 级内部概念，应用层没有跨请求 batch；应用层能控的是"每请求帧数"（`vlm_max_frames` + 按实际 prompt 长度/参考照数量动态计算的 `frame_limit`，提交前主动抽帧、客户端内再兜底一次）。C3 的收益是**并发恒定**而非批量合并。

> C1/C2/C3 对应 VLM 延迟改造路线的三个阶段（C1→C2→C3 顺序评估）。C1/C2 仍是规则/全局可选开关；C3 现默认开启，可按部署规模关闭。

**本轮 1–5 项增强（可观测性 / 契约 / 人脸 / 时间 / 并发）**：
- **VLM JSON 契约**：`vision/vlm/`（parsing/contract）对字符串布尔、数字/百分号置信度、中文/别名字段、数组包裹、markdown 与并列多 JSON 对象统一归一化；按 `vlm_schema` 校验；"契约不匹配"独立为 `contract_mismatch`（确定性、不重试、显性日志 + 降级态），不再与"模型判未命中"混在一起。管理页高级配置新增「判定命中值」「置信字段」「VLM 输出 Schema」，保存时做联动校验；后端 `EventRule` 同样校验字段必须在 `properties` 中。
- **人脸链路**：陌生人规则不再依赖 YOLO person 框（insightface 自带人脸检测）；`CAMWATCH_FACE_UNKNOWN_BAND`（默认 0.24，现场标定值）把 `[阈值-带宽, 阈值)` 判为"不确定"、`CAMWATCH_FACE_VOTE_FRAMES`（默认 2，现场 2）+ `CAMWATCH_FACE_VOTE_WINDOW_S`（默认 8s）做跨帧投票；规则级 `face_authoritative` 决定不确定带是"人脸为准不告警"还是"附参考照交 VLM 仲裁"（后者未命中会冷却退避）；ROI 多人时取所有框并集；证据里写 `face_vlm_agreement` 记录人脸门控与 VLM 结论是否一致，`gates.face.reference_photos.path` 只存文件名不暴露本机绝对路径。现场标定用 `scripts/calibrate_face_threshold.py`；**同一人的多角度照片必须放在同一个姓名目录下**（每人建议 3～5 张）。
- **时间语义**：`Incident.ts`/`event_ts` 改由窗口首帧墙钟推算，`created_ts` 单独记落库时刻；证据新增 `analysis_delay_s`、`vlm_queue_wait_s`、`vlm_inference_s`、`evidence_frame.frame_wall_ts`。`vlm_inflight` 让在途请求可见（`vlm_calls` 仍只在完成后 +1）。
- **并发结构**：`CameraStatus.rules` 是 per-rule 状态数组；全部规则在 VLM 时仍按 `CAMWATCH_VLM_KEEPALIVE_INTERVAL`（默认 1.0s）低频入环（不跑 YOLO/不计采样数）；VLM 期不再阻止流重建；证据选帧/存图移到单线程后台，完成后回填 `frame_path`。

### 6.5 预触发小图缓存与 ROI 裁剪

- **预触发小图缓存（P1-3）**：后台以 `CAMWATCH_PREFETCH_FPS`（默认 4）抓 `CAMWATCH_PREFETCH_WIDTH`（默认 320px）小图进独立环形缓冲，不跑 YOLO。触发窗口 = 触发前小图 + 触发后全尺寸帧，让 VLM 看到"从站到倒"的过程。证据 `evidence.window_prefetch_frames` 按帧来源标记统计触发前预取小图帧数（另有 `window_main_frames`、`vlm_elapsed_s`）；`pre_buffer_s=0` 的规则前者恒为 0。全局开关 `CAMWATCH_PREFETCH_ENABLED=0` 可关闭。
- **ROI 裁剪（P1-4）**：人框小于画面一半时，按 `CAMWATCH_ROI_PAD`（默认 1.2）外扩裁剪放大后再检测姿态/人脸，关键点映射回原帧按原帧尺寸评分；送 VLM 的仍是全幅画面。全局开关 `CAMWATCH_ROI_ENABLED=0` 可关闭。

### 6.6 预置的 5 类规则（代码实际默认值）

首次启动写入，均可在界面修改。以下参数取自 `camwatch/rule_specs.py` 的 `PRESET_RULES`（由 `camwatch/db.py` 的 `_default_rules()` 载入）：

| 规则 ID | 名称 | 触发 | 关联物 | 巡检/加密/窗口 | 送 VLM 帧数 | 冷却 | 级别 | 初筛 |
|---|---|---|---|---|---:|---:|---|---|
| `fall` | 摔倒 | object | person | 5s / 0.25s / 4s | 8 | 30s | critical | 姿态（阈值0.6，确认2s） |
| `stranger` | 陌生人 | object | person | 3s / 0.5s / 3s | 6 | 60s | high | 人脸（阈值0.45） |
| `pet_appear` | 宠物出现 | object | cat,dog | 5s / 0.5s / 3s | 6 | 60s | medium | — |
| `window_open` | 窗户未关 | schedule | 无 | 120s 快照 / 0 | 1 | 300s | medium | — |
| `water_leak` | 漏水 | schedule | 无 | 180s 快照 / 0 | 1 | 600s | critical | — |

> 每类规则都带专用 VLM 提示词；`confidence_threshold` 继承模型默认 0.6。窗户/漏水是低频状态判断，只在状态翻转时告警。

### 6.7 新建/编辑规则

事件规则页点"+ 新建规则"或某条规则的「编辑」，表单分两组（共 30 项，见 `RULE_FIELDS`）：

```text
通用配置（直接展开，10 项）
名称、说明、触发方式(object/schedule/motion)、关联物(逗号分隔)、级别、冷却(s)、
启用人脸初筛、家人库空时见到人即陌生人、以人脸比对为准（不调用 VLM）、保存证据图

高级配置（默认收起，需点击「高级配置」展开，20 项）
巡检周期(s)、触发后周期(s)、触发前缓冲(s)、窗口时长(s)、送 VLM 帧数、
VLM 置信阈值、关联物最低置信度、启用姿态初筛、倒地分阈值、持续确认(s)、人脸相似度阈值、
运动保持(s)·C1、运动帧差阈值·C1、候选先行告警·C2、粗判立即发告警·C2增强、
判定字段、判定命中值、置信字段、VLM 输出 Schema (JSON)、VLM 提示词
```

**门控联动**：「启用人脸初筛」(`use_face`) 是通用配置里的总开关，勾上后才显示「家人库空时见到人即陌生人」「以人脸比对为准（不调用 VLM）」两项（同组）以及高级配置里的「人脸相似度阈值」；「启用姿态初筛」控制倒地分阈值/持续确认；`motion` 触发方式控制两个 C1 运动参数。隐藏只是不显示，保存时仍读写全部字段，切换开关不会丢失已填值。

新建时会带入一组默认参数（如 object、person、5s/0.3s、窗口3s、6帧、阈值0.6、冷却10s），按需修改后保存即可。删除规则后，引用它的摄像头会失去对应事件。

### 6.8 通知策略（静默时段 / 去重聚合 / 摘要）

通知策略按**摄像头级** `notify_policy` 配置（`PUT /api/cameras/{id}`），未配置时沿用全局 `CAMWATCH_NOTIFY_DEDUP_S` / `CAMWATCH_NOTIFY_SUMMARY` 默认（默认不静默、不去重）：

- **静默时段** `quiet_windows`：`start`/`end` 为本地时间 `HH:MM`，支持跨天（如 `22:00–07:00`）与 `days`（`0=周一`，按**窗口起始日**判定：周一 22:00–07:00 的窗口覆盖到周二 07:00 之前）；`allow_critical=true` 时 critical 事件可穿透；静默期内事件照常落库、不缓存补发，决策写入 `evidence.notify_decision`（`quiet/suppressed`）。
- **去重聚合** `dedup_window_s > 0`：同 `(摄像头, scope, rule)` 窗口内首条放行，后续只累计并标记 `dedup_skipped`；决策与计数写入 `evidence.notify_decision`。
- **聚合摘要** `summary_notify=true`：去重窗口结束时若窗口内累计 >1 条，补发一条 `incident_type=notify_summary`、`severity=info` 的摘要事件（`evidence.notify_summary` 带 `count/window_s/first_incident_id/last_incident_id/first_ts/last_ts`）；窗口内仅 1 条不补发。`/api/status` 的 `notify` 字段返回当前策略与 `suppressed_today`。

### 6.9 事件录像与证据清理

- 录像开关 `CAMWATCH_CLIPS_ENABLED`（默认开）：触发前后片段写入 `CAMWATCH_CLIPS_DIR/<camera_id>/<incident_id>.mp4`，回放 `GET /api/incidents/{id}/clip`（支持 `Range` 206）；保留策略 `CAMWATCH_CLIPS_RETENTION_DAYS` / `CAMWATCH_CLIPS_MAX_BYTES` 超限时最旧优先删除并回写事件 `clip_path`。
- 删除事件会同步清理证据图与片段；**清空全部事件**会同时删除 `CAMWATCH_CLIPS_DIR` 下全部回放片段（含无事件引用的孤儿/临时片段）并移除空子目录；**删除摄像头**会停止 worker 并级联清理该路事件、标注、漏报报告、证据图、片段与冷却；**删除空间**前会校验是否仍有关联摄像头（有则返回 400），避免悬空引用。

---

## 7. 家人库（陌生人判定）

陌生人规则的默认链路是"人脸比对先排除家人 → 只把确认非家人的画面送 VLM"。家人库为空时该规则跳过所有画面，因此必须先录入家人。

**方式一：界面上传**（推荐）

「家人库」页 → 填姓名 → 选正脸照片 → "上传并提取人脸"。后端提取人脸向量并把照片存到 `data/known_faces/<姓名>/`。若照片没检出人脸会报错，换一张正脸清晰的。可点"重建索引"从目录重建。

**方式二：目录放置**

```bash
mkdir -p data/known_faces/爸爸 data/known_faces/妈妈
# 每人 3～5 张：正脸、侧脸、不同光线，单张不超过 2MB 更稳
cp ~/Pictures/dad_1.jpg data/known_faces/爸爸/
```

验证：

```bash
curl -s localhost:8080/api/faces | python3 -m json.tool
# {"enabled": true, "people": {"爸爸": 4, "妈妈": 3}, ...}
```

阈值 `CAMWATCH_FACE_THRESHOLD` / 规则 `face_threshold` 默认 0.45（buffalo_l 经验：同人同场景 0.6～0.9，不同人通常 <0.3）：

| 现象 | 处理 |
|---|---|
| 家人经常被判成陌生人 | 调低到 0.35～0.40，并补该家人的侧脸/不同光线照片 |
| 陌生人被认成家人 | 调高到 0.50～0.55，检查家人库是否有长相接近的人 |
| 夜里/逆光检不出脸 | 属正常，会跳过而不误报；可在门口补常亮灯 |

---

## 8. 完整配置项参考

从 `.env` / 环境变量读取，全部有默认值（`camwatch/config.py`）。**`.env` 仅在同名环境变量未设置时生效**。

| 配置 | 默认值 | 说明 |
|---|---|---|
| `CAMWATCH_DB` | `data/camwatch.db` | SQLite 数据库路径 |
| `CAMWATCH_STORAGE_BACKEND` | `sqlite` | 存储后端选择；当前内置仅 `sqlite`，未知值启动/`--check` 显式报错；测试可经 `build_state(..., db=...)` 注入 `Storage` 实现 |
| `CAMWATCH_EVIDENCE_DIR` | `data/evidence` | 事件证据图目录 |
| `CAMWATCH_MEDIA_RTSP_BASE` | `rtsp://127.0.0.1:8554` | MediaMTX 基地址，用于拼接 `pull_url` |
| `CAMWATCH_YOLO_MODEL` | `yolov8n.pt` | YOLO 权重 |
| `CAMWATCH_YOLO_CONF` | `0.35` | YOLO 置信度 |
| `CAMWATCH_YOLO_IOU` | `0.45` | YOLO IOU |
| `CAMWATCH_YOLO_DEVICE` | `cpu` | `cpu` / `cuda` |
| `CAMWATCH_POSE_ENABLED` | `1` | 姿态初筛总开关 |
| `CAMWATCH_POSE_MODEL` | `yolov8n-pose.pt` | 姿态权重 |
| `CAMWATCH_POSE_CONF` | `0.35` | 姿态检测置信度（倒地框置信度低，别高于 0.4） |
| `CAMWATCH_POSE_DEVICE` | 空（跟随 YOLO device） | 姿态推理设备 |
| `CAMWATCH_POSE_FALL_THRESHOLD` | `0.6` | 姿态倒地分阈值（全局默认，规则级优先） |
| `CAMWATCH_POSE_REQUIRE_ANGLE` | `1` | 姿态误报防护：躯干角度算不出时不采信该帧；=0 关闭 |
| `CAMWATCH_POSE_MIN_KEYPOINTS` | `4` | 姿态误报防护：有效关键点下限；=0 关闭 |
| `CAMWATCH_FACE_ENABLED` | `1` | 人脸比对总开关 |
| `CAMWATCH_FACE_DIR` | `data/known_faces` | 家人库根目录 |
| `CAMWATCH_FACE_THRESHOLD` | `0.45` | 人脸相似度阈值（规则级优先） |
| `CAMWATCH_FACE_MODEL` | `buffalo_l` | insightface 模型 |
| `CAMWATCH_FACE_DET_SIZE` | `640` | 人脸检测尺寸 |
| `CAMWATCH_FACE_MIN_PX` | `48` | 小于该像素边长的人脸不参与比对（可调低） |
| `CAMWATCH_FACE_DET_THRESHOLD` | `0.5` | 检测置信度下限 |
| `CAMWATCH_FACE_INDEPENDENT` | `1` | 人脸初筛脱离 YOLO person 框独立跑（P3 兜底）；=0 省 CPU 但恢复漏检风险 |
| `CAMWATCH_FACE_NO_FACE_LOG` | `0` | 画面无人时是否打印无人脸提示（DEBUG 级）；默认静默 |
| `CAMWATCH_ROI_MIN_SIDE` | `256` | 人框 ROI 放大目标边长 |
| `CAMWATCH_ROI_MAX_SCALE` | `4.0` | 人框 ROI 最大放大倍数 |
| `CAMWATCH_ROI_FACE_BOOST` | `1` | 远景小脸二次放大开关，默认开；=0 关闭二次放大，小脸直接跳过 |
| `CAMWATCH_ROI_FACE_BOOST_MIN_SIDE` | `192` | 二次放大把小脸短边放大到此像素 |
| `CAMWATCH_ROI_FACE_BOOST_MAX_SCALE` | `6.0` | 二次放大最大倍数 |
| `CAMWATCH_ROI_FACE_BOOST_TRIGGER_PX` | `96` | 短边小于此值才触发二次放大 |
| `CAMWATCH_VLM_BASE_URL` | `http://127.0.0.1:11434/v1` | OpenAI 兼容端点（含 `/v1`） |
| `CAMWATCH_VLM_API_KEY` | `ollama` | VLM API Key |
| `CAMWATCH_VLM_MODEL` | `qwen2.5vl:7b` | VLM 模型名 |
| `CAMWATCH_VLM_TIMEOUT` | `180` | VLM 超时秒数（7B 多图实测 10～113s，别设太小） |
| `CAMWATCH_VLM_CONTEXT_TOKENS` | `8192` | 模型上下文窗口；请求输入预算 = 本值 − 输出预留，超了服务端直接 400 |
| `CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS` | `512` | 给模型输出（JSON 判定结果）预留的 token，从输入预算中扣除 |
| `CAMWATCH_VLM_TOKENS_PER_IMAGE` | `2000` | 每图估算 token（随模型/分辨率变化，现场 qwen2.5vl 实测约 1900~2000），用于裁帧 |
| `CAMWATCH_VLM_PROMPT_TOKENS` | `800` | 指令/输出示例/帧标签的保守 token 预算；运行期按实际 prompt 长度取 max 动态估算，长 prompt 自动少送帧 |
| `CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES` | `1` | 400 超限时"帧数减半"重试次数（不含首次）；0=关闭自愈 |
| `CAMWATCH_VLM_RESPONSE_FORMAT` | `0` | 是否发送 `response_format=json_object`；TokenHub 等网关不支持（回 `400006`），默认关 |

> 以上属于模型配置参数：`输入预算 = CONTEXT − OUTPUT_RESERVE`，可送监控帧数 = `(输入预算 − PROMPT) ÷ TOKENS_PER_IMAGE − 参考照张数`（至少 1 帧）。服务端返回 400 上下文超限时（按错误码/文案识别，兼容 Ollama 纯文本、TokenHub `400003`、vLLM `maximum context length`，不依赖正文里的 token 数字），客户端把本次帧数减半重试，最多 `CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES`（默认 1）次，减到 1 帧仍超限才判失败；日志打 `VLM 上下文超限（HTTP 400）：帧数减半重试`。自愈只作用于本次请求、不改实例级预算，无需同步 `.env`；长期超限应调大 `CAMWATCH_VLM_TOKENS_PER_IMAGE`（现场 qwen2.5vl 建议 2000）。
| `CAMWATCH_VLM_MISS_BACKOFF_S` | `0`（现场 20） | object 规则 VLM 未命中后的短退避，压住常驻画面重复调用；人脸不确定带仲裁未命中至少按 `cooldown_s` 退避 |
| `CAMWATCH_VLM_FALLBACK_TO_POSE` | `0` | VLM 失败降级（仅 `use_pose` 规则）：硬失败时以姿态几何兜底告警，并周期探测 VLM 恢复 |
| `CAMWATCH_VLM_PROBE_INTERVAL_S` | `30` | 降级态探测 VLM 是否恢复的间隔（秒） |
| `CAMWATCH_CLIPS_ENABLED` | `1` | 事件片段录像开关（找不到 ffmpeg 时自动停用，不影响主链路） |
| `CAMWATCH_CLIPS_DIR` | `data/clips` | 事件片段目录 |
| `CAMWATCH_CLIP_PRE_S` / `POST_S` / `TAIL_S` / `MAX_S` | `5` / `15` / `2` / `30` | 触发前/触发后/绑定后补尾/最长录制秒数 |
| `CAMWATCH_CLIPS_RETENTION_DAYS` / `CLIPS_MAX_BYTES` | `7` / `10GB` | 片段保留天数与总量上限 |
| `CAMWATCH_NOTIFY_DEDUP_S` | `0` | 全局默认去重窗口（秒，0=关闭；摄像头级 `notify_policy` 优先） |
| `CAMWATCH_NOTIFY_SUMMARY` | `0` | 全局默认是否在去重窗口结束补发聚合摘要 |
| `CAMWATCH_PREVIEW_MODE` | `auto` | 实时预览：`auto` 优先 HLS 回退快照 / `hls` / `snapshot` |
| `CAMWATCH_HEALTH_SUSTAIN_S` | `60` | 健康告警条件需持续多少秒才进入 alerts |
| `CAMWATCH_VLM_ERROR_RETRY_S` | `2.0` | VLM 请求失败后的短重试间隔（秒），不进入规则长冷却 |
| `CAMWATCH_VLM_ERROR_CLASSIFY` | `1` | 块①：按错误类型分类重试（瞬态重试、确定性不重试） |
| `CAMWATCH_VLM_MAX_RETRIES` | `2` | 块①：瞬态错误最多重试次数（不含首次） |
| `CAMWATCH_VLM_GLOBAL_QUEUE` | `1` | 块② C3：全局 VLM 队列开关（默认开启；0=直接透传，不做全局排队） |
| `CAMWATCH_VLM_MAX_CONCURRENCY` | `1` | 块② C3：全局在途 VLM 并发上限（对齐 Ollama `OLLAMA_NUM_PARALLEL`） |
| `CAMWATCH_VLM_QUEUE_MAX` | `8` | 块② C3：全局队列等待位容量，满时按优先级挤占/丢弃 |
| `CAMWATCH_VLM_QUEUE_WAIT_TIMEOUT` | `240` | 排队等待超时秒数（0=不限）；超时返回 `queue_timeout` |
| `CAMWATCH_VLM_BACKLOG_STREAK` | `4` | 连续 N 次队列深度上升判积压告警 |
| `CAMWATCH_VLM_KEEPALIVE_INTERVAL` | `1.0` | 全部规则在 VLM 时的低频续帧间隔（0=关闭） |
| `CAMWATCH_SCHEDULE_CHANGE_THRESHOLD` | `0.01` | schedule 无变化门控的缩略灰度帧差阈值（0=关闭） |
| `CAMWATCH_SCHEDULE_GATE_MIN_INTERVAL_S` | `60` | 只对 `idle_interval_s` 不小于此值的长周期规则启用门控 |
| `CAMWATCH_SCHEDULE_MAX_INTERVAL_S` | `600` | 画面长期不变时强制复核的最大间隔（防渐变漏水漏掉） |
| `CAMWATCH_COOLDOWN_PERSIST` | `0` | 冷却持久化开关：无论开关命中冷却都会写入 SQLite（记录完整），本开关只决定启动时是否**使用**库记录。默认 `0` 时 worker 重建（配置热更新）按 rule_id 迁移、进程重启不使用库记录；设 `1` 时进程重启也从库恢复未到期冷却。库记录始终完整，启用 `1` 后可恢复未到期冷却 |
| `CAMWATCH_FACE_UNKNOWN_BAND` | `0.24` | 人脸不确定带宽度（相似度落在 `[阈值-带宽, 阈值)` 不下结论；现场标定值） |
| `CAMWATCH_FACE_VOTE_FRAMES` | `2` | 连续 N 帧明确陌生人票才最终裁决（1=关闭）；两条路线都生效 |
| `CAMWATCH_FACE_VOTE_WINDOW_S` | `8.0` | 陌生人票有效窗口（秒） |
| `CAMWATCH_FRAME_WIDTH` | `640` | 送 YOLO 的帧缩放宽度 |
| `CAMWATCH_JPEG_QUALITY` | `80` | 证据图 JPEG 质量 |
| `CAMWATCH_RING_MAX_FRAMES` | `300` | 帧缓冲上限 |
| `CAMWATCH_STREAM_BUFFER_S` | `0`（.env 建议 2.0） | 流缓冲延迟秒数：先缓冲几秒再识别，事件晚几秒可接受 |
| `CAMWATCH_PREFETCH_ENABLED` | `1` | 预触发小图缓存开关 |
| `CAMWATCH_PREFETCH_FPS` | `4.0` | 后台预取帧率 |
| `CAMWATCH_PREFETCH_WIDTH` | `320` | 预取小图宽度 |
| `CAMWATCH_MOTION_ENABLED` | `1` | C1：运动信号开关（仅有 motion 规则时算帧差） |
| `CAMWATCH_MOTION_FPS` | `4.0` | C1：帧差检测节拍 |
| `CAMWATCH_MOTION_DIFF_WIDTH` | `160` | C1：帧差缩略图宽度 |
| `CAMWATCH_ROI_ENABLED` | `1` | ROI 裁剪开关 |
| `CAMWATCH_ROI_PAD` | `1.2` | 人框外扩倍数 |
| `CAMWATCH_ROI_MIN_GAIN` | `0.5` | 人框占画面 ≥50% 时不裁剪 |
| `CAMWATCH_HOST` | `127.0.0.1` | 监听地址（默认只监听本机） |
| `CAMWATCH_AUTH_ENABLED` | `1` | 登录鉴权总开关（默认开启；仅测试/排障时置 0，生产勿关） |
| `CAMWATCH_SESSION_TTL_S` | `86400` | 浏览器会话 Cookie 有效期（秒）；`0`=不过期（浏览器会话 Cookie） |
| `CAMWATCH_API_TOKEN` | 空 | 非空时启用服务级 Bearer 令牌（脚本/健康检查用，免 CSRF，不受改密影响）；留空不会关闭登录鉴权 |
| `CAMWATCH_PORT` | `8080` | 监听端口 |
| `CAMWATCH_AUTO_START` | `1` | 自动启动管道 |
| `CAMWATCH_LOG_LEVEL` | `INFO` | 日志级别 |
| `CAMWATCH_LOG_FILE` | `data/camwatch.log` | 日志文件路径（留空关闭文件日志） |
| `CAMWATCH_LOG_MAX_BYTES` | `10485760` | 单文件轮转阈值（0=关闭轮转） |
| `CAMWATCH_LOG_BACKUP_COUNT` | `5` | 保留备份个数上限 |
| `CAMWATCH_LOG_TOTAL_MAX_BYTES` | `52428800` | 所有日志文件总大小上限 |
| `CAMWATCH_STUB` | 未设置 | 设为 `1` 启用演示模式 |
| `CAMWATCH_DETECTOR_IMPL` | 空（默认 `yolo`） | 组件扩展点：第三方通过 `camwatch.components` entry_points 注册的检测器名（见 [4.6](#46-二次开发可安装包与组件扩展)） |
| `CAMWATCH_VLM_IMPL` | 空（默认 `openai_compatible`） | 组件扩展点：`vlm.<name>` 注册的 VLM 分析器名 |
| `CAMWATCH_POSE_IMPL` | 空（默认 `yolo`） | 组件扩展点：`pose.<name>` 注册的姿态估计器名 |
| `CAMWATCH_FACE_IMPL` | 空（默认 `insightface`） | 组件扩展点：`face.<name>` 注册的人脸识别器名 |
| `CAMWATCH_NOTIFIER_IMPL` | 空（默认 `mqtt`） | 组件扩展点：`notifier.<name>` 注册的通知器名 |
| `CAMWATCH_NOTIFIER_IMPLS` | 空 | 通知器多通道广播（D3，逗号分隔有序列表，如 `mqtt,acme`）；与 `CAMWATCH_NOTIFIER_IMPL` 互斥，冲突/空项/重复项显式报错 |
| `CAMWATCH_NOTIFY_POLICY_IMPL` | 空（默认 `default`） | 通知策略扩展点：`notify_policy.<name>` 注册的裁决器名（静默/去重/摘要，与通知通道正交） |
| `CAMWATCH_FACE_GATE_IMPL` | 空（默认 `three_band`） | 人脸门控判定策略扩展点：`face_gate.<name>` 注册的策略名（与 `FACE_IMPL` 独立） |
| `CAMWATCH_STREAM_IMPL` | 空（默认 `video`） | 流源扩展点：`stream.<name>` 注册的实现名，工厂 `(settings, camera)` |
| `CAMWATCH_TRACKER_IMPL` | 空（默认 `yolo`） | 跟踪器扩展点：`tracker.<name>` 注册的实现名，显式配置时优先于 detector 自带 `track()` |
| `CAMWATCH_CLIP_ENCODER_IMPL` | 空（默认 `ffmpeg`） | 录像编码器扩展点：`clip_encoder.<name>` 注册的实现名，使用第三方编码器时不检查系统 ffmpeg |
| `CAMWATCH_DETECTOR_IMPLS` | 空 | 检测器多实现 failover（逗号分隔有序链，与 `CAMWATCH_DETECTOR_IMPL` 互斥） |
| `CAMWATCH_VLM_IMPLS` | 空 | VLM 多实现 failover（逗号分隔有序链，与 `CAMWATCH_VLM_IMPL` 互斥） |
| `CAMWATCH_PLUGIN_ALLOWLIST` | 空 | 第三方插件白名单（逗号分隔 entry point 入口名或前缀，`*` 全放行；同时作用于 `camwatch.components` / `camwatch.events` / `camwatch.pet_reid` / `camwatch.routes`） |
| `CAMWATCH_COMPONENT_GUARD_THRESHOLD` | `3` | 组件守卫连续失败熔断阈值 |
| `CAMWATCH_COMPONENT_GUARD_COOLDOWN_S` | `30` | 组件熔断冷却秒数（冷却期返回安全默认值） |
| `CAMWATCH_COMPONENT_GUARD_CLOSE_TIMEOUT_S` | `2` | 组件 `close()` 超时保护秒数（超时只告警不阻塞关停） |
| `CAMWATCH_EVENT_BUS_MODE` | `sync` | 事件总线派发模式：`sync` 同步 / `queue` 有界队列异步（非法值告警并退回 sync） |
| `CAMWATCH_EVENT_BUS_MAX_QUEUE` | `256` | `queue` 模式队列上限（满时丢最旧并计数） |
| `CAMWATCH_EVENT_HANDLER_WARN_S` | `1.0` | 单个事件处理器耗时告警阈值（秒，0 关闭） |
| `CAMWATCH_PET_MONITOR_ENABLED` | `1` | 宠物丢失状态机开关：开启后订阅事件总线 `incident` 并启动后台评估线程；`0` 时停用自动链路，但接口/页面手动评估仍可用 |
| `CAMWATCH_PET_LOST_AFTER_S` | `1800` | 宠物丢失默认阈值（秒，0~604800）；宠物档案 `lost_after_s` 可单独覆盖 |
| `CAMWATCH_PET_EVAL_INTERVAL_S` | `30` | 宠物状态机后台评估周期（秒，0.05~3600） |
| `CAMWATCH_PET_REID_IMPL` | 空 | 宠物个体 re-ID 解析器入口名（`camwatch.pet_reid` entry_points，如 `acme`，受插件白名单约束）；留空=内置物种级 `SpeciesOnlyResolver` |
| `CAMWATCH_ZONE_ROI_ENABLED` | `1` | 空间级区域 ROI 裁剪开关（M5）：开启且规则绑定启用区域时按外接矩形裁剪送 VLM/做无变化门控；`0` 退回全幅 |
| `CAMWATCH_ZONE_ROI_PAD` | `0.1` | 区域外接矩形外扩比例（相对区域宽高，0~1） |
| `CAMWATCH_RULE_STATE_PERSIST` | `1` | schedule 规则最近判定（`last_verdict`）持久化到 `zone_states`，跨重建/重启延续；`0` 仅内存 |
| `CAMWATCH_SENSOR_FUSION_ENABLED` | `1` | 传感器与 VLM 判定融合开关（M6）：开启时 active 读数可强制复核并覆盖 VLM 未命中（`override`）、inactive 与命中冲突标注 `conflict`；`0` 仅记录状态/历史不参与规则判定 |
| `CAMWATCH_SENSOR_MQTT_ENABLED` | `0` | 传感器 MQTT 订阅开关（M6）：开启且存储可用时订阅 `<前缀>/#`（复用 `CAMWATCH_MQTT_HOST/PORT/USERNAME/PASSWORD`），解析/处理失败计入 `rejected` 不中断订阅 |
| `CAMWATCH_SENSOR_MQTT_TOPIC_PREFIX` | `camwatch/sensor` | 传感器 MQTT 主题前缀（`<前缀>/<space_id>/<sensor_id>` 等，自动去首尾 `/`） |
| `CAMWATCH_SENSOR_MQTT_CLIENT_ID` | `camwatch-sensor` | 传感器 MQTT 订阅客户端 ID |
| `CAMWATCH_SENSOR_MQTT_QOS` | `1` | 传感器 MQTT 订阅 QoS（0~2） |
| `CAMWATCH_HA_DISCOVERY_ENABLED` | `0` | M7 Home Assistant MQTT Discovery 开关（开启且 MQTT 可用时发布传感器/事件实体与 availability，默认关） |
| `CAMWATCH_HA_DISCOVERY_PREFIX` | `homeassistant` | M7 HA Discovery 主题前缀（自动去首尾 `/`） |
| `CAMWATCH_HA_NODE_ID` | `camwatch` | M7 节点标识（实体 `unique_id` 与 `camwatch/ha/<node>/*` 主题路径；非法字符归一化为 `_`） |
| `CAMWATCH_HA_URL` | 空 | M7 Home Assistant 基地址（如 `http://homeassistant.local:8123`；留空则 `notifier.ha` 退回 Noop） |
| `CAMWATCH_HA_TOKEN` | 空 | M7 HA 长期令牌（Bearer；留空则 `notifier.ha` 退回 Noop，令牌不写入统计/错误/日志） |
| `CAMWATCH_HA_NOTIFY_SERVICE` | `persistent_notification.create` | M7 HA 通知服务（`<domain>.<service>` 或 `<domain>/<service>`，非法值启动/`--check` 报错） |
| `CAMWATCH_HA_NOTIFY_TIMEOUT_S` | `5` | M7 HA 通知 REST 请求超时秒数（0.5~60） |

回滚 P1 增强无需改代码：

```bash
CAMWATCH_POSE_ENABLED=0      # 摔倒退回 P0：person 命中即送 VLM
CAMWATCH_FACE_ENABLED=0      # 陌生人退回 P0：纯 VLM 判断
CAMWATCH_PREFETCH_ENABLED=0  # 关闭预触发小图
CAMWATCH_ROI_ENABLED=0       # 关闭 ROI 裁剪
CAMWATCH_MOTION_ENABLED=0    # C1：关闭运动信号（motion 规则退回兜底巡检）
CAMWATCH_VLM_ERROR_CLASSIFY=0  # 块①：关闭错误分类（回到"任何错误一律短重试"）
CAMWATCH_VLM_GLOBAL_QUEUE=0    # 块② C3：关闭全局队列（退回每 worker 各自并发，排队重新变不可见）
CAMWATCH_FACE_VOTE_FRAMES=1   # P3：关闭人脸跨帧投票（回到单帧判定）
CAMWATCH_VLM_KEEPALIVE_INTERVAL=0  # P5：VLM 期间不再续帧
# C2 是规则级开关：把规则的 candidate_first 设回 false 即关闭候选先行；
# candidate_notify=false 则粗判只落本地记录、不告警，VLM 命中后才补发正式告警
```

---

## 9. REST API 参考

所有写操作完成后系统会自动 `supervisor.sync()` 同步管道。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 单页管理界面 |
| GET | `/api/health` | 运行模式 / 健康与组件状态（`components` 含 `contract_version`、实际生效 `impls`、`contracts`、`available`、`capabilities`、`errors`；`plugins` 含第三方路由 `routes`/`errors` 与事件订阅 `event_subscribers`/`event_errors`；`pets` 含 `available`/`enabled`/`resolver`/`observations`/`emitted`/`resolver_errors`/`last_error`；`zones` 含 `available`/`zones`/`bindings`/`states`/`error`/`roi_enabled`/`rule_state_persist`；`sensors` 含 `available`/`enabled`/`fusion_enabled`/`repository_error`/`states`/`events`/`ingested`/`stale`/`emitted`/`fusion_forced`/`last_error`/`last_ingest_ts`/`mqtt`；`home_assistant` 含 `discovery` 与 `notify` 统计）/ 预览与存储录制状态 / VLM 队列 / 版本 |
| GET | `/api/health/alerts` | 健康告警（摄像头离线/画面卡死/VLM 不可达/磁盘水位） |
| GET | `/api/plugins` | 已挂载的第三方插件路由与前端面板清单（`camwatch.routes` entry_points，挂载前缀 `/api/plugins/<name>`） |
| GET | `/api/camera-control/drivers` | 已加载的包内与外部云台控制驱动清单；`GET /api/camera-control/cameras/{camera_id}` 查询该摄像头匹配驱动/能力/状态，`POST .../move\|stop\|presets\|home` 下发控制 |
| GET | `/api/status` | 各摄像头运行状态（含 per-rule、VLM 队列、通知策略态） |
| GET | `/api/meta/defaults` | 新建规则默认 VLM 契约/提示词与预置规则 id 列表（来源 `rule_specs.py`） |
| GET | `/api/schema/rules` | 规则字段元数据（类型/边界/联动 + 预置规则 + 默认契约） |
| GET / PUT | `/api/dashboard` | 综合监控看板摄像头列表（最多 9 路）/ 保存 |
| POST | `/api/pipeline/sync` | 手动同步配置 |
| POST | `/api/admin/components/reload` | 热重载已装配组件实现（`impls` 按 kind 指定字符串/列表，`kinds` 可限定范围；失败 400 且旧组件不变） |
| GET / POST | `/api/spaces` | 空间列表 / 创建 |
| PUT / DELETE | `/api/spaces/{id}` | 更新 / 删除空间（仍有关联摄像头时返回 400） |
| GET / POST | `/api/cameras` | 摄像头列表 / 创建 |
| PUT / DELETE | `/api/cameras/{id}` | 更新 / 删除摄像头（删除级联清理事件/标注/漏报/证据图/片段/冷却） |
| POST | `/api/cameras/{id}/probe` | 测试拉流（返回宽高/帧率） |
| GET | `/api/cameras/{id}/snapshot` | 实时预览快照（JPEG） |
| POST | `/api/cameras/{id}/start` | 启动管道 |
| POST | `/api/cameras/{id}/stop` | 停止管道 |
| POST | `/api/cameras/{id}/reset-cooldown` | 重置该摄像头全部规则冷却 |
| POST | `/api/cameras/{id}/rules/{rule_id}/reset-cooldown` | 立即重置指定事件冷却（清内存与库记录，回到巡检） |
| POST | `/api/onvif/discover` | 匿名扫描网段内 ONVIF 设备 |
| POST | `/api/onvif/device-info` | 带鉴权读取并缓存 ONVIF 设备信息 |
| POST | `/api/onvif/stream-uri` | 鉴权获取指定 ONVIF 设备的 RTSP 流地址 |
| GET / POST | `/api/rules` | 规则列表 / 创建 |
| PUT / DELETE | `/api/rules/{id}` | 更新 / 删除规则 |
| GET | `/api/incidents?camera_id=&limit=200` | 事件列表（`limit` 1～1000） |
| GET | `/api/incidents/search` | 事件分页筛选（摄像头/空间/规则/类型/级别/标注/复核态/时间范围） |
| GET | `/api/incidents/export.csv` | 事件导出（CSV） |
| PATCH | `/api/incidents/{id}/note` | 更新事件备注 |
| PATCH | `/api/incidents/{id}/annotation` | 人工标注（确认/误报/忽略/待复核，带历史时间线） |
| GET | `/api/incidents/{id}/annotations` | 标注历史时间线 |
| GET | `/api/incidents/{id}/frame` | 事件证据图（JPEG） |
| GET | `/api/incidents/{id}/clip` | 事件录像片段（支持 Range 206 回放） |
| POST | `/api/incidents/batch-annotate` | 批量标注 |
| POST | `/api/incidents/batch-delete` | 按 id 批量删除并清理证据图/片段 |
| DELETE | `/api/incidents` | 清空全部事件（清理证据图及 clips_dir 下全部回放片段） |
| DELETE | `/api/incidents/{id}` | 删除事件（同步清理证据图/片段/标注） |
| POST / GET | `/api/evaluation/miss-reports` | 新增 / 查询漏报与负样本区间报告 |
| DELETE | `/api/evaluation/miss-reports/{report_id}` | 删除指定漏报报告 |
| GET | `/api/evaluation/summary` | 分层评估汇总（流式遍历，不一次性载入全部事件） |
| GET | `/api/evaluation/export` | 评估集导出（csv/jsonl） |
| GET / POST | `/api/faces` | 家人库（姓名 → 有效照片数；`library_capable` 表示组件是否支持管理）/ 录入家人（JSON：`name` + `image_b64`） |
| GET / DELETE | `/api/faces/photo/{name}/{filename}` | 读取 / 删除家人照片（删除文件不依赖管理能力） |
| POST | `/api/faces/reload` | 从目录重建人脸索引（组件不支持管理能力时 501） |
| PUT | `/api/faces/rename` | 重命名家人（组件不支持管理能力时 501） |
| DELETE | `/api/faces/person/{name}` | 删除家人及其照片（组件不支持管理能力时 501） |
| GET / POST | `/api/pets` | 宠物档案列表（可选 `?space_id=`）/ 新建（`space_id` 须存在，同空间+物种+`reid_key` 唯一） |
| PUT / DELETE | `/api/pets/{pet_id}` | 局部更新（空间/物种/`reid_key` 变更清空该宠物状态、保留事件）/ 删除（级联清理状态与事件） |
| POST | `/api/pets/{pet_id}/reset` | 重置该宠物状态为 `unknown` 并清空状态记录（保留事件） |
| GET | `/api/pets/status` | 宠物状态列表（可选 `?space_id=`，含状态、最后见到摄像头/时间、`elapsed_s`、生效阈值、说明、`cooldown_warnings` 冷却与阈值冲突提示） |
| GET | `/api/pets/events` | 宠物状态事件（`pet_lost`/`pet_returned`，支持 `pet_id`/`space_id`/`limit` 1~500，默认 100） |
| POST | `/api/pets/observe` | 手动/外部观测（`space_id` 或 `camera_id` 至少一个，二者同时给出须一致；返回触发的事件列表） |
| POST | `/api/pets/evaluate` | 立即结算所有宠物超时（返回触发的事件列表与评估时间） |
| GET / POST | `/api/zones` | 区域列表（可选 `?space_id=`）/ 新建（空间须存在、同空间名称唯一） |
| PUT / DELETE | `/api/zones/{zone_id}` | 局部更新（已绑定时不可改所属空间）/ 删除（级联清理绑定与状态） |
| GET / POST | `/api/zone-bindings` | 区域绑定列表（可选 `zone_id`/`camera_id`/`rule_id`）/ 新建（区域、摄像头、规则须存在且同空间，一路一规则仅一个） |
| PUT / DELETE | `/api/zone-bindings/{binding_id}` | 局部更新（改绑清理旧状态）/ 删除（清理对应规则状态） |
| GET | `/api/zone-states` | schedule 规则持久化状态列表（可选 `?camera_id=`） |
| DELETE | `/api/zone-states/{camera_id}/{rule_id}` | 清除规则持久化状态并同步清空运行中 worker 的内存 `last_verdict` |
| GET / POST | `/api/sensors/events` | 传感器读数历史（可选 `space_id`/`zone_id`/`sensor_id`/`kind`/`limit` 1~1000，默认 100，按时间倒序）/ 上报读数（字段校验失败 422，空间/区域引用或类型不匹配 400，迟到读数 `stale=true` 仅留历史不派发） |
| GET | `/api/sensors/states` | 传感器最新状态列表（可选 `space_id`/`zone_id`/`kind`，按更新时间倒序） |
| DELETE | `/api/sensors/states/{space_id}/{sensor_id}` | 删除传感器最新状态（保留历史读数）并同步清空运行中 worker 的传感器上下文 |
| POST | `/api/ha/discovery/refresh` | Home Assistant MQTT Discovery 全量重发实体/状态并清理失效 retained 主题（未启用 400；未连接或发布失败 503） |

`PUT` 为局部更新：只覆盖请求中出现的字段，`id`、`created_at` 不可修改。

---

## 10. 自测与验收

所有用例只用 stub 与合成流，**不需要摄像头、不需要模型权重**：

```bash
cd app
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy camwatch
.venv/bin/python -m pytest -q --cov --cov-report=term-missing   # 覆盖率基线 90.9%，CI 门禁 --cov-fail-under=89
# 当前基线（2026-12-25）：607 collected, 606 passed, 1 skipped（需要真实 MQTT broker 的 --live 用例；examples 示例插件已真装；本机无 node 时前端语法用例会额外跳过）
# 或指定文件：
.venv/bin/python -m pytest -q tests/test_pipeline.py tests/test_pose_face.py \
  tests/test_prefetch_roi.py tests/test_recording.py tests/test_notify_policy.py \
  tests/test_search_eval.py tests/test_api.py tests/test_p0_p1_fixes.py tests/test_pets.py tests/test_zones.py tests/test_sensors.py tests/test_ha_integration.py
```

**链路验证顺序**（真实模式）：

1. **流**：摄像头管理 → 测试流，返回连接正常与分辨率。
2. **取帧**：运行状态采样帧数增长。
3. **YOLO**：人/宠物入镜，YOLO 命中数增长。
4. **VLM**：命中后 VLM 调用数增长；若前 3 步正常、此步不动，优先查 VLM 地址/模型名与 Ollama 日志。
5. **事件**：事件记录出现结果，置信度符合阈值；开启 `save_evidence` 可看证据图。

**验收参考指标**（来自 P1 文档，需按自家真实样本实测）：摔倒召回 ≥85%、摔倒误报 ≤0.5 次/路·天、端到端延迟 P95 ≤15s；陌生人误报 ≤0.2 次/路·天、检出 ≥80%；VLM 调用量相比 P0 下降 ≥70%。**达不到不建议上生产**——当前摔倒配置只适合"辅助提醒"，不能当唯一跌倒报警器。

---

## 11. 常见问题排查

| 现象 | 优先检查 |
|---|---|
| 取到的帧总是几秒前 | 已设 TCP + nobuffer + `CAP_PROP_BUFFERSIZE=1` 并在取帧前丢积压帧；仍延迟则调小 `active_interval_s` |
| 测试流卡很久 / 打不开流 | OpenCV 无硬超时；先用 ffprobe 验证地址，再查防火墙/IP/账号密码/码流路径；密码特殊字符要 URL 编码；H.265 不兼容则切 H.264/子码流 |
| MediaMTX 收不到推流 | 摄像头是否支持主动推流；目标 IP 是否为 camwatch 主机；路径是否与 `ingest_path` 一致；8554 防火墙 |
| YOLO 首次很慢/报错 | 正在下载 `yolov8n.pt`；离线环境手动放权重；CPU 推理慢 |
| 一直 `idle`，YOLO 不命中 | 画面确实没目标；`trigger_classes` 与模型类别名不一致；`object_min_confidence` 太高；目标太小/画面太暗 |
| 有人但没告警 | 看运行状态 `message`："未检出人脸""家人库为空""姿态未倒地"都会写明，比翻日志快 |
| VLM 调用报 400 "exceeds the available context size" / `400003` | 帧数 × 每图 token 超过模型上下文。客户端按模型配置预算在提交前自动裁帧，收到超限 400 会帧数减半重试（`CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES` 次）；仍反复出现时把 `CAMWATCH_VLM_TOKENS_PER_IMAGE` 调大（估小是主因，qwen2.5vl 建议 2000）、减小 `vlm_max_frames`，或确认模型实际上下文确为所配 `CONTEXT`（Ollama 侧要调大 num_ctx 才可提高） |
| VLM 调用超时（读超时） | 模型太大/内存不足；`CAMWATCH_VLM_TIMEOUT` 调到 180 以上；换小模型；减少 `vlm_max_frames` |
| VLM 返回非 JSON | 应用默认不发送 `response_format`（TokenHub 等网关会回 `400006`），靠宽松解析兜底；先看日志里的 `raw=` 是否含可解析 JSON 对象。本地 Ollama 可设 `CAMWATCH_VLM_RESPONSE_FORMAT=1` 强制 JSON 模式；仍异常则检查 prompt / 换更遵循指令的模型 |
| 家人被判成陌生人 | 优先补 3~5 张侧脸/远景/不同光线照片（`/api/faces` 支持一次多张）、改善机位让脸更大；`CAMWATCH_FACE_VOTE_FRAMES≥2` 让单帧远景误判被投票挡下；按 `calibrate_face_threshold.py` 结果调 `CAMWATCH_FACE_UNKNOWN_BAND`，最后才考虑调低阈值（如 0.38）；`/api/faces/reload` 重建索引 |
| 姿态模型太慢 | `CAMWATCH_POSE_ENABLED=0` 退回 P0；或换 `yolov8n-pose.pt` + `CAMWATCH_FRAME_WIDTH=480` |
| 改了 `.env` 没效果 | 需重启应用；检查是否有同名 shell 环境变量覆盖（`.env` 只在变量未设置时生效）；相对路径是否基于正确工作目录 |
| 修改配置后管道没更新 | 保存时应自动同步；点"同步管道配置"或 `/api/pipeline/sync`；仍不行就重启 |
| 本地摄像头打不开（device） | macOS 需在"系统设置 → 隐私与安全性 → 摄像头"给终端/Python 授权 |
| 页面打不开 | 应用是否启动成功；`CAMWATCH_PORT` 是否改过；macOS 防火墙/局域网隔离 |
| 误删数据恢复 | 备份 `CAMWATCH_DB` 指定的 SQLite 文件即可 |

终端输出是主要排错入口。后台运行时日志位置见部署指南的 launchd 配置。

---

## 12. 安全与隐私

- camwatch 默认只监听 `127.0.0.1`。**默认开启登录鉴权（方案 A）**：未登录访问首页会跳转到独立登录页 `/login`；首次启动自动创建管理员 `admin / admin`，首次登录强制修改密码（至少 8 位、不能与用户名相同）；之后浏览器走 HttpOnly + SameSite=Lax 会话 Cookie，写请求自动附带 `X-CSRF-Token`，会话默认 24 小时有效（`CAMWATCH_SESSION_TTL_S` 可调，0=不过期）。全部 `/api`（除 `/api/health` 与 `/api/auth/login|me|logout`）与 API 文档都需登录。curl/脚本可用 `Authorization: Bearer <CAMWATCH_API_TOKEN>`（兼容 `X-API-Key`）免登录调用且免 CSRF。忘记管理员密码可在 `app/` 下执行 `.venv/bin/python scripts/reset_admin_password.py` 重置回 `admin/admin`（恢复强制改密、解除锁定、吊销旧会话）。当前为单管理员、无角色权限与 HTTPS；需要局域网/外网访问时请配合 `CAMWATCH_HOST` 与 VPN/HTTPS 反向代理，**不要直接裸露 8080**；MediaMTX 的 HLS(8888)/RTSP(8554) 默认匿名可读，需另行加固。
- `.env` 含 RTSP 密码 / VLM Key，不要提交 Git；仓库已有 `.env.example` 供参考。
- 本地 Ollama 让截图不出户；云端 VLM 会把图发到第三方，家庭场景优先本地。
- 卫生间建议只开摔倒/漏水规则，不要开陌生人等 VLM 描述类规则。
- 定期备份 `data/camwatch.db` 和 `.env`。
- 应用默认只录**事件片段**（触发前后各若干秒，写入 `CAMWATCH_CLIPS_DIR`，按保留天数/总量自动清理），不做 7×24 连续录像；需要连续录像时在 MediaMTX 开启并务必设 `recordDeleteAfter` 保留时长（见 MediaMTX 指南）。

---

## 13. 相关文档索引

| 文档 | 内容 |
|---|---|
| `README.md` | 精简入口页：快速开始、功能与边界速览、目录结构、文档索引 |
| `docs/REAL_MODE_SETUP.md` | 真实模式从零部署（安装、RTSP、Ollama、界面初始化、launchd 自启、检查清单） |
| `docs/MEDIAMTX_GUIDE.md` | MediaMTX 推流/拉流、账号权限、Docker、录像、排错 |
| `docs/OVERVIEW_AND_DEPLOY.md` | **统一项目总览、功能状态、部署与运维（现行口径）** |
| `docs/PLUGIN_DEVELOPMENT.md` | 插件开发指南：公开契约与版本、十类扩展点、生命周期与许可 |
| `docs/USAGE.md` | 本机操作速查：启停脚本、本地视频推流、emqx 告警订阅 |

> 说明：早期文档中的"预置规则参数"为示例值，与代码略有出入；代码初始默认值以 `camwatch/rule_specs.py` 的 `PRESET_RULES` 为唯一事实来源（`camwatch/db.py` 的 `_default_rules()` 仅负责载入，见本文 [6.6](#66-预置的-5-类规则代码实际默认值)）。
