# camwatch 家庭监控应用 · 现状分析报告

> 分析日期：2026-12-12　|　版本：camwatch 0.2.0　|　仓库：`home-monitor-co`（main 分支，仅 1 个 initial commit）

---

## 0. 一句话结论

camwatch 是一个**架构清晰、工程质量高、P0 主应用与 P1 四项增强全部落地并通过无硬件自测**的单机家庭监控应用；但**尚未经过真实设备/模型端到端联调**，能力边界诚实——当前定位为辅助监控，不宜作为唯一的摔倒紧急报警渠道。本次分析同时完成了本地环境装配（ Docker 容器对接、真实视频推流拉流、MQTT 通知回调）并全部验证通过。

---

## 1. 项目定位与架构

### 1.1 核心设计

camwatch 的核心不是"24/7 连续录像识别"，而是一条**可动态调度的采样管道**：平时 5 秒巡检一帧省资源，一旦 YOLO 看到关联物立刻切到 0.25 秒一帧，攒出时序窗口后交给 VLM 判定。这样把算力集中在"可能出事"的片段上。

```
摄像头推流 → MediaMTX → OpenCV 拉流 → 主循环取帧（巡检/触发）
   → YOLO 关联物检测 → P1 初筛（姿态/人脸）→ 时序窗口（预取小图+全尺寸帧）
   → VLM 多帧判定 → 事件落库 + 证据图 + on_incident 回调 → UI / MQTT
```

### 1.2 分层架构

| 层 | 模块 | 职责 |
|---|---|---|
| 接入层 | `streaming/source.py` | OpenCV 拉流；RTSP 强制 TCP + nobuffer + 缓冲=1 + 取帧前丢积压帧；断线自动重连 |
| 视觉层 | `vision/` | `YoloDetector`（关联物）、`YoloPoseEstimator`（姿态）、`InsightFaceRecognizer`（人脸）、`VlmClient`（多帧 JSON 判定）、`roi`（目标裁剪） |
| 管道层 | `pipeline/` | `FrameRing`（主环+缩略环）、`CameraWorker`（状态机核心）、`Supervisor`（配置热更新/启停） |
| 持久层 | `db.py` | SQLite WAL，空间/摄像头/规则/事件四表；配置签名比对触发 worker 重建 |
| 通知层 | `notify.py`（本次新增） | `on_incident` 回调把事件发布到 MQTT（emqx）|
| 接口层 | `api/` + `web/index.html` | FastAPI REST + 570 行单页界面（运行状态/空间/摄像头/规则/事件/家人库六视图） |

### 1.3 采样状态机

`IDLE → TRIGGERED → VLM → COOLDOWN → IDLE`，异常进 `ERROR`，断流进 `CONNECTING`。一帧只做一次 YOLO 推理、所有规则共享结果；每条规则按自己的周期决定是否"消费"这一帧，因此多规则叠加也不重复推理。

---

## 2. 技术栈与代码框架

- **技术栈**：Python 3.10+ / FastAPI 0.115.6 / uvicorn 0.34 / Pydantic 2.10.4 / opencv-python-headless 4.10 / numpy 1.26.4 / ultralytics 8.3.70 / httpx 0.28.1（调 OpenAI 兼容 VLM）；可选 insightface + onnxruntime 做人脸比对；本次新增 paho-mqtt 2.1.0 做 MQTT 通知。
- **代码质量**：类型注解完整；stub 与真实组件统一用 Protocol 接口，可无缝替换；姿态评分等纯函数便于单测；配置与领域模型用 Pydantic 校验；设计决策写进 docstring；四套测试脚本全绿且无需真实硬件。
- **可配置性**：采样周期、窗口长度、VLM 帧数、阈值、冷却时间全部在界面配置，保存即热更新，无需改代码；P1 四项增强均有独立开关可回退。

---

## 3. 环境（本次已实测）

### 3.1 本机工具链

| 项 | 状态 |
|---|---|
| Python | 默认 3.13.12；另装 3.10 / 3.11 / 3.12。本次用 **3.11** 建 venv（固定版本依赖兼容性更好） |
| ffmpeg / ffprobe | 9.0.2 可用 |
| Docker 容器 | mediamtx `goofy_austin`、emqx `emqx10`、emqx `neuron` 网关均在运行 |
| 沙箱代理 | `sandbox-c`（PID 31092）监听 127.0.0.1:65516，是 WorkBuddy 沙箱网络代理，随会话回收，非遗留第三方代理 |

### 3.2 关键端口映射（务必按此配置）

| 服务 | 容器端口 | 宿主端口 | 用途 |
|---|---|---|---|
| mediamtx RTSP | 8554 | **58554** | camwatch 拉流基地址 |
| mediamtx RTMP | 1935 | 51935 | 可选推流 |
| emqx MQTT | 1883 | **60102** | MQTT 通知/传感器 |
| emqx MQTT-WS | 8083 | 60105 | WebSocket 接入 |
| emqx Dashboard | 18083 | 60118 | 管理界面 |

