# camwatch · 家庭监控应用

带**空间管理 / 摄像头管理**的监控应用，核心是一条可动态调度的采样管道：

```
OpenCV 周期取帧 ──> YOLO 检测关联物 ──命中──> 初筛(姿态/人脸) ──确认──> 加密采样 + 时序窗口 ──> VLM 判定 ──> 落库
        ▲                  未命中                    │未确认                          ▲
        └────── 巡检周期(默认 5s/帧) ──────┘          └────── 不叫 VLM，继续巡检 ──────┘
                                                   触发周期(如 0.25s/帧)
```

初筛是 P1 加的确定性一层：摔倒先由**姿态几何**确认"确实倒地了"，陌生人先由**人脸库比对**确认"确实不是家人"，
确认之后才值得加密采样并调用 VLM。原理、参数与验证方法见 [P1 姿态与人脸增强](docs/P1_POSE_FACE.md)。

## 为什么用 OpenCV 而不是 ffmpeg

ffmpeg 的 `-vf fps=N` 是固定节奏，无法"先慢后快"。这里要的是**按业务事件动态改采样周期**：平时 5 秒取一帧省资源；一旦 YOLO 看到关联物（摔倒⇒必先有人），立刻切到 0.25 秒一帧，把接下来几秒的画面作为时序窗口送 VLM。周期、窗口长度、送 VLM 的帧数全部是界面上的可配置项，改完保存即生效，无需改代码。

## 依赖与版本

固定在 `requirements.txt`（Python 3.10+）：

| 包 | 版本 | 用途 |
|---|---|---|
| fastapi | 0.115.6 | 管理 REST API + 静态页面 |
| uvicorn[standard] | 0.34.0 | ASGI 服务器 |
| pydantic | 2.10.4 | 配置与领域模型校验 |
| opencv-python-headless | 4.10.0.84 | 拉流、取帧、JPEG 编码 |
| numpy | 1.26.4 | 帧数组运算 |
| ultralytics | 8.3.70 | YOLO 检测（会额外安装 torch/torchvision） |
| httpx | 0.28.1 | 调 OpenAI 兼容 VLM |

可选：`insightface==0.7.3` + `onnxruntime==1.20.1`（陌生人规则的家人库比对，见 P1 章节）。未安装时人脸组件会显式判为不可用，陌生人规则按文档承诺退回纯 VLM 判断，`/api/health` 与「家人库」页会给出提示。
姿态模型 `yolov8n-pose.pt` 由 ultralytics 自动下载，不需要额外装包。

## 快速开始

### 1) 安装

```bash
cd app
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 2) 先跑演示模式（无需摄像头和模型）

```bash
CAMWATCH_STUB=1 python -m camwatch.cli
```

打开 http://localhost:8080 。演示模式用合成视频源 + stub 检测器/VLM，会自动跑通"巡检→命中→加密采样→VLM→落库"整条链路，可在运行状态页看到采样帧数、YOLO 命中、VLM 调用增长，在事件记录页看到事件。用于先熟悉界面和链路。

### 3) 真实模式

> **照做版指南**：从安装依赖、打通 RTSP、配置 MediaMTX/Ollama，到界面初始化和排错，见 [真实模式部署指南](docs/REAL_MODE_SETUP.md)。
>
> **MediaMTX 详细配置**：摄像头推流、反向代理拉流、账号密码与路径授权、Docker、录像和排错，见 [MediaMTX 中转推流完整配置指南](docs/MEDIAMTX_GUIDE.md)。

需要准备三样：媒体网关（mediamtx）、YOLO 权重、VLM 服务。

**a. 启动 mediamtx**

```bash
# 下载 MediaMTX 后
./mediamtx mediamtx.yml
```

摄像头侧把流推到 `rtsp://<mediamtx主机>:8554/<路径>`（如 `cam_front_door`）。例：

```bash
ffmpeg -re -stream_loop -1 -i camera.mp4 -c copy -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/cam_front_door
```

