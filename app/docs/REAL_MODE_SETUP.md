# camwatch 真实模式部署指南

> **口径提示（2026-12-21）**：本文为历史专题/操作文档，部分内容可能滞后于代码。统一项目总览、功能状态与部署请以 [`OVERVIEW_AND_DEPLOY.md`](OVERVIEW_AND_DEPLOY.md) 为准。


本文指导你从零把 camwatch 接到**真实摄像头 + 真实 YOLO + 真实 VLM**。按顺序操作，每一步都给了验证方法。

> 演示模式（`CAMWATCH_STUB=1`）请先不要启用。真实模式下，`.env` 里不要出现 `CAMWATCH_STUB=1`，也不要 export 这个变量。

---

## 0. 先选视频接入方式（二选一）

| 方式 | 适用场景 | 你要做什么 |
|---|---|---|
| **A. 直接拉流（推荐先跑通）** | 摄像头/NVR 本身提供 RTSP 地址，海康/大华/Reolink/萤石等多数属于此类 | 摄像头管理页 `source_type=direct`，填它的 RTSP 地址 |
| **B. MediaMTX 中转** | 摄像头只支持 RTSP 推流，或想统一接入多路推流 | 启动 MediaMTX 接收推流，camwatch 再拉 MediaMTX 的地址 |

**注意：camwatch 本身不是媒体服务器，不能直接接收 RTSP 推流。** 方式 B 里接收推流的是 MediaMTX，camwatch 始终通过 OpenCV 拉流。两种方式在 camwatch 里最终都体现为一个 `pull_url`。

---

## 1. 前置条件

- 一台常开的 macOS / Linux 主机，Python 3.11 或 3.12（`pyproject.toml` 约束 `>=3.11,<3.13`）。
- 建议 16 GB 内存：YOLO 较小，但本地 VLM（7B 视觉模型）比较吃内存。
- 摄像头与主机网络可达，最好同一局域网。
- 提前拿到摄像头的 **RTSP 地址、账号、密码**。
- 确认摄像头编码：优先 **H.264**；H.265 能否解码取决于 OpenCV 构建与系统环境，若拉不到先切 H.264/子码流。

用到的端口：

| 服务 | 默认端口 | 说明 |
|---|---|---|
| camwatch Web/API | 8080 | 管理页面 |
| MediaMTX RTSP | 8554 | 推流/拉流 |
| MediaMTX RTMP/HLS/WebRTC | 1935 / 8888 / 8889 | 一般用不到 |
| MediaMTX API | 9997 | 一般用不到 |
| Ollama | 11434 | 本地 VLM |

---

## 2. 安装 camwatch

```bash
cd /你的路径/home-monitor/app
python3.12 -m venv .venv   # 需 Python 3.11/3.12，勿用 3.13
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

依赖版本固定在 `requirements.txt`（与两份锁重合的包版本一致）：fastapi 0.115.14、uvicorn 0.34.3、pydantic 2.14.4、opencv-python-headless 4.14.0.94、numpy 2.5.5（Python 3.11 由锁解析为 2.4.6）、ultralytics 8.4.264、lapx 0.13.1、httpx 0.28.1、insightface 0.7.3、onnxruntime 1.20.1、pillow-heif 1.9.0，以及 pytest 9.2.0 / pytest-cov 7.1.0 / coverage 7.18.1 / pillow 13.0.0 / ruff 0.17.8 / mypy 2.5.0；`pip install -r requirements.txt` 一条命令装齐，无需再单独安装人脸/HEIC/测试依赖。`pyproject.toml` 中以兼容范围（`>=x,<y`）声明，精确版本由锁文件与全量清单固定。numpy 2.x 与 ultralytics 8.4.x 是为兼容 insightface 传递依赖（`numpy>=2.1`）而统一调整的版本口径（2026-12-28）。

> 二次开发可用标准包安装：`pip install -e .`（核心）或 `pip install -e ".[vision,notify]"` / `".[face]"` / `".[dev]"`，之后直接运行 `camwatch --check`。组件扩展（替换 detector 等）见 `camwatch/registry.py` 与 [`OVERVIEW_AND_DEPLOY.md` §6.1](OVERVIEW_AND_DEPLOY.md#61-安装)。

> 如果主机有 NVIDIA GPU：建议**先按 PyTorch 官方指引装好 CUDA 版 torch/torchvision，再执行上面的 pip install**，避免被 requirements 覆盖成 CPU 版。Apple Silicon 目前先用 `CAMWATCH_YOLO_DEVICE=cpu`。

验证依赖：

```bash
python -c "import cv2, fastapi, pydantic, ultralytics, httpx; print('deps ok')"
```

看到 `deps ok` 即可。

---

## 3. 打通视频流

### 方式 A：直接拉摄像头 / NVR 的 RTSP

先用系统工具验证地址（`ffprobe` 来自 ffmpeg，仅用于排查，不是 camwatch 依赖）：

```bash
ffprobe -v error -rtsp_transport tcp \
  -i "rtsp://账号:密码@摄像头IP:554/码流路径" \
  -show_entries stream=codec_name,width,height -of default=nw=1