> **坑**：项目默认 `.env.example` 写的是 `rtsp://127.0.0.1:8554`，与容器实际的 **58554** 不一致。本次已在 `.env` 修正为 58554。

### 3.3 emqx 认证

匿名连接实测 `CONNACK return code=0`，即允许匿名发布/订阅，MQTT 回调无需凭据即可接入。

---

## 4. 项目能力

### 4.1 已完成并验证

- 空间 / 摄像头 / 规则完整 CRUD，配置保存即热更新；摄像头支持 mediamtx / direct / file / device 四种来源。
- 两阶段动态采样（5s 巡检 → 0.25s 触发）、触发前缓冲、时序窗口、VLM 最大帧数——全部界面可配。
- 5 类预置规则：摔倒、陌生人、宠物出现、窗户未关、漏水。
- **P1 四项增强全部落地**：①姿态几何倒地确认 + 持续 2s；②InsightFace 家人库比对排除家人；③4fps 后台预取小图解决"触发前只有一帧"；④人框 ROI 裁剪放大解决"远处小人关键点抖"。证据记录 `gates` 判断依据，误报可回溯。
- 事件落库 + 证据图、运行状态看板、`on_incident` 回调扩展点、家人库界面录入。
- 四套无硬件自测全绿。
- **本次新增**：MQTT 通知回调（对接 emqx）、视频推流到 mediamtx 再取的完整方案。

### 4.2 诚实的边界

- 陌生人、摔倒主要靠 VLM + 初筛，缺真实样本调阈值，定位"试点可用"。
- 宠物丢失、窗户状态、漏水传感器、通知联动此前尚未实现或未联调（本次补上通知一环）。
- 误报率/漏报率/端到端延迟未经真实设备验证。

---

## 5. 本次完成的工作与验证结果

| 项 | 结果 |
|---|---|
| 依赖环境 | Python 3.11 venv 装配完成；fastapi/uvicorn/pydantic/numpy/cv2/httpx/ultralytics/paho-mqtt 均可用 |
| 四套自测 | `test_pipeline` / `test_pose_face` / `test_prefetch_roi` / `test_api` 全绿 |
| stub 演示 | API 建空间/摄像头→启动管道→摔倒+陌生人两条规则命中→落库 2 条事件（带 pose/face 证据） |
| MQTT 通知 | 新增 `notify.py`，真实发布-订阅回环成功：事件到达 emqx 主题 `camwatch/incident/<camera>/<type>` |
| 视频推流 | Pexels 公开视频裁剪为 640×360/12s/591KB，ffmpeg 循环推流到 mediamtx:58554，OpenCV 5/5 取帧成功 |
| 真实 YOLO | 对推流画面跑 yolov8n，检出 person（见 `video/yolo_check.log`）|

---

## 6. 后续待处理项（按优先级）

| 优先级 | 待办 | 说明 |
|---|---|---|
| **P0 真机打通** | 单路真机联调（流→YOLO→VLM→落库）全链路持久化验证；多摄像头性能基线；拉流硬超时 | 端口已按 58554 配好；VLM 需起本地 Ollama（qwen2.5vl:7b）|
| **P0 性能瓶颈** | YOLO 全局锁导致多路串行；VLM 每 worker 独立执行器无全局并发上限 | 多路触发会压垮 Ollama，需改推理队列 + 全局并发限制 |
| **P1 遗留** | 多人场景只分析最大的人；姿态模型共享锁；空间级 ROI（窗户/隐私区裁剪） | 纯代码改造 |
| **P2 状态类事件** | 宠物跨摄像头 last_seen 状态机；窗户 ROI 状态持久化；漏水传感器融合 | 传感器可接 emqx:60102 |
| **P2 通知增强** | 静默时段、告警去重升级、Home Assistant 发现 | 基础 MQTT 通知已就绪 |
| **P3 生产化** | 登录认证/权限、RTSP 凭据加密、证据保留策略、备份恢复、一键部署、真实样本评估集 | 当前应用无认证，敏感 URL 会入库 |

**建议顺序**：用现有 mediamtx + emqx 容器跑通"真流→YOLO→VLM→落库→MQTT"全链路 → 解决 YOLO/VLM 并发瓶颈 → 补状态类事件与传感器 → 安全加固与真实样本调优。

---

## 7. 关键文件索引

- `app/.env`：本次按本地容器端口配置（58554 / 60102）
- `app/camwatch/notify.py`：新增 MQTT 通知模块
- `app/camwatch/config.py` / `api/deps.py`：MQTT 配置与装配
- `app/tests/test_mqtt_notify.py`：MQTT 通知自测（含 `--live` 真实回环）
- `app/scripts/push_to_mediamtx.sh` / `probe_stream.sh`：推流与拉流验证脚本
- `/Users/chunliu/work/github/video/`：统一测试视频目录