如果你的摄像头或 NVR 本身已经是 RTSP 服务端（海康、大华、Reolink 等），可以**不用 mediamtx**，在摄像头管理里 `source_type=direct`，`pull_url` 直接填它的 RTSP 地址。

**b. YOLO 权重**

首次运行会自动下载 `yolov8n.pt` 到当前目录；也可手动放好并在 `.env` 用 `CAMWATCH_YOLO_MODEL` 指定路径。有 GPU 可设 `CAMWATCH_YOLO_DEVICE=cuda`。

**c. VLM 服务**

推荐本地 Ollama，数据不出户：

```bash
ollama pull qwen2.5vl:7b
# .env 保持默认：CAMWATCH_VLM_BASE_URL=http://127.0.0.1:11434/v1
#              CAMWATCH_VLM_MODEL=qwen2.5vl:7b
```

也可用任何 OpenAI 兼容服务（vLLM、云端 API），改 `CAMWATCH_VLM_BASE_URL` / `CAMWATCH_VLM_API_KEY` / `CAMWATCH_VLM_MODEL` 即可。

**d. 启动应用**

```bash
python -m camwatch.cli --port 8080        # 默认只监听 127.0.0.1（见下方安全说明）
```

## 管理界面使用

| 页面 | 操作 |
|---|---|
| **空间管理** | 新增客厅大门、楼梯、走廊、卧室1、卧室2、卫生间等逻辑区域 |
| **摄像头管理** | 绑定空间、选来源类型、填拉流地址、测试流、勾选启用的事件规则；或用「ONVIF 发现」扫网段自动找设备、填账号后自动拿流地址 |
| **事件规则** | 编辑两阶段采样周期、关联物、VLM prompt 与判定阈值 |
| **运行状态** | 看每个管道当前状态（巡检/触发中/送 VLM/冷却）、采样统计；启动/停止 |
| **事件记录** | VLM 判定命中的事件、置信度、证据图 |

典型流程：先建空间 → 建摄像头（填 `pull_url`，测试流按钮验证）→ 编辑规则参数 → 保存后系统自动同步管道。修改摄像头或规则保存时会热更新对应 worker。

**新增事件类型**：事件规则页点"+ 新建规则"，填好关联物、采样周期和 VLM prompt 即可；预置的 5 类规则（摔倒、陌生人、宠物出现、窗户未关、漏水）参数也都能改。

**ONVIF 自动发现摄像头**：不想手填厂商特定的 RTSP 路径时，用摄像头管理页的「ONVIF 发现」：
1. 填网段（如 `192.168.50.0/24`）→ 匿名扫描，列出网段内所有支持 ONVIF 的设备（**不需要账号密码**）。已添加的设备照样列出，只把「选择」按钮置灰，不会隐藏。
2. 选一台 → 填该设备的用户名/密码 → 通过 WS-Security 鉴权调 `GetProfiles`/`GetStreamUri`，问出主码流/子码流的 RTSP 地址。
3. 点「填入表单」→ 自动填好来源类型(`direct`)、拉流地址、名称，补选所属空间即可保存。

凭据只在弹窗输入、随请求发出，不落库、不写日志、不进发现结果。网段/端口/超时/并发可在 `.env` 用 `CAMWATCH_ONVIF_*` 配默认值（见 `.env.example`）。**注意**：ONVIF 只负责"问出流地址"，视频仍走 RTSP 拉流；设备必须支持并开启 ONVIF（主流品牌基本支持，低端/老设备可能没有），且与管理端在同一二层网络、时间同步。发现功能用 mock 自测：`python tests/test_onvif.py`。

## 采样参数怎么调（核心）

每个事件的 `EventRule` 决定采样行为：