```

如果能输出类似：

```text
codec_name=h264
width=1920
height=1080
```

说明地址可用。常见格式示例（**以设备手册/厂商工具查到的为准**）：

```text
# 海康
rtsp://账号:密码@IP:554/Streaming/Channels/101   # 主码流
rtsp://账号:密码@IP:554/Streaming/Channels/102   # 子码流，推荐先用子码流

# 大华
rtsp://账号:密码@IP:554/cam/realmonitor?channel=1&subtype=1

# Reolink
rtsp://账号:密码@IP:554/h264Preview_01_main
```

注意事项：

- 密码里的 `@`、`#`、`:`、`/` 等特殊字符要做 URL 编码，例如 `@` → `%40`、`#` → `%23`。
- 子码流分辨率低，更省带宽和 CPU，建议先用它跑通。
- 摄像头账号需要 RTSP 观看权限。

### 方式 B：用 MediaMTX 接收推流

1. 从 MediaMTX 官方 GitHub Releases 下载对应系统/架构的包（macOS Apple Silicon 选 arm64，Intel 选 amd64），解压。
2. 把项目里的 `mediamtx.yml` 放到 MediaMTX 同目录，按需修改路径。
3. 启动：

```bash
./mediamtx mediamtx.yml
```

4. 新开终端验证 RTSP 端口：

```bash
nc -vz 127.0.0.1 8554
```

5. 在摄像头后台把 RTSP 推流目标设为：

```text
rtsp://camwatch主机IP:8554/cam_front_door
```

6. camwatch 对应的拉流地址就是：

```text
rtsp://127.0.0.1:8554/cam_front_door
```

可用 ffmpeg 推一个本地测试视频验证 MediaMTX 是否正常：

```bash
ffmpeg -re -stream_loop -1 -i test.mp4 -c copy -f rtsp rtsp://127.0.0.1:8554/cam_front_door
```

> 很多消费级摄像头**只支持被拉流，不支持主动推流**。如果摄像头后台没有"RTSP 推流/主动注册"选项，请用方式 A。

---

## 4. 配置 `.env`

在 `app/` 下编辑 `.env`。真实模式推荐如下：

