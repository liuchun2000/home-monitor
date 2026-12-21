# camwatch 使用说明（从零到告警）

> **口径提示（2026-12-21）**：本文为历史专题/操作文档，部分内容可能滞后于代码。统一项目总览、功能状态与部署请以 [`OVERVIEW_AND_DEPLOY.md`](OVERVIEW_AND_DEPLOY.md) 为准。


本文是**照做版**：从启动服务、在界面配置、更换视频/摄像头，到把告警对接到外部系统，每一步都给出命令和预期结果。

> 环境前提（本机已具备，若换机器见下文「环境准备」）：
> - macOS + Docker（mediamtx、emqx 两个容器已存在；**容器名是随机生成的，重启/重建后会变**，脚本按镜像名+端口自动探测，无需改名）
> - Python 3.11 + 项目 venv `app/.venv`（依赖已装）
> - `ffmpeg`（推流用）、`nc`（端口探测用）
> - 无真实摄像头时，用公开视频推流到 mediamtx 代替摄像头

---

## 目录

1. [环境准备（首次/换机器）](#1-环境准备首次换机器)
2. [服务启动（两种方式，二选一）](#2-服务启动两种方式二选一)
   - [方式一：一键启动（推荐）](#方式一一键启动推荐)
   - [方式二：手动一步步启动](#方式二手动一步步启动)
3. [界面使用说明](#3-界面使用说明)
4. [更换视频地址](#4-更换视频地址)
5. [更换摄像头 / 接入真实摄像头](#5-更换摄像头--接入真实摄像头)
6. [告警外部对接（建议方式）](#6-告警外部对接建议方式)
7. [停止与清理](#7-停止与清理)
8. [常见问题排查](#8-常见问题排查)
9. [附录：关键地址与配置速查](#附录关键地址与配置速查)

---

## 1. 环境准备（首次/换机器）

本机已经装好，**日常使用可跳过本节**，直接从第 2 节开始。

### 1.1 一次性安装依赖

```bash
cd /Users/chunliu/work/github/home-monitor-co/app

# 用 Python 3.11 建 venv（不要用 3.13，固定的 numpy==1.26.4 兼容性存疑）
/opt/homebrew/bin/python3.11 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

# 生成配置（本机已有配好的 .env，若是新机器则复制模板后改端口）
cp .env.example .env
```

### 1.2 确认 `.env` 关键项

本机容器端口与默认值不同，`.env` 必须是：

```ini
CAMWATCH_MEDIA_RTSP_BASE=rtsp://127.0.0.1:58554   # mediamtx RTSP（默认 8554，本机映射成 58554）
CAMWATCH_MQTT_ENABLED=1
CAMWATCH_MQTT_HOST=127.0.0.1
CAMWATCH_MQTT_PORT=60102                          # emqx MQTT（默认 1883，本机映射成 60102）
CAMWATCH_HOST=127.0.0.1
CAMWATCH_PORT=8080
```

> 换机器时按你的实际 docker 端口映射改这两处。查看映射：
> ```bash
> docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}' | grep -E 'mediamtx|emqx'
> ```
> 端口不是 58554/60102 时，也可以用 `CAMWATCH_RTSP_PORT` / `CAMWATCH_MQTT_PORT` 环境变量覆盖一键脚本的默认值。

### 1.3 确认容器

```bash
# 容器名随机，按镜像名找（不要按名字找，重启后会变）
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' | grep -E 'mediamtx|emqx'
# 应看到两个容器都是 Up。若没启动（把 <mediamtx容器名> / <emqx容器名> 换成上面查到的名字）：
docker start <mediamtx容器名> <emqx容器名>
```

> 一键脚本会自动探测并 `docker start` 这两个容器（前提是容器已存在），探测顺序：镜像含 mediamtx/emqx → 宿主机端口 58554/60102。也可显式指定：`CAMWATCH_MEDIAMTX_CONTAINER=<名字> CAMWATCH_EMQX_CONTAINER=<名字> ./scripts/start_all.sh`。若容器不存在，需先按 `docs/MEDIAMTX_GUIDE.md` 创建。

### 1.4 验证测试视频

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

两种方式的最终效果一样：跑起 mediamtx（媒体中转）+ emqx（消息总线）+ ffmpeg 推流 + camwatch 应用。**日常推荐方式一**。

### 方式一：一键启动（推荐）

一条命令拉起依赖容器并启动应用。**推流默认关闭**，需要本地视频推流时显式加 `--push`（播一遍）或 `--loop`（循环推流）。

```bash
cd /Users/chunliu/work/github/home-monitor-co/app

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

在启动脚本的终端按 **Ctrl+C**，脚本会自动关闭应用和它启动的推流进程。若异常退出遗留进程，用 `./scripts/stop_all.sh` 兜底（第 7 节）。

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
cd /Users/chunliu/work/github/home-monitor-co/app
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
cd /Users/chunliu/work/github/home-monitor-co/app
./scripts/probe_stream.sh
# 预期输出：
# 拉流: rtsp://127.0.0.1:58554/cam_front_door
# 已连接: 1280x720（默认视频；若换成 people_small.mp4 则为 640x360）
# 5 次取帧成功 5 次, 耗时 0.13s
```

看到 `5 次取帧成功` 说明媒体链路通了。若失败，先确认步骤 2 的推流终端还在运行。

#### 步骤 4：启动应用（终端 4）

```bash
cd /Users/chunliu/work/github/home-monitor-co/app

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

## 3. 界面使用说明

浏览器打开 http://localhost:8080，左侧是 6 个导航页签。顶部的 `modeTag` 标签会显示当前是"演示模式"还是"真实模式"。

### 3.1 首屏初始化流程（照这个顺序做）

刚启动、数据库为空时，按下面顺序配置：

```
① 空间管理  →  新增一个空间（如"客厅"）
② 摄像头    →  新增摄像头，绑定空间、选来源类型、填地址、勾选事件规则
③ 摄像头列表 →  点"测试流"确认能拉到画面
④ 摄像头列表 →  点"启动"开启该摄像头的采样管道
⑤ 事件规则  →  （可选）调整采样周期 / VLM 提示词 / 阈值
⑥ 运行状态  →  观察管道状态与采样统计
⑦ 事件记录  →  查看 VLM 判定命中的事件与证据图
```

所有配置改动**保存即热更新**：修改摄像头或规则保存后，对应的运行管道会自动重建，无需重启应用。

### 3.2 各页签功能

| 页签 | 你能做什么 |
|---|---|
| **运行状态** | 看每个摄像头的管道当前状态（巡检中 / 触发中 / 送 VLM / 冷却中）、采样帧数、YOLO 命中次数、VLM 调用次数与失败次数/降级态；每行有「启动 / 停止」按钮；每 2 秒自动刷新 |
| **空间管理** | 新增 / 删除逻辑区域（客厅大门、楼梯、走廊、卧室…）；表单：名称 + 说明 |
| **摄像头** | 新增 / 测试流 / 启停 / 删除摄像头；见下方 3.3 字段说明 |
| **事件规则** | 查看预置的 5 类规则（摔倒、陌生人、宠物出现、窗户未关、漏水），点「编辑」改参数，点「+ 新建规则」加自定义规则；改完点「保存」即生效 |
| **事件记录** | 按摄像头筛选，查看命中事件的标题、类型、置信度、时间；点证据图可看当时画面 |
| **家人库** | 「录入家人」：填姓名 + 选正脸照片 → 上传并提取人脸；「重建索引」从目录刷新。这是"陌生人"规则排除家人的依据（演示模式下不可用） |

### 3.3 新增摄像头表单字段

| 字段 | 怎么填 |
|---|---|
| 名称 | 如"客厅-北"，仅用于显示 |
| 所属空间 | 从 3.1① 建好的空间里选 |
| 来源类型 | `mediamtx`（推流中转，本机模拟摄像头用这个）/ `direct`（摄像头自带 RTSP）/ `file`（本地视频）/ `device`（/dev/videoN） |
| 拉流地址 pull_url | mediamtx 模式可留空（自动拼）；direct 模式填完整 RTSP 地址 |
| 推流路径 ingest_path | mediamtx 模式填推流路径，如 `cam_front_door`；会自动拼出 `rtsp://127.0.0.1:58554/cam_front_door` |
| 启用的事件规则 | 勾选这个摄像头要跑哪些规则（如摔倒 + 陌生人） |

> 关键点：`source_type=mediamtx` 且 `pull_url` 留空、只填 `ingest_path` 时，界面会用 `.env` 的 `CAMWATCH_MEDIA_RTSP_BASE` + `ingest_path` 自动拼出拉流地址。所以改端口只需改 `.env`，不用逐个改摄像头。

### 3.4 演示模式下先看什么

用 `--stub` 启动时，即便没有摄像头和模型，系统也会用合成源自动产生事件。建议先看：

1. **运行状态**：采样帧数、YOLO 命中、VLM 调用持续增长
2. **事件记录**：会出现"摔倒""陌生人"事件，置信度约 0.92
3. 同时 MQTT 监听会收到消息（见第 6 节验证）

---

## 4. 更换视频地址

"更换视频"有两个层面：**换推流的视频文件**、或**换摄像头拉流地址**。

### 4.1 换本地推流视频（无真实摄像头）

统一视频目录是 `/Users/chunliu/work/github/video/`。

> **推流开关（单独控制，不影响应用与容器）**
>
> ```bash
> cd /Users/chunliu/work/github/home-monitor-co/app
> ./scripts/push_ctl.sh            # 无参数 = 一键切换：在推就停，没推就启动
> ./scripts/push_ctl.sh start      # 启动推流
> ./scripts/push_ctl.sh stop       # 停止推流
> ./scripts/push_ctl.sh status     # 查看状态（含拉流实测）
> ./scripts/push_ctl.sh restart    # 重启推流
>
> # 临时换视频/换路径（不启动整套应用）：
> PUSH_VIDEO=ice_3min.mp4 PUSH_PATH=cam2 ./scripts/push_ctl.sh start
> # 同样支持绝对路径：PUSH_VIDEO=/path/to/your_camera.mp4 ...
> # 循环重播（默认只播一遍）：PUSH_LOOP=1 ./scripts/push_ctl.sh start
> # 也可直接前台运行：./scripts/push_to_mediamtx.sh ice_3min.mp4 cam2 58554 --loop
> ```
>
> 这是管理"模拟摄像头推流"的**独立开关**：只控制 ffmpeg 推流，不动 camwatch 应用和容器。日常最常用的是无参数 `./scripts/push_ctl.sh` 一键切换。它和 `push_to_mediamtx.sh` 都不依赖 `start_all.sh` 是否带 `--push` / `--loop`，可随时单独推流或停止。

**方式一（一股脑启动整套，含推流）**：启动时用 `--video` 指定，同时可用 `--path` 换路径：

```bash
cd /Users/chunliu/work/github/home-monitor-co/app
./scripts/start_all.sh --push --video ice_3min.mp4 --path cam2
```

**方式二（手动）**：停掉旧推流，重新推：

```bash
# 停旧推流
pkill -f "rtsp://127.0.0.1:58554/cam_" ; pkill -f "push_to_mediamtx.sh"

# 推新视频
cd /Users/chunliu/work/github/home-monitor-co/app
./scripts/push_to_mediamtx.sh ice_3min.mp4 cam_front_door 58554
```

**如果只有大视频，先裁成小片段**（省资源、推流更稳）：

```bash
ffmpeg -v error -ss 0 -t 12 -i 原始大视频.mp4 \
  -vf "scale=640:360" -r 15 -c:v libx264 -preset fast -crf 28 \
  -pix_fmt yuv420p -an -y /Users/chunliu/work/github/video/other.mp4
```

> 换了路径名（如 `cam2`）时，记得在界面摄像头表单里把 `ingest_path` 改成相同的值，否则拉不到流。

### 4.2 换拉流地址（摄像头/流地址变了）

- ** mediamtx 模式**：只改推流路径 → 改 `ingest_path`（界面）/ `--path`（脚本）；只改服务地址 → 改 `.env` 的 `CAMWATCH_MEDIA_RTSP_BASE`。
- **direct 模式**：在摄像头表单把 `pull_url` 改成新的完整 RTSP 地址，保存即热更新。
- 改完到摄像头列表点「测试流」验证。

---

## 5. 更换摄像头 / 接入真实摄像头

### 5.1 三种情况

| 场景 | 做法 |
|---|---|
| **摄像头推流到 mediamtx**（最常见） | 摄像头/NVR 把流推到 `rtsp://<mediamtx>:58554/<路径>`；界面新增摄像头选 `mediamtx`，填 `ingest_path`=该路径，`pull_url` 留空。本机用 ffmpeg 推视频模拟的就是这种情况 |
| **摄像头本身是 RTSP 服务端**（海康、大华、Reolink 等） | 不用 mediamtx。界面新增摄像头选 `direct`，`pull_url` 填 `rtsp://用户:密码@IP:554/stream1` |
| **本地 USB 摄像头 / 视频文件** | 选 `device`（填数字索引如 `0`）或 `file`（填文件路径） |

### 5.2 接入一台真实 RTSP 摄像头（示例）

1. **先确认流能拉到**（在服务器上）：

   ```bash
   .venv/bin/python -c "
   import cv2
   url='rtsp://admin:password@192.168.1.10:554/stream1'
   cap=cv2.VideoCapture(url, cv2.CAP_FFMPEG)
   print('opened:', cap.isOpened())
   ok,f=cap.read(); print('frame:', ok, None if f is None else f.shape)
   cap.release()
   "
   ```

2. **界面新增摄像头**：空间选好后，来源类型选 `direct`，`pull_url` 填上面的地址，勾选事件规则，点「新增摄像头」。

3. **测试流**：在摄像头列表点「测试流」，看到分辨率和帧率即成功。

4. **启动**：点「启动」，到运行状态页观察管道。

### 5.3 摄像头账号密码安全

真实 RTSP 地址含账号密码，会存进 SQLite（`CAMWATCH_DB`）。当前应用**没有加密和认证**，所以：
- 不要把应用暴露到公网；
- 备份数据库文件注意保密；
- 正式部署前建议做 P3 的安全加固（登录 + 凭据加密）。

---

## 6. 告警外部对接（建议方式）

事件落库后会通过 `on_incident` 回调发布到 MQTT。当前已实现并验证：主题 `camwatch/incident/<camera_id>/<incident_type>`，payload 是结构化 JSON（含标题、置信度、证据判断依据 `gates`）。

### 6.1 推荐架构：以 emqx 为告警总线

本机 emqx（`emqx10`，MQTT 端口 60102）就是天然的告警总线。所有告警先发到 emqx，下游按需订阅，应用和下游完全解耦：

```
camwatch ──MQTT──> emqx(broker) ──┬──> Home Assistant（智能家居联动）
                                  ├──> Node-RED / n8n（规则编排→微信/钉钉/邮件）
                                  ├──> 自建订阅脚本（存库/二次分析）
                                  └──> emqx neuron（对接 PLC / 工业传感器融合）
```

**为什么推荐 MQTT 而不是应用直连各系统**：应用只管发、下游各自订阅，加一个新告警渠道不用改应用代码；emqx 本身支持认证、ACL、桥接、数据持久化，生产用更稳。

### 6.2 立即验证：用命令行订阅告警

```bash
cd /Users/chunliu/work/github/home-monitor-co/app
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

### 6.3 各下游对接建议

| 目标 | 方式 | 说明 |
|---|---|---|
| **Home Assistant** | MQTT 集成 | HA 里加 MQTT broker 指向 `127.0.0.1:60102`，订阅 `camwatch/incident/#`；用自动化触发推送/声光报警/开灯。最省事，隐私数据不出户 |
| **微信 / 企业微信 / 钉钉 / 飞书** | Node-RED 或 n8n 中转 | 订阅 emqx 主题 → 判断告警级别 → 调各平台 Webhook/机器人。模板化、免写代码（低代码） |
| **邮件 / 短信** | 自建 Python 订阅脚本 | 用 `paho-mqtt` 订阅 → 调 SMTP / 短信网关 API；可加静默时段、告警去重升级 |
| **漏水/门磁等传感器融合** | emqx neuron | 工业网关容器已就绪（端口 17000），把 Modbus/OPC UA 传感器数据接入 emqx，与视觉事件在同一 broker 融合 |
| **自定义 HTTP 服务** | 应用内改回调 | 若坚持 HTTP 推送，可在 `camwatch/api/deps.py` 的 `on_incident` 里加一个 `httpx.post(webhook_url, json=payload)` 的回调（项目已依赖 httpx） |

### 6.4 告警配置开关（`.env`）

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

### 6.4.1 仅跳过 VLM 的调试模式

默认 `CAMWATCH_VLM_ENABLED=1`，不跳过 VLM。若要排查视频解码问题，在 `app/.env` 设置：

```ini
CAMWATCH_VLM_ENABLED=0
```

重启应用后，YOLO、姿态/人脸初筛、加密采样和视频预取仍继续，但不会请求 VLM、不生成事件。运行状态会显示“VLM 调试跳过”。排查完改回 `1` 并重启；此开关不通过页面热更新。

### 6.5 告警降噪建议

- 用规则里的 `cooldown_s`（默认 20 秒）防同一事件刷屏；
- 提高 `object_min_confidence` / `confidence_threshold` 降误报；
- 摔倒/陌生人已有 P1 初筛（姿态几何 / 人脸库），证据里 `gates` 字段记录了判定依据，误报时可回看是几何判错还是 VLM 判错；
- 在下游（如 Node-RED）加"N 分钟内同类告警合并"进一步降噪。

---

## 7. 停止与清理

```bash
cd /Users/chunliu/work/github/home-monitor-co/app

# 正常停止：在 start_all.sh 终端按 Ctrl+C（自动关应用 + 推流）

# 异常退出遗留进程时，兜底清理：
./scripts/stop_all.sh

# 连带停止容器（可选）：
./scripts/stop_all.sh --containers
# 或单独：docker stop <mediamtx容器名> <emqx容器名>
```

`stop_all.sh` 只清理 camwatch 相关进程（应用 / uvicorn / 推到 `58554/cam_*` 的 ffmpeg），不会误杀其他 ffmpeg。

---

## 8. 常见问题排查

| 现象 | 检查 / 处理 |
|---|---|
| 界面打不开 | 确认应用终端还在运行；`curl http://127.0.0.1:8080/api/health` 应返回 JSON |
| 测试流失败 | ①推流终端是否还在跑 ②`./scripts/probe_stream.sh` 单独验证 ③路径名是否与推流一致 ④`.env` 端口是否 58554 |
| 拉到的画面延迟几秒 | 应用已设 TCP+nobuffer+缓冲=1 并丢积压帧；仍延迟则调小规则的 `active_interval_s` |
| 没有人但告警（误报） | 提高 `object_min_confidence`、`confidence_threshold`，增大 `window_s`、`cooldown_s` |
| 有人但不告警 | 看运行状态消息："未检出人脸/家人库为空/姿态未倒地"都会写明；比翻日志快 |
| 家人被判陌生人 | 调低 `CAMWATCH_FACE_THRESHOLD`（如 0.38），补几张侧脸照片，`/api/faces/reload` 重建索引 |
| MQTT 收不到告警 | ①`.env` 的 `CAMWATCH_MQTT_ENABLED=1` ②端口 60102 ③用第 6.2 节脚本先用命令行订阅验证 broker |
| 推流脚本报 ffmpeg 错 | 确认视频文件存在、路径无中文空格问题；`--check` 体检 |
| 跑一阵子画面出灰块/卡住 | 已内置自动重连：日志出现 `error while decoding MB` 后，健康判定会在巡检期重建连接。连接寿命按摄像头独立配置——管理页「摄像头 → 编辑 → 连接最大寿命（秒）」，默认 0（关闭周期重建，一直用同一条连接）、设为正数才按寿命周期重建；每路视频质量不同可分别调。`/api/status` 看 `stream_reconnects` / `stream_reconnect_reason` / `stream_opened_age_s` 确认是否在重连 |
| 修改配置没生效 | 摄像头/规则保存会自动同步；若手动改了 `.env`，需重启应用 |

---

## 附录：关键地址与配置速查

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
| 应用目录 | `/Users/chunliu/work/github/home-monitor-co/app/` |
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