| 参数 | 含义 | 示例值 |
|---|---|---|
| `trigger_mode` | `object`=YOLO 命中关联物才加密采样；`schedule`=无关联物，定时快照直送 VLM | 摔倒=object，窗户=schedule |
| `trigger_classes` | YOLO 关联物。摔倒必先有人 ⇒ `["person"]`；宠物 ⇒ `["cat","dog"]` | `["person"]` |
| `object_min_confidence` | YOLO 关联物最低置信度 | 0.4 |
| `idle_interval_s` | 巡检周期：未命中时每隔几秒取一帧 | 5.0 |
| `active_interval_s` | 触发周期：命中后每隔几秒取一帧（加密） | 0.25 |
| `pre_buffer_s` | 窗口包含触发前多少秒的帧 | 1.0 |
| `window_s` | 触发后继续采样多少秒，构成送 VLM 的时序窗口 | 4.0 |
| `vlm_max_frames` | 从窗口里均匀抽几帧送 VLM（控 token） | 8 |
| `vlm_prompt` | 判定提示词 | — |
| `verdict_key` / `verdict_value` | VLM JSON 中哪个字段等于什么算命中 | `is_event` / `true` |
| `confidence_key` / `confidence_threshold` | 置信度字段与阈值 | `confidence` / 0.65 |
| `cooldown_s` | **仅命中后**冷却，防重复告警；未命中立即回到巡检，VLM 请求失败改为短重试 | 20 |

**要点**：一个摄像头的一帧只做一次 YOLO 推理，所有规则共享结果；各规则按自己的周期决定是否"消费"这一帧，因此多规则叠加也不会重复推理。`schedule` 模式不会重复告警——只有开/关状态翻转才产生事件。

## P1 增强：初筛 + 预触发窗口 + ROI 裁剪

摔倒/陌生人这两个规则原来都只靠"YOLO 看到 person 就送 VLM"，结果是有人就狂调 VLM、误报高、延迟长。现在多了一道便宜的确定性判断：

| 规则 | 初筛方式 | 放行条件 | 关掉的方式 |
|---|---|---|---|
| 摔倒 `fall` | `yolov8n-pose.pt` 关键点 → 躯干角/框宽高比/髋部高度 → `score` | `score ≥ pose_fall_threshold` **且** 连续 `pose_confirm_s` 秒都判倒地 | `use_pose=false` 或 `CAMWATCH_POSE_ENABLED=0` |
| 陌生人 `stranger` | `insightface(buffalo_l)` → 与家人库**逐脸**比余弦相似度 | 任一张脸相似度 < `face_threshold`（确认非家人） | `use_face=false`、`CAMWATCH_FACE_ENABLED=0` 或缺 insightface/onnxruntime 依赖 |

三条刻意设定的"跳过"规则，用来压住刷屏（都可在文档里查到理由）：

- 没检出人脸 → 跳过（家人也会背对镜头）
- 人脸太小/太糊 → 跳过（比对的是噪声）
- 家人库为空 → 跳过（没有参照就没有"陌生人"）

家人库就是普通目录，一人一个子目录，也可以在「家人库」页直接上传照片：

```bash
mkdir -p data/known_faces/爸爸 data/known_faces/妈妈
# 每人 3～5 张：正脸、侧脸、不同光线
```

事件证据里会留下判断依据，回看误报时能分清是几何判错还是 VLM 判错：

```json
{"gates": {"pose": {"score": 0.87, "angle_deg": 78.4, "held_s": 5.0}}}
{"gates": {"face": {"similarity": 0.21, "threshold": 0.45, "faces": 1}}}
```

另外两项增强，专门解决"看不清"和"看不全"：

- **预触发小图缓存（P1-3）**：巡检 5s/帧太稀，触发瞬间缓冲里往往只有一帧。后台用**独立的一条流**、4fps 只抓 320px 小图、不跑 YOLO；触发窗口 = 触发前的连续小图 + 触发后的全尺寸帧，VLM 终于能看到"从站到倒"的过程。证据里的 `window_prefetch_frames` 按帧来源标记统计，`window_main_frames` 是触发后全尺寸帧数；`pre_buffer_s=0` 的规则前者恒为 0。
- **ROI 裁剪（P1-4）**：远处的人只有几十像素高，姿态关键点会抖。人框小于画面一半时，先外扩 1.2 倍裁出来放大再检测，关键点映射回原帧后按原帧尺寸评分；送 VLM 的仍是带环境的全幅画面。 assessment 的 `roi` 字段会写进证据。