```ini
# 存储（相对路径相对于启动时工作目录）
CAMWATCH_DB=data/camwatch.db
CAMWATCH_EVIDENCE_DIR=data/evidence

# MediaMTX 基地址（方式 A 直接拉流时基本用不到）
CAMWATCH_MEDIA_RTSP_BASE=rtsp://127.0.0.1:8554

# YOLO
CAMWATCH_YOLO_MODEL=yolov8n.pt
CAMWATCH_YOLO_CONF=0.35
CAMWATCH_YOLO_IOU=0.45
CAMWATCH_YOLO_DEVICE=cpu

# 姿态估计（摔倒初筛）
CAMWATCH_POSE_ENABLED=1
CAMWATCH_POSE_MODEL=yolov8n-pose.pt
CAMWATCH_POSE_CONF=0.35
CAMWATCH_POSE_DEVICE=
CAMWATCH_POSE_FALL_THRESHOLD=0.6

# 人脸比对（陌生人初筛）
CAMWATCH_FACE_ENABLED=1
CAMWATCH_FACE_DIR=data/known_faces
CAMWATCH_FACE_THRESHOLD=0.45
CAMWATCH_FACE_MODEL=buffalo_l
CAMWATCH_FACE_DET_SIZE=640
CAMWATCH_FACE_MIN_PX=48

# VLM（OpenAI 兼容端点）
CAMWATCH_VLM_BASE_URL=http://127.0.0.1:11434/v1
CAMWATCH_VLM_API_KEY=ollama
CAMWATCH_VLM_MODEL=qwen2.5vl:7b
CAMWATCH_VLM_TIMEOUT=180
CAMWATCH_VLM_CONTEXT_TOKENS=8192
CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS=512
CAMWATCH_VLM_TOKENS_PER_IMAGE=2000
CAMWATCH_VLM_PROMPT_TOKENS=800

# 帧处理
CAMWATCH_FRAME_WIDTH=640
CAMWATCH_JPEG_QUALITY=80
CAMWATCH_RING_MAX_FRAMES=300

# Web 服务
CAMWATCH_HOST=127.0.0.1
CAMWATCH_PORT=8080
CAMWATCH_AUTO_START=1
CAMWATCH_LOG_LEVEL=INFO
```

关键项说明：

| 配置 | 怎么填 |
|---|---|
| `CAMWATCH_MEDIA_RTSP_BASE` | 方式 B 且 MediaMTX 与 camwatch 同机时保持 `rtsp://127.0.0.1:8554`；不同机改成 MediaMTX 的 IP |
| `CAMWATCH_YOLO_DEVICE` | 无 NVIDIA GPU 填 `cpu`；有 CUDA 版 torch 可试 `cuda` |
| `CAMWATCH_VLM_BASE_URL` | Ollama 默认 `http://127.0.0.1:11434/v1`；其他服务必须包含 `/v1` |
| `CAMWATCH_VLM_MODEL` | 必须是 VLM 服务里实际存在的模型名（Ollama 要带 tag） |
| `CAMWATCH_VLM_TIMEOUT` | 7B 多图实测 10～113s，默认 180 秒；超时会被判成 VLM 失败并短重试 |
| `CAMWATCH_VLM_CONTEXT_TOKENS` / `CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS` / `CAMWATCH_VLM_TOKENS_PER_IMAGE` | 模型上下文/token 限制：输入预算 = CONTEXT − OUTPUT_RESERVE；现场 qwen2.5vl 每图实测约 1900~2000 tokens（与模型/分辨率有关），估小会 400。客户端按预算自动裁帧，收到 400 超限会帧数减半重试（`CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES`，默认 1），不依赖服务端正文里的 token 数字 |
| `CAMWATCH_FRAME_WIDTH` | 送 YOLO 的帧会缩到这个宽度，640 是速度/精度折中 |
| `CAMWATCH_RING_MAX_FRAMES` | 帧缓冲上限，300 足够；过大更吃内存 |
| `CAMWATCH_POSE_ENABLED` | 关闭它等于退回"命中 person 就送 VLM"，摔倒误报会明显上升；只在姿态模型跑不动时关 |
| `CAMWATCH_POSE_DEVICE` | 留空跟随 `CAMWATCH_YOLO_DEVICE`；姿态多跑一次推理，CPU 上会占 50～80ms/帧 |
| `CAMWATCH_FACE_ENABLED` | 关掉或缺少 insightface/onnxruntime 时人脸组件显式不可用，陌生人规则退回纯 VLM 判断（不稳定，只建议临时关）；`/api/health` 与界面会提示 |
| `CAMWATCH_FACE_DIR` | 家人库目录，一个子目录一个姓名；界面「家人库」页上传的照片也存这里 |
| `CAMWATCH_FACE_THRESHOLD` | 余弦相似度阈值。家人被认成陌生人→调低；陌生人被认成家人→调高 |

