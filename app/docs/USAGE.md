# camwatch 本机操作速查（启停 / 推流 / 告警订阅）

> **定位**：本文只负责本机一键脚本、本地视频推流与 emqx 告警订阅的实际操作。
> 安装方式（含 `pyproject.toml` / `pip install -e .` / extras / 组件扩展接缝）、参数与配置口径见
> [`USER_GUIDE.md`](USER_GUIDE.md)（§4.1、§4.6、§8）与 [`OVERVIEW_AND_DEPLOY.md`](OVERVIEW_AND_DEPLOY.md)（§6.1、§10）；
> 界面字段见 [`USER_GUIDE.md` §5](USER_GUIDE.md#5-管理界面使用)，通用排错见 [§11](USER_GUIDE.md#11-常见问题排查)。
> 下文 `cd app` 默认在仓库根目录 `home-monitor` 下执行；若在其他位置，换成实际 `app/` 路径。

> 环境前提（本机已具备）：
> - macOS + Docker（mediamtx、emqx 两个容器已存在；**容器名随机生成，重启/重建后会变**，脚本按镜像名 + 端口自动探测）
> - Python 3.11/3.12 的 `app/.venv`（依赖已装，勿用 3.13）
> - `ffmpeg`（推流用）、`nc`（端口探测用）
> - 无真实摄像头时，用本地视频推流到 mediamtx 代替

---

## 目录

1. [本机环境与端口](#1-本机环境与端口)
2. [服务启动（两种方式，二选一）](#2-服务启动两种方式二选一)
3. [推流控制与更换视频](#3-推流控制与更换视频)
4. [告警外部对接（emqx 总线）](#4-告警外部对接emqx-总线)
5. [停止与清理](#5-停止与清理)
6. [本机排错补充](#6-本机排错补充)
7. [关键地址与脚本速记](#7-关键地址与脚本速记)

---

## 1. 本机环境与端口

### 1.1 本机 `.env` 关键项

本机容器端口与默认值不同，`.env` 需按实际映射设置（通用配置项说明见 [`USER_GUIDE.md` §8](USER_GUIDE.md#8-完整配置项参考)）：

```ini
CAMWATCH_MEDIA_RTSP_BASE=rtsp://127.0.0.1:58554   # mediamtx RTSP（默认 8554，本机映射成 58554）
CAMWATCH_MQTT_ENABLED=1
CAMWATCH_MQTT_HOST=127.0.0.1
CAMWATCH_MQTT_PORT=60102                          # emqx MQTT（默认 1883，本机映射成 60102）
CAMWATCH_HOST=127.0.0.1
CAMWATCH_PORT=8080
```

> 换机器时按实际 docker 端口映射改这两处。查看映射：
> ```bash
> docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}' | grep -E 'mediamtx|emqx'
> ```
> 端口不是 58554/60102 时，也可用 `CAMWATCH_RTSP_PORT` / `CAMWATCH_MQTT_PORT` 环境变量覆盖一键脚本的默认值。

### 1.2 确认容器

```bash
# 容器名随机，按镜像名找（不要按名字找，重启后会变）
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' | grep -E 'mediamtx|emqx'
# 应看到两个容器都是 Up。若没启动（把 <mediamtx容器名> / <emqx容器名> 换成上面查到的名字）：
docker start <mediamtx容器名> <emqx容器名>
```

> 一键脚本会自动探测并 `docker start` 这两个容器（前提是容器已存在），探测顺序：镜像含 mediamtx/emqx → 宿主机端口 58554/60102。也可显式指定：`CAMWATCH_MEDIAMTX_CONTAINER=<名字> CAMWATCH_EMQX_CONTAINER=<名字> ./scripts/start_all.sh`。若容器不存在，需先按 `docs/MEDIAMTX_GUIDE.md` 创建。

### 1.3 验证测试视频

```bash
ls -lh /Users/chunliu/work/github/video/fall_mix_demo.mp4
# 默认视频：约 70 秒 / 1280x720 / 30fps（无人前奏 + 3 次间隔摔倒）
```

默认推流视频为 `fall_mix_demo.mp4`：由 `fall_mix_input.mp4`（9 次跌倒、几乎全程有人）重新剪辑而成，结构为「12 秒无人空房间 → 摔倒 → 长空房间隔 → 摔倒 → 长空房间隔 → 摔倒 → 无人收尾」。目的是能清楚区分两种采样状态：无人时巡检期低频采样（无 YOLO 命中），有人摔倒时切到高频加密采样 + 姿态门控 + VLM + 冷却。原片 `fall_mix_input.mp4` 保留，可用于密集跌倒压力测试。统一视频目录里还有几个可选片段：

| 文件 | 规格 | 用途 |
|---|---|---|
| `fall_mix_demo.mp4` | 1280×720 / 30fps / 70s | **默认**；无人前奏 + 3 次间隔摔倒，演示巡检/加密采样区别 |
| `fall_mix_input.mp4` | 1280×720 / 30fps / 55s | 原始密集样本（9 次跌倒），压力测试用 |
| `ice_3min.mp4` | 1280×720 / 25fps / 180s | 长时间推流稳定性、采样/冷却节奏、重复告警压制 |
| `store-aisle-detection.mp4` | 720×404 / ~60fps / 65s | 固定监控视角的 person / 陌生人规则 |
| `people_small.mp4` | 640×360 / 15fps / 12s | 低分辨率快速联调（旧默认） |

`fall_mix_input.mp4` 的跌倒标注时间点见 `video/README.md`（按片内秒数）；`fall_mix_demo.mp4` 中 3 次摔倒分别从成片约第 14s、38s、60s 开始。

---

## 2. 服务启动（两种方式，二选一）

两种方式的最终效果一样：跑起 mediamtx（媒体中转）+ emqx（消息总线）+ ffmpeg 推流 + camwatch 应用。**日常推荐方式一**。界面初始化顺序与字段说明见 [`USER_GUIDE.md`](USER_GUIDE.md#5-管理界面使用)。

### 方式一：一键启动（推荐）

一条命令拉起依赖容器并启动应用。**推流默认关闭**，需要本地视频推流时显式加 `--push`（播一遍）或 `--loop`（循环推流）。

```bash
cd app

# 真实模式（不推流，使用 .env 里已配置的摄像头/外部推流）
./scripts/start_all.sh

# 真实模式 + 本地视频推流（用视频模拟摄像头，播一遍）
./scripts/start_all.sh --push
```

启用推流（`--push` / `--loop`）时你会看到分四步的进度输出：

```
=== 1/4 依赖体检 ===
[OK] docker 已安装
[OK] ffmpeg 已安装
[OK] Python venv 就绪
[OK] .env 已存在
[OK] 推流视频存在: .../data/test_videos/fall_mix_input.mp4 (12M)，循环: 否
=== 2/4 媒体与消息容器 ===
[OK] emqx 容器运行中 (emqx10)
[OK] MQTT 端口 60102 可连接
[OK] mediamtx 容器运行中 (amazing_sutherland，RTSP 宿主端口 58554)   # 容器名以实际为准
[OK] RTSP 端口 58554 可连接
=== 3/4 视频推流 ===
[OK] 后台推流: ... -> rtsp://127.0.0.1:58554/cam_front_door
[OK] 推流进程已启动
[OK] 拉流验证通过
=== 4/4 启动 camwatch 应用 ===
[OK] 真实模式：读取 .env 配置
[OK] 一切就绪，打开管理界面： http://localhost:8080
```

看到 `一切就绪` 后，浏览器打开 **http://localhost:8080** 即可。

#### 常用变体

```bash
# 演示模式：不需要视频/容器/模型，用合成源跑通链路（最快熟悉界面）
./scripts/start_all.sh --stub

# 启用本地视频推流（默认不推流；不带 --loop 时只播一遍，播完流断开）
./scripts/start_all.sh --push

# 换一个视频推流：纯文件名会在统一视频目录下查找（配合 --push / --loop）
./scripts/start_all.sh --push --video ice_3min.mp4

# 也可以用绝对路径指定任意视频
./scripts/start_all.sh --push --video /path/to/your_camera.mp4

# 换推流路径（对应界面摄像头的 ingest_path，配合 --push / --loop）
./scripts/start_all.sh --push --path cam_backyard

# 推流并无限循环（--loop 隐含 --push；演示要反复触发告警时用）
./scripts/start_all.sh --loop

# 等价写法：显式同时写 --push --loop
./scripts/start_all.sh --push --loop

# 显式关闭推流（默认即关闭，保留用于覆盖配置）
./scripts/start_all.sh --no-push

# 不接 MQTT（没有 emqx 时）
./scripts/start_all.sh --no-broker

# 换应用端口
./scripts/start_all.sh --port 9000

# 只体检，不启动任何服务（确认环境是否就绪）
./scripts/start_all.sh --check
```

参数可以组合，例如 `--push --video ice_3min.mp4 --path cam2 --port 9000`。`--video` / `--path` 本身不开启推流，需配合 `--push` 或 `--loop`；`--video` 既接受纯文件名（自动在统一视频目录 `data/test_videos` 或 `CAMWATCH_VIDEO_DIR` 下查找），也接受绝对路径；完整列表见 `./scripts/start_all.sh --help`。

`--push` 与 `--loop` 只决定 `start_all.sh` 启动时是否附带推流：`--push` 推一遍，`--loop` 隐含 `--push` 并循环（`--push --loop` 与 `--loop` 等价）。**单独控制推流不受影响**：`./scripts/push_ctl.sh`、`./scripts/push_to_mediamtx.sh` 仍可独立推流/停推，默认推流与循环行为保持不变（默认播一遍，`--loop` 或 `PUSH_LOOP=1` 循环）；`start_all.sh` 默认不推流也不会停止你手动启动的推流进程。

#### 停止

在启动脚本的终端按 **Ctrl+C**，脚本会自动关闭应用和它启动的推流进程。若异常退出遗留进程，用 `./scripts/stop_all.sh` 兜底（第 5 节）。

---

### 方式二：手动一步步启动

适合需要分别控制每一层、或排查问题时使用。打开 **4 个终端**，按顺序执行。

#### 步骤 1：启动容器

```bash
# 容器名换成 docker ps 里查到的实际名字（随机生成，重启后会变）
docker start <mediamtx容器名> <emqx容器名>
# 验证
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}' | grep -E 'mediamtx|emqx'
```

两个容器都应显示 `Up`。

#### 步骤 2：启动视频推流（终端 2）

```bash
cd app
./scripts/push_to_mediamtx.sh fall_mix_demo.mp4 cam_front_door 58554
```

它会持续推流（前台运行，日志滚动），保持这个终端不要关。含义：

```
用法: push_to_mediamtx.sh <视频> <推流路径> <RTSP端口>
                          └可省略┘  └─可省略──┘ └─可省略─┘
省略时默认: fall_mix_demo.mp4 / cam_front_door / 58554
```

`<视频>` 可写纯文件名（在统一视频目录下查找），也可写绝对路径；后两个参数省略时分别用 `cam_front_door` 和 `58554`。

#### 步骤 3：验证拉流（终端 3，可选但建议）

```bash
cd app
./scripts/probe_stream.sh
# 预期输出：
# 拉流: rtsp://127.0.0.1:58554/cam_front_door
# 已连接: 1280x720（默认视频；若换成 people_small.mp4 则为 640x360）
# 5 次取帧成功 5 次, 耗时 0.13s
```

看到 `5 次取帧成功` 说明媒体链路通了。若失败，先确认步骤 2 的推流终端还在运行。

#### 步骤 4：启动应用（终端 4）

```bash
cd app

# 真实模式
.venv/bin/python -m camwatch.cli --port 8080

# 或演示模式（无需视频/模型）：CAMWATCH_STUB=1 .venv/bin/python -m camwatch.cli
```

启动前可先自检：`CAMWATCH_STUB=0 .venv/bin/python -m camwatch.cli --check`（打印配置、依赖、姿态/人脸组件真实可用性与 VLM 服务可达性，不启动；VLM 不可达时会明确告警并返回非 0）。

启动后打开 **http://localhost:8080**。

#### 手动停止

- 终端 4（应用）：Ctrl+C
- 终端 2（推流）：Ctrl+C
- 容器：`docker stop <mediamtx容器名> <emqx容器名>`（可选，通常保持运行）

---

## 3. 推流控制与更换视频

统一视频目录是 `/Users/chunliu/work/github/video/`。真实摄像头接入与拉流地址修改见 [`USER_GUIDE.md` §4.3](USER_GUIDE.md#43-视频源接入二选一)。

### 3.1 独立推流开关（不影响应用与容器）

```bash
cd app
./scripts/push_ctl.sh            # 无参数 = 一键切换：在推就停，没推就启动
./scripts/push_ctl.sh start      # 启动推流
./scripts/push_ctl.sh stop       # 停止推流
./scripts/push_ctl.sh status     # 查看状态（含拉流实测）
./scripts/push_ctl.sh restart    # 重启推流

# 临时换视频/换路径（不启动整套应用）：
PUSH_VIDEO=ice_3min.mp4 PUSH_PATH=cam2 ./scripts/push_ctl.sh start
# 同样支持绝对路径：PUSH_VIDEO=/path/to/your_camera.mp4 ...
# 循环重播（默认只播一遍）：PUSH_LOOP=1 ./scripts/push_ctl.sh start
# 也可直接前台运行：./scripts/push_to_mediamtx.sh ice_3min.mp4 cam2 58554 --loop
```

这是管理"模拟摄像头推流"的**独立开关**：只控制 ffmpeg 推流，不动 camwatch 应用和容器。日常最常用的是无参数 `./scripts/push_ctl.sh` 一键切换。它和 `push_to_mediamtx.sh` 都不依赖 `start_all.sh` 是否带 `--push` / `--loop`，可随时单独推流或停止。

### 3.2 启动时换视频 / 手动重推

**方式一（一股脑启动整套，含推流）**：启动时用 `--video` 指定，同时可用 `--path` 换路径：

```bash
cd app
./scripts/start_all.sh --push --video ice_3min.mp4 --path cam2
```

**方式二（手动）**：停掉旧推流，重新推：

```bash
# 停旧推流
pkill -f "rtsp://127.0.0.1:58554/cam_" ; pkill -f "push_to_mediamtx.sh"

# 推新视频
cd app
./scripts/push_to_mediamtx.sh ice_3min.mp4 cam_front_door 58554
```

**如果只有大视频，先裁成小片段**（省资源、推流更稳）：

```bash
ffmpeg -v error -ss 0 -t 12 -i 原始大视频.mp4 \
  -vf "scale=640:360" -r 15 -c:v libx264 -preset fast -crf 28 \
  -pix_fmt yuv420p -an -y /Users/chunliu/work/github/video/other.mp4
```

> 换了路径名（如 `cam2`）时，记得在界面摄像头表单里把 `ingest_path` 改成相同的值，否则拉不到流。

---

## 4. 告警外部对接（emqx 总线）

事件落库后会通过 `on_incident` 回调发布到 MQTT。当前已实现并验证：主题 `camwatch/incident/<camera_id>/<incident_type>`，payload 是结构化 JSON（含标题、置信度、证据判断依据 `gates`）。

### 4.1 推荐架构：以 emqx 为告警总线

本机 emqx（`emqx10`，MQTT 端口 60102）就是天然的告警总线。所有告警先发到 emqx，下游按需订阅，应用和下游完全解耦：

```
camwatch ──MQTT──> emqx(broker) ──┬──> Home Assistant（智能家居联动）
                                  ├──> Node-RED / n8n（规则编排→微信/钉钉/邮件）
                                  ├──> 自建订阅脚本（存库/二次分析）
                                  └──> emqx neuron（对接 PLC / 工业传感器融合）
```

**为什么推荐 MQTT 而不是应用直连各系统**：应用只管发、下游各自订阅，加一个新告警渠道不用改应用代码；emqx 本身支持认证、ACL、桥接、数据持久化，生产用更稳。

### 4.2 立即验证：用命令行订阅告警

```bash
cd app
timeout 40 .venv/bin/python -c "
import paho.mqtt.client as mqtt, time, json
c=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='my-listener')
def on_connect(cl,ud,fl,rc,*a): cl.subscribe('camwatch/incident/#', qos=1); print('已订阅')
def on_message(cl,ud,m):
    d=json.loads(m.payload.decode())
    print(m.topic, '->', d.get('title'), 'conf=', d.get('evidence',{}).get('confidence'))
c.on_connect=on_connect; c.on_message=on_message
c.connect_async('127.0.0.1',60102,30); c.loop_start()
time.sleep(35); c.loop_stop(); c.disconnect()
"
```

在另一个终端用 `--stub` 启动应用，会看到类似：

```
已订阅
camwatch/incident/9b1ce76bdc98/stranger -> 陌生人：... conf= 0.92
camwatch/incident/9b1ce76bdc98/fall -> 摔倒：... conf= 0.92
```

### 4.3 各下游对接建议

| 目标 | 方式 | 说明 |
|---|---|---|
| **Home Assistant** | MQTT 集成 | HA 里加 MQTT broker 指向 `127.0.0.1:60102`，订阅 `camwatch/incident/#`；用自动化触发推送/声光报警/开灯。最省事，隐私数据不出户 |
| **微信 / 企业微信 / 钉钉 / 飞书** | Node-RED 或 n8n 中转 | 订阅 emqx 主题 → 判断告警级别 → 调各平台 Webhook/机器人。模板化、免写代码（低代码） |
| **邮件 / 短信** | 自建 Python 订阅脚本 | 用 `paho-mqtt` 订阅 → 调 SMTP / 短信网关 API；可加静默时段、告警去重升级 |
| **漏水/门磁等传感器融合** | emqx neuron | 工业网关容器已就绪（端口 17000），把 Modbus/OPC UA 传感器数据接入 emqx，与视觉事件在同一 broker 融合 |
| **自定义 HTTP 服务** | 应用内改回调 | 若坚持 HTTP 推送，可在 `camwatch/api/bootstrap.py` 的 `on_incident` 装配处加一个 `httpx.post(webhook_url, json=payload)` 的回调（项目已依赖 httpx），或安装实现 `camwatch.plugins.Notifier` 的插件包 |

### 4.4 告警配置开关与降噪

```ini
CAMWATCH_MQTT_ENABLED=1                    # 0 关闭通知
CAMWATCH_MQTT_HOST=127.0.0.1
CAMWATCH_MQTT_PORT=60102
CAMWATCH_MQTT_USERNAME=                    # emqx 当前允许匿名；生产建议建账号
CAMWATCH_MQTT_PASSWORD=
CAMWATCH_MQTT_TOPIC_PREFIX=camwatch/incident
CAMWATCH_MQTT_QOS=1
```

> 生产提示：emqx 当前是匿名连接（已实测 return code=0）。正式用建议在 emqx 建专用账号、开启认证与 ACL，只允许 camwatch 发布到 `camwatch/#`、下游只读订阅，避免未授权设备灌消息。

仅排查视频解码问题、不想请求 VLM 时，可在 `app/.env` 设 `CAMWATCH_VLM_ENABLED=0` 并重启应用：YOLO、姿态/人脸初筛、加密采样和视频预取仍继续，但不生成事件，运行状态显示"VLM 调试跳过"；排查完改回 `1` 并重启（此开关不通过页面热更新）。

告警降噪建议：用规则里的 `cooldown_s`（默认 20 秒）防刷屏；提高 `object_min_confidence` / `confidence_threshold` 降误报；摔倒/陌生人已有 P1 初筛（姿态几何 / 人脸库），证据里 `gates` 字段记录判定依据，误报时可回看是几何判错还是 VLM 判错；也可在下游（如 Node-RED）加"N 分钟内同类告警合并"。规则参数详情见 [`USER_GUIDE.md` §6](USER_GUIDE.md#6-事件规则与采样参数)。

---

## 5. 停止与清理

```bash
cd app

# 正常停止：在 start_all.sh 终端按 Ctrl+C（自动关应用 + 推流）

# 异常退出遗留进程时，兜底清理：
./scripts/stop_all.sh

# 连带停止容器（可选）：
./scripts/stop_all.sh --containers
# 或单独：docker stop <mediamtx容器名> <emqx容器名>
```

`stop_all.sh` 只清理 camwatch 相关进程（应用 / uvicorn / 推到 `58554/cam_*` 的 ffmpeg），不会误杀其他 ffmpeg。

---

## 6. 本机排错补充

通用排错（界面打不开、测试流失败、VLM 报错、误报/漏报、家人库等）见 [`USER_GUIDE.md` §11](USER_GUIDE.md#11-常见问题排查)。以下为本机脚本/推流场景补充：

| 现象 | 检查 / 处理 |
|---|---|
| 推流脚本报 ffmpeg 错 | 确认视频文件存在、路径无中文空格问题；`./scripts/start_all.sh --check` 体检 |
| MQTT 收不到告警 | ① `.env` 的 `CAMWATCH_MQTT_ENABLED=1` ② 端口 `60102` ③ 用 [4.2](#42-立即验证用命令行订阅告警) 的脚本先用命令行订阅验证 broker |
| 跑一阵子画面出灰块/卡住 | 已内置自动重连：日志出现 `error while decoding MB` 后，健康判定会在巡检期重建连接。连接寿命按摄像头独立配置——管理页「摄像头 → 编辑 → 连接最大寿命（秒）」，默认 0（关闭周期重建，一直用同一条连接）、设为正数才按寿命周期重建；每路视频质量不同可分别调。`/api/status` 看 `stream_reconnects` / `stream_reconnect_reason` / `stream_opened_age_s` 确认是否在重连 |

---

## 7. 关键地址与脚本速记

| 项 | 值 |
|---|---|
| 管理界面 | http://localhost:8080 |
| 健康检查 | http://localhost:8080/api/health |
| mediamtx RTSP | `rtsp://127.0.0.1:58554/<路径>`（宿主 58554 / 容器 8554） |
| 默认推流路径 | `cam_front_door` |
| emqx MQTT | `127.0.0.1:60102`（匿名） |
| emqx Dashboard | http://localhost:60118 |
| emqx neuron | 17000 / 19081 |
| 告警主题 | `camwatch/incident/<camera_id>/<type>` |
| 统一视频目录 | `/Users/chunliu/work/github/video/` |
| 默认测试视频 | `fall_mix_demo.mp4`（可用 `--video` / `PUSH_VIDEO` 指定其它，支持文件名或绝对路径） |
| 应用目录 | `/Users/chunliu/work/github/home-monitor/app/` |
| 配置文件 | `app/.env` |
| 数据库 | `app/data/camwatch.db` |
| 推流日志 | `/Users/chunliu/work/github/video/push.log` |

### 一键脚本速记

```bash
# 整套启停（应用 + 容器检查 + 推流）
./scripts/start_all.sh                 # 真实模式，不推流
./scripts/start_all.sh --push          # 真实模式 + 视频推流（播一遍）
./scripts/start_all.sh --loop          # 真实模式 + 视频推流（循环，隐含 --push）
./scripts/start_all.sh --push --loop   # 同上（--push --loop 等价 --loop）
./scripts/start_all.sh --stub          # 演示模式
./scripts/start_all.sh --push --video ice_3min.mp4 --path cam2 --port 9000
./scripts/start_all.sh --check         # 体检
./scripts/stop_all.sh                  # 兜底清理

# 单独控制推流（只动 ffmpeg，不动应用/容器）
./scripts/push_ctl.sh                  # 一键切换（在推就停，没推就启）
./scripts/push_ctl.sh start|stop|status|restart
```