两者都可用 `CAMWATCH_PREFETCH_ENABLED=0` / `CAMWATCH_ROI_ENABLED=0` 关掉，行为退回 P1-2。

安装、调参、验收指标全在 [docs/P1_POSE_FACE.md](docs/P1_POSE_FACE.md)；家人库的部署步骤在
[真实模式部署指南 §6.5](docs/REAL_MODE_SETUP.md)。

## 事件接入点（可扩展）

- **通知 / 智能家居**：`camwatch/api/deps.py` 里给 `Supervisor` 传 `on_incident` 回调，事件落库时会调用，可在里面发 MQTT、推 Home Assistant、发邮件。
- **精确人脸识别**：已接入 `vision/face.py`（insightface），家人库目录 + 界面录入；VLM 只做行为/外观辅助描述。
- **姿态识别**：已接入 `vision/pose.py`（YOLO-pose），摔倒规则用它做倒地确认；也可给"久坐不起""异常姿态"等新事件复用。
- **漏水传感器**：WaterLeak 用 `schedule` 模式做视觉复核；可靠方案仍建议水浸传感器走 MQTT，与视觉结果融合。

## 目录结构

```
app/
├── README.md             本说明
├── requirements.txt      依赖与固定版本
├── .env.example          环境变量模板
├── mediamtx.yml          媒体网关示例配置
├── docs/                 部署指南 / MediaMTX / 方案总结 / 容量评估 / P1 姿态与人脸
├── tests/                test_pipeline（P0）/ test_pose_face（初筛）/ test_prefetch_roi（预取+ROI）/ test_stream_health（拉流重连）/ test_api（HTTP）
└── camwatch/
    ├── config.py         配置读取（含 P1-3/P1-4 开关、ONVIF 发现默认值）
    ├── discovery.py      ONVIF 发现：网段扫描(GetServices) + 鉴权拿流地址(GetStreamUri)
    ├── logrotate.py      日志轮转：单文件按大小切分 + 总大小/总数上限清理最老备份
    ├── models.py         空间/摄像头/规则/事件/运行时状态模型
    ├── db.py             SQLite 存储 + 5 类预置规则
    ├── streaming/        VideoStream(OpenCV 拉流/重连)、SyntheticStream(演示)
    ├── vision/           YoloDetector / YoloPoseEstimator / InsightFaceRecognizer / VlmClient / roi(ROI裁剪)
    ├── pipeline/         FrameRing(主ring+缩略ring) + CameraWorker 状态机 + 预取线程 + Supervisor
    ├── api/              FastAPI 路由、依赖装配、入口
    ├── web/index.html    单页管理界面
    └── cli.py            启动器
```

## 自测

```bash
cd app
python tests/test_pipeline.py     # P0：采样周期切换 / object 端到端 / schedule 翻转 / supervisor 同步
python tests/test_pose_face.py    # P1：姿态几何 / 持续确认 / 拦截与放行 / 缺组件降级
python tests/test_prefetch_roi.py # P1：ROI 纯函数/坐标映射/大目标跳过、预取攒帧+窗口、关闭回退
CAMWATCH_STUB=1 python tests/test_api.py   # HTTP：CRUD / probe / 启停 / 落库 / 家人库接口
python tests/test_mqtt_notify.py          # MQTT：payload / topic / Noop（加 --live 测真实 broker）
python tests/test_stream_health.py       # 拉流健康：连续失败/灰块/卡帧/寿命到期 -> 自动重连，坏帧不喂模型
python tests/test_regressions.py         # 缺陷回归：D1/D2/D3-D8/D9-D12（见 ASSESSMENT_2026-12-13 §11）
python tests/test_log_rotate.py          # 日志 rotate：单文件大小切分 / 备份数上限 / 总大小上限清理
python tests/test_onvif.py               # ONVIF 发现：CIDR / SOAP 构造 / WS-Security / 响应解析 / 并发去重 / 鉴权失败
```