**两个容易踩的坑：**

1. `.env` 只在同名环境变量**尚未设置**时生效。如果你在终端 `export CAMWATCH_PORT=9999`，它会覆盖 `.env`。排查时先执行 `env | grep CAMWATCH`。
2. 相对路径相对于**启动命令时的工作目录**。建议始终在 `app/` 下启动；换目录启动可能生成另一份数据库。

---

## 5. 准备 YOLO 权重

最简单的方式是让 ultralytics 自动下载：

```bash
cd app
source .venv/bin/activate
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt'); print('yolo ok')"
```

成功后当前目录会出现 `yolov8n.pt`。离线环境需提前把权重文件复制到 `app/`，或把 `CAMWATCH_YOLO_MODEL` 改成绝对路径。

如果换成自定义 YOLO 模型，**模型输出的类别名必须和事件规则里的 `trigger_classes` 一致**，例如规则里写 `person`，模型类别名也必须是 `person`。

### 5.1 准备姿态权重（摔倒初筛）

摔倒规则默认启用 `use_pose`，需要一个姿态模型。同样是首次自动下载：

```bash
python -c "from ultralytics import YOLO; YOLO('yolov8n-pose.pt'); print('pose ok')"
```

验证姿态这条路是否正常：

```bash
python - <<'PY'
from ultralytics import YOLO
m = YOLO('yolov8n-pose.pt')
r = m('https://ultralytics.com/images/bus.jpg', verbose=False)
print('检出人数:', len(r[0].keypoints) if r[0].keypoints is not None else 0)
print('关键点 shape:', None if r[0].keypoints is None else r[0].keypoints.data.shape)
PY
```

能打出 `(N, 17, 3)` 就说明关键点可用（17 个 COCO 点，第 3 维是置信度）。跑不动就先 `CAMWATCH_POSE_ENABLED=0` 把摔倒规则退回 P0 行为。

---

## 6. 准备 VLM（推荐本地 Ollama）

### 6.1 安装并启动 Ollama

macOS 可从 Ollama 官网下载 App，或使用 Homebrew：

```bash
brew install ollama
ollama serve
```

如果 Ollama App 已经在运行并占用了 11434，就不要再执行 `ollama serve`。

拉取模型：

```bash
ollama pull qwen2.5vl:7b
ollama list
```

`ollama list` 应能看到 `qwen2.5vl:7b`。

### 6.2 验证 OpenAI 兼容接口

```bash
curl http://127.0.0.1:11434/api/tags
curl http://127.0.0.1:11434/v1/models
```

第二条应返回包含 `qwen2.5vl:7b` 的 JSON。若第二条失败，检查 Ollama 版本与服务是否正常。

### 6.3 验证"多图 + JSON"能力

在 `app/` 下准备一张 `test.jpg`，执行：

```bash
python - <<'PY'
import base64, cv2, httpx
img = cv2.imread("test.jpg")
ok, buf = cv2.imencode(".jpg", img)
assert ok
b64 = base64.b64encode(buf.tobytes()).decode()
r = httpx.post(
    "http://127.0.0.1:11434/v1/chat/completions",
    json={
        "model": "qwen2.5vl:7b",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "描述这张图片，只输出JSON，字段为description"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
        ]}],
        "response_format": {"type": "json_object"},
        "temperature": 0,
    },
    timeout=120,
)
print(r.status_code)
print(r.json()["choices"][0]["message"]["content"])
PY
```

返回 200 且内容包含 JSON，说明 VLM 链路可用。

### 6.4 使用其他 VLM 服务

任何 OpenAI 兼容服务都可以，只需改：

```ini
CAMWATCH_VLM_BASE_URL=https://你的服务/v1
CAMWATCH_VLM_API_KEY=你的key
CAMWATCH_VLM_MODEL=服务里的视觉模型名
```

注意：云端 VLM 会把摄像头截图发到第三方，涉及隐私；家庭场景优先本地 Ollama。

---

## 6.5 准备家人库（陌生人判定的前提）

陌生人规则的默认链路是 **人脸比对先排除家人 → 只把确认非家人的画面送 VLM**。家人库为空时，这条规则会跳过所有画面（宁可放过也不误报），因此必须先把家人录进去。

**a. 装依赖**（insightface 会带 onnxruntime，首次识别时下载 buffalo_l 权重约 300MB）：

```bash
pip install insightface==0.7.3 onnxruntime==1.20.1
```

> Apple Silicon 上 `insightface` 需要编译，若失败可先 `pip install cmake`，或用 conda 装。装不上就先 `CAMWATCH_FACE_ENABLED=0`，陌生人规则退回纯 VLM（不稳定，只作临时方案）。

**b. 建目录并放照片**

```bash
mkdir -p data/known_faces/爸爸 data/known_faces/妈妈
# 每人放 3～5 张：正脸、侧脸、不同光线，单张不超过 2MB 更稳
cp ~/Pictures/dad_1.jpg data/known_faces/爸爸/
```

**c. 或直接在界面里上传**

启动后进「家人库」页，填姓名 + 选照片 → 上传。后端会提取人脸向量、把照片存到对应目录，重启后自动重建索引。

**d. 验证**

```bash
curl -s localhost:8080/api/faces | python3 -m json.tool
# {"enabled": true, "people": {"爸爸": 4, "妈妈": 3}, ...}
```

**e. 调阈值**

默认 `CAMWATCH_FACE_THRESHOLD=0.45`（余弦相似度）：

| 现象 | 处理 |
|---|---|
| 家人经常被判成陌生人 | 调低到 0.35～0.40；同时补几张该家人的侧脸照 |
| 陌生人被认成家人 | 调高到 0.50～0.55；检查家人库里是否有长相接近的人 |
| 夜里/逆光常检不出脸 | 属正常现象，此时跳过而不误报；可在门口补一盏常亮灯 |

---

## 7. 启动 camwatch

```bash
cd app
source .venv/bin/activate
python -m camwatch.cli --port 8080
```

浏览器打开：

```text
http://127.0.0.1:8080
```

局域网其他设备访问：

```text
http://camwatch主机IP:8080
```

首次启动会创建：

```text
data/camwatch.db        # 空间、摄像头、规则、事件记录
data/evidence/          # 事件证据图
yolov8n.pt              # 首次检测时自动下载的权重（若尚未手动下载）
```

停止：在终端按 `Ctrl+C`。

> 当前版本已支持实时预览：摄像头列表点「实时监控」或综合监控看板查看，默认 `CAMWATCH_PREVIEW_MODE=auto`（优先 HLS，失败回退快照轮询）；是否成功拉流仍可先看「测试流」按钮和采样帧数。

---

## 8. 在管理界面完成初始化

### 8.1 空间管理

点"空间管理"→"新增空间"，例如：

- 客厅大门
- 楼梯
- 走廊
- 卧室1
- 卧室2
- 卫生间

### 8.2 摄像头管理

点"摄像头管理"→"新增摄像头"。

**示例一：大门摄像头，直接拉 NVR**

| 字段 | 填写 |
|---|---|
| 名称 | 大门摄像头 |
| 所属空间 | 客厅大门 |
| 来源类型 | `direct` |
| 拉流地址 pull_url | `rtsp://账号:密码@192.168.1.64:554/Streaming/Channels/102` |
| 推流路径 ingest_path | 留空 |
| 启用的事件规则 | 勾选"有人摔倒""疑似陌生人" |