六个脚本都只用 stub 与临时目录，不需要摄像头、不需要模型权重、不需要 Ollama。
另可用 `.venv/bin/python -m camwatch.cli --check` 自检真实模式的组件可用性与 VLM 服务可达性。

## 常见问题

- **取到的帧总是几秒前**：RTSP 默认走 UDP 且 FFmpeg 有缓冲。本应用已设 TCP + `nobuffer` + `CAP_PROP_BUFFERSIZE=1`，并在取帧前 `grab()` 丢弃积压帧；若仍有延迟，调小 `active_interval_s`。
- **没有 GPU 很慢**：用 `yolov8n.pt` + `CAMWATCH_YOLO_DEVICE=cpu`；VLM 选小模型或降低 `vlm_max_frames` / `frame_width`。
- **误报多**：提高 `object_min_confidence`、`confidence_threshold`，增大 `window_s` 让 VLM 看更多连续帧，或加大 `cooldown_s`。
- **家人被判成陌生人**：在界面「事件规则」里调低该规则的 `face_threshold`（如 0.38），并给这个人补几张侧脸/不同光线的照片；`/api/faces/reload` 重建索引。门控与识别器现在共用**规则级**阈值，改全局 `CAMWATCH_FACE_THRESHOLD` 不再影响门控判定。
- **有人但没告警**：先看运行状态里的消息——"未检出人脸""家人库为空""姿态未倒地"都会写在那里，比翻日志快。
- **姿态模型太慢**：`CAMWATCH_POSE_ENABLED=0` 暂时退回 P0；或换 `yolov8n-pose.pt` + `CAMWATCH_FRAME_WIDTH=480`。
- **隐私 / 访问控制**：默认只监听 `127.0.0.1`，证据图不再静态挂载，只经 `/api/incidents/{id}/frame` 读取。需要局域网访问时显式设置 `CAMWATCH_HOST`，**并务必设置 `CAMWATCH_API_TOKEN`**（管理页首次会提示输入令牌，全部 `/api` 请求带 `Authorization: Bearer`）。卫生间建议只保留摔倒/漏水规则；VLM 指向本地 Ollama 即可数据不出户。
- **日志文件太大 / 怕撑爆磁盘**：文件日志默认带 rotate——单文件超过 `CAMWATCH_LOG_MAX_BYTES`（默认 10MB）就切分为 `camwatch.log.1/.2/...`，备份数超过 `CAMWATCH_LOG_BACKUP_COUNT`（默认 5，即最多 6 个文件）或所有日志文件总大小超过 `CAMWATCH_LOG_TOTAL_MAX_BYTES`（默认 50MB）时自动删最老的。`CAMWATCH_LOG_MAX_BYTES=0` 可关闭轮转（退回单文件无限增长）。清理在轮转/启动时执行，始终保留当前 `camwatch.log`。
- **误删数据**：SQLite 在 `CAMWATCH_DB` 指定的路径，备份该文件即可。

## REST API 速查

```
GET/POST          /api/spaces           空间列表/创建
PUT/DELETE        /api/spaces/{id}
GET/POST          /api/cameras          摄像头列表/创建
PUT/DELETE        /api/cameras/{id}
POST              /api/cameras/{id}/probe          测试拉流
POST              /api/onvif/discover              匿名扫描网段内的 ONVIF 设备（带 already_added 标记）
POST              /api/onvif/stream-uri            用凭据拿指定设备的 RTSP 流地址
POST              /api/cameras/{id}/start|stop     启停管道
GET/POST          /api/rules            规则列表/创建
PUT/DELETE        /api/rules/{id}
GET               /api/incidents?camera_id=&limit=200
GET               /api/incidents/{id}/frame     证据图
GET               /api/status           各摄像头运行状态
POST              /api/pipeline/sync    手动同步配置
GET               /api/faces            家人库（姓名 → 有效照片数）
POST              /api/faces            录入家人（JSON: name + image_b64）
POST              /api/faces/reload     从目录重建人脸索引
GET               /api/health           运行模式 / 组件真实可用性 / VLM 服务可达性
```