**示例二：MediaMTX 推流**

| 字段 | 填写 |
|---|---|
| 名称 | 大门摄像头 |
| 所属空间 | 客厅大门 |
| 来源类型 | `mediamtx` |
| 拉流地址 pull_url | 留空 |
| 推流路径 ingest_path | `cam_front_door` |
| 启用的事件规则 | 按需勾选 |

保存前点"测试流"，应返回分辨率和帧率。若失败，先按第 10 节排查。

### 8.3 检查事件规则

预置了 5 类规则：

| 规则 | 触发方式 | 关联物 | 巡检/触发/窗口 | 初筛 |
|---|---|---|---|---|
| 摔倒 | object | `person` | 5s / 0.25s / 4s | 姿态 0.6 / 确认 2s |
| 陌生人 | object | `person` | 3s / 0.5s / 3s | 人脸 0.45（`face_authoritative` 初始 false） |
| 宠物出现 | object | `cat,dog` | 5s / 0.5s / 3s | — |
| 窗户未关 | schedule | 无 | 每 120s 快照 | — |
| 漏水 | schedule | 无 | 每 180s 快照 | — |

建议先只给一个摄像头开"摔倒"，其余规则后续再逐步加，便于排错。

### 8.4 看运行状态

保存后会自动启动管道。运行状态页应看到：

- `state=idle`：正在巡检；
- `采样帧` 持续增长：说明 OpenCV 正在取帧；
- 人走过时 `YOLO 命中` 增长：说明 person 检测正常；
- 命中后 `state=triggered`：采样周期切到加密；
- 随后 `state=vlm`：正在送 VLM；
- 最后 `state=cooldown` 或回 `idle`，并在事件记录里出现结果。

若修改了摄像头/规则但状态没更新，点右上角"同步管道配置"，或重启应用。

---

## 9. 验证整条链路

按顺序确认：

1. **流**：摄像头管理 → 测试流，返回"连接正常"和分辨率。
2. **取帧**：运行状态页采样帧数增长。
3. **YOLO**：让人或宠物进入画面，YOLO 命中数增长。
4. **VLM**：命中关联物后 VLM 调用数增长。
5. **事件**：事件记录页出现事件，置信度符合规则阈值；若 `save_evidence` 开启还能看证据图。

如果前 3 步正常、第 4 步不动，优先检查 `.env` 的 VLM 地址/模型名和 Ollama 日志。

---

## 10. 常见问题排查

| 现象 | 优先检查 |
|---|---|
| "测试流"卡很久 | OpenCV 的 `VideoCapture` 没有硬超时；先用 `ffprobe` 验证地址，再查防火墙、IP、账号密码、码流路径 |
| 无法打开流 | 密码特殊字符未 URL 编码；H.265 不兼容（切 H.264/子码流）；账号无 RTSP 权限；端口不通 |
| MediaMTX 收不到推流 | 摄像头是否支持主动推流；目标 IP 是否 camwatch 主机；路径是否与 `ingest_path` 一致；8554 是否被防火墙挡 |
| YOLO 首次很慢/报错 | 正在下载 `yolov8n.pt`；网络无法访问模型站；CPU 推理慢；离线环境需手动放权重 |
| 一直 `idle`，YOLO 不命中 | 画面里确实没有目标；规则 `trigger_classes` 与模型类别名不一致；`object_min_confidence` 太高 |
| VLM 返回 400 "exceeds the available context size" / `400003` | 帧数 × 每图 token 超模型上下文；客户端按预算自动裁帧，400 后帧数减半重试；仍复现时调大 `CAMWATCH_VLM_TOKENS_PER_IMAGE`（估小是主因）、减小 `vlm_max_frames`，或提高 `CAMWATCH_VLM_CONTEXT_TOKENS`（需服务端模型上下文实际支持） |
| VLM 调用超时 | 模型太大、内存不足；把 `CAMWATCH_VLM_TIMEOUT` 调到 180 以上；换小模型；减少 `vlm_max_frames` |
| VLM 返回非 JSON | 应用默认不发 `response_format`（TokenHub 等网关回 `400006`），靠宽松解析兜底；本地 Ollama 可设 `CAMWATCH_VLM_RESPONSE_FORMAT=1`；仍异常则检查 prompt / 换更遵循指令的模型 |
| 页面打不开 | 应用是否启动成功；`CAMWATCH_PORT` 是否改过；macOS 防火墙/局域网隔离 |
| 改了 `.env` 没效果 | 需重启应用；检查是否有同名 shell 环境变量覆盖；相对路径是否基于正确工作目录 |
| 修改摄像头后管道没更新 | 保存时应自动同步；点"同步管道配置"；仍不行就重启应用 |
| 本地摄像头打不开（device） | macOS 需在"系统设置 → 隐私与安全性 → 摄像头"给终端/Python 授权 |

看日志：终端输出是主要排错入口。若用后台方式运行，日志位置见下一节。

---

## 11. 后台运行 / 开机自启（可选，macOS）

先确保在 `app/` 下手动启动成功，再配置 launchd。

创建 `~/Library/LaunchAgents/com.camwatch.agent.plist`，把下面路径替换成你的真实路径：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.camwatch.agent</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/你的用户名/home-monitor/app/.venv/bin/python</string>
    <string>-m</string>
    <string>camwatch.cli</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/你的用户名/home-monitor/app</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/你的用户名/home-monitor/app/data/camwatch.log</string>
  <key>StandardErrorPath</key><string>/Users/你的用户名/home-monitor/app/data/camwatch.err.log</string>
</dict>
</plist>
```

加载：

```bash
launchctl load ~/Library/LaunchAgents/com.camwatch.agent.plist
```

停止并卸载：

```bash
launchctl unload ~/Library/LaunchAgents/com.camwatch.agent.plist
```

MediaMTX 和 Ollama 如果也要开机自启，需分别配置；Ollama App 可在系统设置里勾选登录时启动。

---

## 12. 安全与隐私

- camwatch 默认只监听 `127.0.0.1`；内置登录鉴权（首次 `admin/admin` 强制改密，会话 Cookie + CSRF），可选 `CAMWATCH_API_TOKEN` 服务级 Bearer 令牌供脚本使用。需要局域网访问时显式改 `CAMWATCH_HOST`，**不要直接映射到公网**。多角色权限/HTTPS 仍未实现，MediaMTX 视频端口需单独加固。
- 必须外网访问时，建议用 VPN 或带认证的反向代理，不要裸露 8080。
- `.env` 含 RTSP 密码/VLM Key，不要提交到 Git；仓库已有 `.env.example` 供参考。
- 卫生间建议只开摔倒/漏水规则，不开陌生人等描述类规则。
- 本地 Ollama 可让摄像头截图不出户；云端 VLM 会把图发到第三方。
- 定期备份 `data/camwatch.db` 和 `.env`。

---

## 13. 部署完成检查清单

- [ ] `python -c "import cv2, fastapi, pydantic, ultralytics, httpx"` 成功
- [ ] 摄像头 RTSP 地址用 ffprobe 验证通过（方式 A），或 MediaMTX 能收到推流（方式 B）
- [ ] `.env` 已配置，且没有启用 `CAMWATCH_STUB=1`
- [ ] `yolov8n.pt` 已下载并可加载
- [ ] Ollama 模型已下载，`/v1/models` 能返回模型列表
- [ ] camwatch 页面可打开
- [ ] 管理页"测试流"返回连接正常
- [ ] 运行状态 `state=idle` 且采样帧数增长
- [ ] 人/宠物入镜时 YOLO 命中数增长
- [ ] 命中后 VLM 调用数增长，事件记录能看到结果
- [ ] 已备份 `.env` 和 `data/camwatch.db`
