# camwatch 项目整体评估

> 评估日期：2026-12-13
> 评估范围：方案、实现、当前现状、模型选择、监控事件准确率、及时性、实用性、项目价值
> 证据来源：`app/camwatch/` 全部源码、`app/docs/` 全部文档、`data/camwatch.db`、`data/test_videos/*.log`、`.env` / `.env.example`、git 历史
> **本次仅做评估与方案设计，未修改任何代码、配置或数据。**

---

## 0. 结论摘要

**一句话**：camwatch 是一个**架构清晰、工程质量与文档质量都明显高于普通原型**的单机家庭监控框架；分层初筛 + VLM 复核的技术方向正确，配置驱动、可回退、证据可解释是真正的亮点。但它目前仍是"链路跑通的原型"，**不是可用的家庭安防系统**——卡点在三处：真实模式全链路从未端到端跑通、监控准确率与延迟没有任何实测数据、以及若干会让门控与测量失真的实现缺陷。

| 维度 | 评分 | 判断 |
|---|---:|---|
| 方案 | 8.5/10 | 动态采样 + 确定性初筛 + VLM 复核，方向正确、取舍诚实；但"周期巡检"与"突发事件"本质矛盾 |
| 实现 | 7/10 | 分层/类型/注入/热更新/开关回退做得好；存在多处会实际影响准确率与算力的缺陷（见 §2.3） |
| 当前现状 | 4/10 | 分段联调（推流/取帧/YOLO/MQTT）已验证；真实模式"流→YOLO→VLM→落库"全链路未跑通 |
| 模型选择 | 7.5/10 | 本地优先、按能力分工合理；缺跟踪/时序模型，VLM 多图接口与延迟是主要风险 |
| 监控事件准确率 | 3/10 | **无真实标注集、无实测数据**；且存在串联漏报与多人场景结构性缺陷 |
| 及时性 | 3.5/10 | 固定开销已 9s+（不含 VLM），P95≤15s 的验收目标与当前结构矛盾；漏水约 13 分钟一轮 |
| 项目实用性 | 4/10 | 演示/二次开发好用；开箱真实部署不可用（无认证、无 Ollama、人脸组件默认关） |
| 项目价值 | 7.5/10 | 作为**研究原型/开发基座/工程文档范本**价值高；作为安防产品价值低 |

**三个最关键结论**：

1. **数据库里 46 条事件全部是 stub 演示模式产生的**（`confidence` 恒为 0.92、`gates` 全是 stub 值、标题全含"演示模式：VLM 判定命中"）。项目文档中所有准确率/召回率数字都是**工程目标与估算**，不是实测。当前没有任何证据能支持"事件识别可靠"这一结论。
2. **及时性不是调参问题，是结构问题**：巡检 5s + 姿态确认 5～10s + 窗口 4s + 7B VLM 推理，固定开销已 ≥9s 且不含 VLM 与排队；文档 P95≤15s 的目标在现有结构下几乎不可达。
3. **有几个实现缺陷会直接扭曲门控行为与测量数据**（`pose_since` 未清零、VLM 等待期空转、人脸组件缺依赖时静默失效、两套人脸阈值耦合），必须在建立评估集之前修掉，否则测出来的数字不可信。

---

## 1. 方案评估

### 1.1 方案本身

核心链路（`README.md`、`PROJECT_SUMMARY.md`）：

```
OpenCV 周期取帧 → YOLO 关联物 → 确定性初筛(姿态/人脸) → 加密采样+时序窗口 → VLM 判定 → 落库/证据/回调
                     未命中        未确认                                        ↑
                     巡检 5s/帧    不叫 VLM                              触发 0.25s/帧
```

**正确且有价值的设计决策**：

| 决策 | 为什么对 |
|---|---|
| OpenCV 而非 ffmpeg `fps=N` | 采样节奏由业务状态机控制，实现"先慢后快"，这是项目立身之本 |
| YOLO 只做关联物触发 | 一帧一次推理、所有规则共享结果，把算力集中在"可能有事"的片段 |
| 确定性初筛在 VLM 之前 | 姿态几何/人脸向量回答"值不值得看"，VLM 回答"是什么"，分工清晰且可解释 |
| 证据里写 `gates` | 事后能区分"几何判错"还是"VLM 判错"，是后续调参最关键的基础设施 |
| OpenAI 兼容 VLM 接口 + 本地 Ollama | 隐私不出户、可换后端；配置与协议解耦（Protocol + Stub） |
| 每项增强都有全局开关 | 可无改代码回滚到任意前一阶段 |
| MediaMTX 只做媒体接入、SQLite 单机、回调式通知 | 依赖最小化，符合家庭自托管规模 |
| 放弃 homesec/MQTT orchestrator 双轨 | 避免维护两套互不相通的生产链路，判断正确 |

### 1.2 方案级隐忧

- **巡检制与突发事件本质矛盾**：5s/帧意味着 0～5s 的固有盲区，且"持续确认 2s"在 5s 节拍下退化为"连续两帧"＝5～10s。对摔倒、漏水这类"延迟本身即缺陷"的事件，周期巡检不是合适的接入范式。
- **VLM 被要求做它不擅长的"动作变化"判断**：输入是从 5 秒窗口均匀抽样的静态帧（8 帧），其中触发前段还是 320px 缩略图；没有光流/跟踪/时序模型。"从站到倒"的过程信息在抽样与降分辨率中大量损失。
- **schedule 模式先天弱**：窗户/漏水靠定时单帧 VLM 判状态，无空间级 ROI、无状态持久化、无连续两次一致确认，且状态只存在内存（重启即丢）。
- **分层是"串联"而非"并联"**：最终召回 ≈ YOLO 召回 × 门控召回 × VLM 召回，任一环失守即漏报；门控为压误报采取的"宁可漏报"策略（没脸/库空/脸小都跳过）会系统性压低召回上限。

**方案结论**：作为**低成本辅助提醒 + 事件留痕 + 可研究的监控框架**，方案成立且设计得相当好；作为**安全报警系统**，必须补事件驱动输入（传感器、帧差、目标跟踪），把 VLM 从"主判"降为"复核/描述"。

---

## 2. 实现评估

### 2.1 工程质量

- 规模：核心 Python 约 **3835 行**，文档约 **3544 行**，另有 570 行单页界面、5 套自测、6 个运维脚本。文档/代码比接近 1:1，且文档明确标注"工程估算，不是实测报告"、列出"不建议承诺的指标"，**诚实度是项目的一大优点**。
- 结构性优点：完整类型注解；`Detector`/`VlmAnalyzer`/`PoseEstimator`/`FaceRecognizer`/`Notifier` 全部 Protocol + Stub 实现，无硬件可跑全链路；`assess_pose`、`roi.py` 是纯函数便于单测；SQLite 跨线程加锁 + WAL；`Supervisor` 用配置签名比对做 worker 重建式热更新；`FrameRing` 线程安全；异常分层兜底（组件异常不让管道崩溃）。

### 2.2 状态机与关键路径

`pipeline/sampler.py` 的 `IDLE → TRIGGERED → VLM → COOLDOWN → IDLE`，`_next_due` 取所有规则下一次动作时刻的最小值，主循环一帧一次 YOLO、各规则按自己节拍消费——设计干净。但轮询与取帧耦合，见 D1。

### 2.3 缺陷清单（按影响排序，均为代码级证据）

| # | 缺陷 | 位置 | 实际影响 |
|---|---|---|---|
| **D1** | **VLM 等待期间主循环持续空转**：`_next_due` 对 VLM 状态返回 `vlm_started_ts+0.05`，`wait<=0` 的分支不 `continue`，直接读帧并跑 YOLO；`_poll_vlm` 未完成又顺延 `vlm_started_ts` | `sampler.py:312-328, 268-304, 522-536` | 一次 60s 超时的 VLM 请求期间，会产生约 (60s / (0.05s+YOLO耗时)) 次**完全无用的 YOLO 推理**；多路同时触发会争抢全局 YOLO 锁，放大延迟 |
| **D2** | **`pose_since` 放行后不清零**：`_pose_gate` 放行只写 `gate_notes`，未重置 `pose_since`/`pose_hits`；只有"未命中 person"才清零 | `sampler.py:458-470, 385-389` | 持续确认机制**只在首次生效**。数据库实证 `gates.pose.held_s` 从 5.0 → 44.1 → 83.3 → … → 435.6 单调递增；之后每次巡检都"立即放行"，退化成单帧几何即触发，误报风险显著上升 |
| **D3** | **人脸组件缺依赖时静默失效**：`requirements.txt` 把 `insightface`/`onnxruntime` 注释掉，但 `.env.example` 默认 `FACE_ENABLED=1`；此时 `InsightFaceRecognizer` 构造不报错（gallery 加载被 try 吞掉），`recognize` 抛异常后返回 `faces=0` → `_face_gate` 判"未检出人脸，跳过" | `deps.py:92-104`、`face.py:122-138, 238-247`、`sampler.py:472-500` | 按 README 快速开始装完依赖直接跑，**陌生人规则永远不告警**，也不像 `requirements.txt` 注释承诺的那样"退回纯 VLM 判断"；界面 `/api/faces` 的 `enabled` 仍显示 true |
| **D4** | **两套人脸阈值语义耦合**：`InsightFaceRecognizer.known`/`best_name` 用全局 `s.face_threshold`，`_face_gate` 用规则级 `rule.face_threshold` 且要求 `best_name` 非空 | `face.py:286-289`、`sampler.py:493` | 在界面把规则阈值调低到 0.38（README 的建议）时，全局仍 0.45：sim=0.40 会被识别器判 `unknown`、`best_name=""`，门控反而**放行误报** |
| **D5** | **多人场景结构性漏报**：姿态只取面积最大的人框；人脸只取"与家人库最相似"的一张脸 | `pose.py:270-288`、`face.py:263-269` | 家人 + 陌生人同框时，家人相似度 0.8 > 陌生人 0.2 → 整帧判为家人 → **陌生人完全漏报**；有人在旁扶摔倒者时也可能评错对象 |
| **D6** | **`window_prefetch_frames` 统计口径错**：按 `it.ts <= trigger_ts` 计数，会把触发那一帧（属于主 ring 的 post 段）算成预取帧 | `sampler.py:601-604` | 数据库里 `stranger`（`pre_buffer_s=0`）全部为 1，而 `P1_POSE_FACE.md §5.1` 把"≥1"当作"窗口带进了触发前画面"的验收依据 → **验收指标被假阳性满足** |
| **D7** | **VLM 失败静默且仍冷却**：`VlmClient.analyze` 吞掉所有异常返回 `is_event=False,error=...`；`_finish_vlm` 无论成败都进 `cooldown_s` | `vlm.py:159-162`、`sampler.py:538-549` | Ollama 未起/超时/多图不被支持时，系统不告警、不重试、不升级，只写一行 `last_error` 并静默 30～600s；对 critical 事件是可靠性缺口 |
| **D8** | **冷却期完全不评估**：`COOLDOWN` 分支直接 return，`_next_due` 给绝对时刻 | `sampler.py:341-346` | fall 30s / stranger 60s / water_leak 600s 的**硬静默窗口**，紧随其后的真实事件必漏 |
| **D9** | **拉流无硬超时**：`VideoStream.probe(timeout_s=8.0)` 的参数完全未使用；`open/read` 无 watchdog | `source.py:161-183` | `P0-3` 待办仍未做；异常网络下"测试流"可能长期挂起（与 `PROJECT_SUMMARY §6` 自述一致） |
| **D10** | **双消费者共享一个 VideoCapture**：主循环与 4fps 预取线程共用 `_stream_lock`，两边都 `read(latest=True)` 各 `grab()` 丢弃 3 帧再 `retrieve()` | `sampler.py:161-183, 281-282`、`source.py:125-157` | 合计约 8 次/秒 × 4 帧 = 32 帧/秒的 grab 需求，超过常见 15fps 子码流供给；两线程互相消耗"最新帧"，预取实际 fps 与主循环低延迟语义都不可控 |
| **D11** | **无任何认证/权限/CSRF**：全部 REST（含删除、启停、家人照片录入、证据图）匿名可用，默认 `0.0.0.0`，`/evidence` 静态目录直接挂载 | `routes.py`、`main.py:56`、`.env.example` | 局域网内任何人可查看家人库、拉流地址、证据图并关停监控；`PROJECT_SUMMARY §5` 已列为"待加固"，属未闭环的隐私风险 |
| **D12** | **摄像头级 overrides 无校验**：`model_copy(update=clean)` 不验证，且允许覆盖 `id`、`trigger_mode` 等任意字段 | `supervisor.py:112-122` | 界面/接口传非法值可导致运行期异常或规则身份错乱 |
| **D13** | **文档与实现不一致（3 处）**：① `P1_POSE_FACE §6` 称 P1-3 "让确认时长与巡检解耦"，但 `_pose_gate` 只在 IDLE 节拍调用，预取线程不跑姿态，确认延迟仍是 5～10s（同文档 §2.2 反而写对了）；② `requirements.txt` 注释称缺 insightface 会"退回纯 VLM"，实际是 D3；③ `PROJECT_SUMMARY §5` 称陌生人/摔倒"试点可用"，但无任何真实样本支撑 | 文档 / `sampler.py:399-409` | 会误导调参与验收判断 |
| **D14** | **启动自检覆盖不足**：`--check` 只检查 cv2/ultralytics/httpx，不检查 VLM 服务可达性、insightface、姿态权重、Ollama 多图能力 | `cli.py:16-40` | `--check` 通过不代表真实模式能跑 |

### 2.4 容量估算需要修正

`ring.py` 注释按主 ring 估 300×640×360×3≈200MB/路；`P1-3` 之后**每 worker 有主 ring + 缩略 ring 两个缓冲**，合计约 260MB/路，8 路约 2GB，再加 YOLO/姿态/insightface/VLM 常驻模型。`YoloDetector`/`YoloPoseEstimator` 各自一把全局锁导致多路串行推理，每 worker 独立 2 线程 VLM 执行器且**无全局并发上限**——这两点 `CAPACITY_ASSESSMENT.md §3.2/§7` 已诚实标注，但仍是"8 路可用"结论的主要未验证前提。

### 2.5 测试有效性

5 套自测（约 30 项断言）覆盖的是**逻辑分支正确性**：周期切换、门控放行/拦截、ROI 坐标映射、预取窗口、API CRUD、MQTT payload。但测试使用 `idle_interval=0.02s`、`window_s=0.05s`、`cooldown=0`、60fps 合成流、瞬时返回的 StubVlm（`test_pose_face.py:68-78`），**完全掩盖了真实 5s 巡检 + 4s 窗口 + 慢 VLM 的时序行为**，因此 D1/D2/D8 这类问题不可能被现有测试发现。缺真实模型、并发、长稳、断网、安全、性能基线测试。

---

## 3. 当前现状（一手证据）

| 项 | 实测结果 |
|---|---|
| git | 2 个 commit（`794c6db init conf` / `37de692 Initial commit`），工作区干净，无在途开发 |
| 数据库 | 1 个空间（客厅）、1 个摄像头（`客厅-演示`，`rtsp://127.0.0.1:58554/cam_front_door`，启用 `fall`+`stranger`）、5 条预置规则、46 条事件 |
| 事件 | `fall` 28 条 / `stranger` 18 条，时间跨度 2026-12-12 02:55:37～03:14:00 UTC（约 18.4 分钟）；间隔中位 26.7s、均值 24.5s、最小 0.3s |
| 事件成色 | **全部为 stub 演示**：`detail` 全为"演示模式：VLM 判定命中"，`confidence` 恒 0.92，`gates.pose.score` 恒 0.85、`gates.face.similarity` 恒 0.18，`vlm_frames` 恒 8/6 |
| app.log | `camwatch 启动: stub=True`；MQTT 通知已启动（127.0.0.1:60102）；66 行日志，**0 条 ERROR/WARN**；11:13:50 正常结束 |
| push.log | ffmpeg 循环推 `people_small.mp4` 到 mediamtx:58554；`ANALYSIS_REPORT_2026-12-12` 另记 OpenCV 5/5 取帧成功、yolov8n 检出 person、MQTT 真实发布-订阅回环成功（收到 2 条） |
| .env | `FACE_ENABLED=0`、`MQTT_ENABLED=1`、`CAMWATCH_STUB` 已注释；注释明确写"本地默认未起 Ollama"；mediamtx/emqx 走本机容器端口 58554 / 60102 |

**结论**：**分段链路已验证**（推流 → 取帧 → YOLO → MQTT 通知），但**全链路真实模式一次都没跑通**——`app.log` 里应用是 stub，VLM 服务未起，46 条事件无一条来自真实摄像头或真实模型。`P0-1 单摄像头真机联调` 在 `PROJECT_SUMMARY §6` 里被列为第一步，到今天仍未完成。这也是"准确率/及时性"两节无法给出实测数字的根本原因。

---

## 4. 模型选择评估

| 组件 | 选型 | 合理性 | 主要风险 / 备选 |
|---|---|---|---|
| 关联物检测 | `yolov8n.pt`（COCO），`conf=0.35` | ✅ 轻量、CPU 可跑、只做触发器，定位正确 | nano 级 mAP 较低；夜间/逆光/小目标召回下降；COCO 无"窗户/水渍/包裹"类，只能靠 VLM。备选 `yolov8s` + 子码流 640 宽 |
| 姿态初筛 | `yolov8n-pose.pt` + 三几何量加权评分 | ✅ 把"有人"变成"是否倒地"，可解释、纯函数可测；缺关键点时按剩余权重归一 | 几何判据（`hip_rel`、`aspect`）**强依赖摄像头安装高度与俯仰角**，跨房间无自校准；遮挡/俯视/俯卧时关键点不稳；ROI 放大是补救但不解决视角问题。备选：轻量时序分类器 / 按摄像头标定阈值 |
| 人脸初筛 | `insightface buffalo_l`（ArcFace 512-d）+ 家人库均值向量 | ✅ 工业级、免训练、本地、跨天稳定，是"陌生人"唯一站得住的判据 | 硬编码 `CPUExecutionProvider`（有 GPU 也不受益）、`det_size=640` 全图检测开销大；无活体检测；多人取最大相似度（D5）；默认依赖被注释导致 D3。备选：把依赖纳入可选安装组并在 `/api/health` 暴露真实可用状态 |
| 事件判定 | `qwen2.5vl:7b`（Ollama，OpenAI 兼容） | ✅ 本地隐私、中文 prompt 友好、可换 vLLM/云端、JSON schema 可配 | **7B 多图推理是端到端延迟主因**；`response_format: json_object` + prompt 内嵌 schema 的约束较弱，Ollama 对多图 + 文本交错（`[帧 i/N]`）的支持未验证；`_extract_json` 用首尾花括号抠 JSON，模型多输出一块就失败；`confidence` 是模型自评、未校准（`CAPACITY_ASSESSMENT §5.1` 已明确指出） |
| 时序/跟踪 | **无** | ❌ 最大结构性缺口 | 无 ByteTrack/ReID/光流/跨帧状态机，动作变化判断全压给 VLM 的抽样静态帧；宠物丢失、跨摄像头状态因此无法实现 |

**模型层总评**：分层分工（确定性小模型 → VLM 语义）是正确且经济的选择，本地优先的隐私取舍尤其适合家庭场景。短板不在"模型不够大"，而在**缺一层廉价的时序/跟踪能力**，以及**VLM 调用契约与失败处理不够健壮**（多图兼容性、JSON 约束、超时重试、并发上限）。

---

## 5. 监控事件准确率评估

### 5.1 先说口径

项目**没有真实标注样本、没有混淆矩阵、没有误报/漏报统计**，`CAPACITY_ASSESSMENT §5.2` 与 `P1_POSE_FACE §5.4` 里所有百分比都标注为"工程目标区间 / 工程估算"。因此本节评估的是**能力上限与结构性风险**，不能给出"准确率 X%"的结论。46 条 stub 事件（全部命中）不构成任何准确率证据。

正确的口径应是：召回率、每路每天误报数、漏报率、P50/P95 告警延迟、每路每天 VLM 调用量（文档已给出这套口径，值得肯定）。

### 5.2 串联误差传播

一次 object 模式事件要连过 4 关：

```
YOLO 检出关联物 → 门控放行 → 窗口覆盖事发过程 → VLM 判 is_event=true 且 confidence≥阈值
```

任一环失守即漏报；任一环过松即误报。当前门控为压误报采取"宁可漏报"（无脸/脸小/库空/关键点不足都跳过，`P1_POSE_FACE §3.2`），意味着**召回上限被主动压低**，这是明确的策略取舍而非缺陷，但必须有数据来确认换来的误报下降是否值得。

### 5.3 分事件评估

| 事件 | 触发与门控 | 结构性风险 | 判断 |
|---|---|---|---|
| 摔倒 `fall` | person → 姿态几何 + 持续确认 → 4s 窗口/8 帧 → VLM | 几何判据无视角标定；D2 使持续确认首次后退化；VLM 靠 8 张抽样静态帧区分"摔倒"与"躺沙发/弯腰"；`cooldown=30s` 静默窗；缺多人处理 | 目标召回 ≥85% / 误报 ≤0.5 次每路每天**无任何实测支撑**；文档自己也写"只适合辅助提醒，不能当唯一跌倒报警器"——这个边界是对的 |
| 陌生人 `stranger` | person → 人脸库比对 → 3s 窗口/6 帧 → VLM | 默认依赖缺失导致 D3 静默失效；D4 阈值耦合；D5 家人+陌生人同框必漏；无活体；`pre_buffer=0` 无前因画面 | "宁可漏报"策略 + 三种跳过条件，召回天然偏低；`ANALYSIS_REPORT` 称"试点可用"缺乏依据 |
| 宠物出现 `pet_appear` | cat/dog → 无门控 → 3s 窗口 → VLM | 无门控，宠物长期在画面里会周期性触发（靠 60s 冷却压）；COCO 类别误检直接进 VLM | 链路最简单、最可能先达到可用准确率的规则，适合作为真机联调第一站 |
| 窗户未关 `window_open` | schedule，120s 巡检 + 300s 冷却，单帧 VLM | 无窗户 ROI、无状态持久化（仅内存 `last_verdict`）、无连续两次一致确认；状态翻转即告警，重启后首次命中会误报 | 视觉判开闭受反光/纱窗/夜间影响大；约 7 分钟一轮，方案上应先上门磁 |
| 漏水 `water_leak` | schedule，180s 巡检 + 600s 冷却，单帧 VLM，`severity=critical` | 同上；地砖反光/拖地/水杯是典型误报源；**约 13 分钟才看一次** | `CAPACITY_ASSESSMENT §5.2` 自估纯视觉召回仅 40%～70%；定为 critical 却给最慢的巡检，严重级别与响应能力不匹配 |

### 5.4 亮点与短板

- **亮点**：事件证据里的 `gates`（几何量、相似度、阈值、持续时长）与 `window_prefetch_frames` 让误报可归因，这是"能调优"的前提；`verdict`/`confidence` 原始返回也留了痕。修掉 D6 后这套证据链会成为评估集的核心输入。
- **短板**：没有标注/回放能力（证据只存单张 JPEG，无片段），无法高效构建评估集；VLM 自评置信度不能当概率用；冷却与门控跳过造成的漏报在现有指标里完全不可见（只统计"产生的事件"，不统计"该产生却没产生"）。

---

## 6. 及时性评估

### 6.1 端到端延迟拆解（摔倒，默认参数）

| 阶段 | 耗时 | 依据 |
|---|---|---|
| 等待下一次巡检帧 | 0～5s（均值 2.5s） | `idle_interval_s=5.0` |
| 姿态持续确认 | **5～10s**（`pose_confirm_s=2.0` 但评估节拍 5s，实际"连续两帧"） | `P1_POSE_FACE §2.2`；数据库首条 `held_s=5.01` 实证 |
| 触发后累积窗口 | 4s | `window_s=4.0`，`active_interval_s=0.25` |
| VLM 推理 | 数秒～数十秒，`timeout=60s` | 7B 多图（8 帧 640px）；Ollama 并发排队另计 |
| 轮询/空转开销 | 叠加（D1） | 每 0.05s 轮询触发一次读帧 + YOLO |
| 判定后冷却 | 30s 静默窗（D8） | `cooldown_s=30.0` |

**最好情况 ≈ 9s + VLM 耗时；典型 15～40s+；P95 大概率超过 `P1_POSE_FACE §5.4` 定的 15s 目标。** 固定开销（确认 5s + 窗口 4s）已经吃掉 9s，VLM 与排队还没算——**这个目标与当前结构矛盾，单靠调参无法达成**。

### 6.2 其它事件

- 陌生人：巡检 3s（均值 1.5s）+ 窗口 3s + VLM + 冷却 60s，典型 5～20s+；对"门口有人"提示可接受。
- 窗户/漏水：schedule 实际周期 = `idle_interval + cooldown + VLM`，约 **7 分钟 / 13 分钟**一轮，且单帧判定。`water_leak` 标为 `critical` 却是最慢的一条链路。
- 冷却静默：fall 30s / stranger 60s / pet 60s / window 300s / water 600s，期间规则完全不评估。

### 6.3 根因

**巡检制（盲区）+ 窗口制（必须等够时长）+ 慢 VLM（串行复核）三者叠加**。要提高及时性，方向不是把 `idle_interval_s` 调小（会线性推高 YOLO 与 VLM 成本），而是把"发现"与"判定"解耦：用廉价信号（帧差/跟踪/传感器/姿态）即时发现，VLM 只做异步复核或二次确认。

---

## 7. 项目实用性与价值

### 7.1 现在能做什么 / 不能做什么

**能**：零硬件演示全链路；通过 6 视图界面管理空间/摄像头/规则/家人库并热更新；查看运行状态与事件证据；把事件发到 MQTT；用配置开关回退任一 P1 增强；作为二次开发骨架快速接新模型/新规则。

**不能**：开箱真实部署（无 Ollama、人脸组件默认关、无认证）；保证任何一类事件的准确率或延迟；录像/回放/事件片段；手机推送/静默时段/告警升级；宠物丢失、窗户状态、漏水传感器融合；多人场景与跨摄像头状态；长时间运行稳定性与断网恢复（未测）。

### 7.2 价值判断

- **作为研究原型 / 开发基座 / 工程文档范本：价值高**。分层清晰、决策写进 docstring、Stub 可注入、参数全可配、增强可回退、文档 3500+ 行且主动标注边界与"不建议承诺的指标"。这类项目最难得的不是功能多，而是**知道自己不能做什么**——这一点做得比多数同类原型好。
- **作为家庭安防产品：价值低**。无认证 + 默认 `0.0.0.0` + 家人照片/证据图/RTSP 地址，若直接放到家庭局域网反而是隐私风险；关键事件准确率与延迟无数据；通知闭环只到 MQTT 发布。
- **建议对外定位表述**：「辅助提醒与事件留痕」，明确不承诺跌倒唯一报警、不承诺陌生人绝对准确（`CAPACITY_ASSESSMENT §5.3` 已有同样的克制表述，应贯彻到 README 与界面）。

---

## 8. 变更方案（仅方案，本次不实施）

> 每项给出【评估】【方案】【验收】。优先级按"先让测量可信 → 再修正确性 → 再改结构 → 最后产品化"排列，避免在没有评估集之前调阈值。

### 阶段 A：先打通真实链路、建立测量能力（最高优先）

**A1 单路真实模式全链路打通**（对应 `P0-1`，仍未完成）
- 评估：这是所有准确率/及时性结论的前提；目前分段都验证过，只差"VLM 起服务 → 真实模式落库 → MQTT"这一环。阻塞点是 `.env` 注释所写的"本地默认未起 Ollama"。
- 方案：起 Ollama 并 `pull qwen2.5vl:7b`；用现有 mediamtx:58554 + 新默认视频 `fall_mix_input.mp4`（9 次跌倒样本）推流，注释掉 `CAMWATCH_STUB`；界面把该摄像头 `pull_url` 指向真实流，只启用 `pet_appear` 或 `fall` 一条规则；`start_all.sh` 真实模式启动。若本机 CPU 转码 720p30 吃紧，可临时 `./scripts/start_all.sh --video people_small.mp4` 用低分辨率片段做冒烟。先验证**多图请求体被 Ollama 接受且返回合法 JSON**（`response_format` 与 `[帧 i/N]` 交错），这是最大的未知数。
- 验收：非 stub 的 `/api/health`；`/api/status` 采样/命中/VLM 调用数增长；至少 1 条**非演示模式**事件落库（title 不含"演示模式"）；MQTT 收到对应事件；记录 VLM 单次耗时。

**A2 建立可复用的评估集与分层指标**
- 评估：现有证据链（`gates`、`verdict`、时间戳、窗口帧数）已经足够，缺的是标注与统计。
- 方案：不改代码，先用外部脚本从 `incidents.data` 导出 CSV，按 `CAPACITY_ASSESSMENT §8` 的口径补人工标注列（真/假事件、事发时间）；再在证据中补记"门控拦截次数/原因""YOLO 推理耗时""VLM 耗时""排队时长"（这一步需要少量代码，属后续变更）。
- 验收：每类 ≥50～100 正例 + 足量负例（覆盖白天/夜间/角度/遮挡）；能算出分事件召回、每路每天误报数、P50/P95 延迟分解、每路每天 VLM 调用量。

**A3 测量前先修 D1 / D2 / D6**
- 评估：D1 污染算力与延迟数据，D2 让门控行为退化，D6 让验收指标假阳性；不修则 A2 的数据不可信。
- 方案：D1 把 `_poll_vlm` 从主取帧循环拆开（VLM 状态不参与 `_next_due` 的取帧节拍，仅单独低频轮询）；D2 在 `_pose_gate` 放行后清零 `pose_since`/`pose_hits`，并在进入 TRIGGERED 时一并重置；D6 改为按"来自 thumb_ring 的帧"计数（给 `FrameItem` 加来源标记或在 `_build_window` 返回时标注）。
- 验收：`held_s` 不再单调递增（每次确认都 ≈ `pose_confirm_s`）；VLM 请求期间 `samples_total`/YOLO 调用数不异常增长；`pre_buffer_s=0` 的规则 `window_prefetch_frames` 恒为 0；现有 5 套自测全绿 + 新增这 3 项回归用例。

### 阶段 B：必修正确性与健壮性（D3/D4/D5/D7/D8/D9/D10/D12）

| 项 | 方案 | 收益 / 风险 | 验收 |
|---|---|---|---|
| D3/D4 | 组件可用性显式化：`/api/health` 与 `/api/faces` 返回 `model_ready`（能否真正 `_ensure_app` 成功），未就绪时按文档承诺**退回 P0 纯 VLM**并给出醒目提示；统一阈值来源（门控把 `face_threshold` 作为 `recognize` 参数传入，或识别器不再自行判 `known`） | 消除"静默不告警"与调参失效；风险低 | 未装 insightface 时陌生人规则仍能产生 VLM 调用；界面显示"人脸比对不可用（已回退）" |
| D5 | 姿态/人脸改为逐框评估：按 bbox 面积排序逐个跑门控，任一人确认倒地/任一脸确认非家人即放行，并把对应框写进 `gates` | 修复家人+陌生人同框漏报；会增加推理次数，需配合 ROI 与并发队列 | 构造"家人+朋友"同框样本的检出率纳入评估集 |
| D7/D8 | VLM 失败时区分处理：错误不进入长冷却（短重试 + 计数上限），连续失败升级为 `ERROR` 状态并通知；冷却改为"仅命中后冷却"，未命中不冷却 | 减少静默漏报；需防 VLM 故障时的重试风暴 | 停掉 Ollama 后 30s 内 `/api/status` 出现明确错误态，恢复后能自动继续 |
| D9 | `VideoCapture.open/read` 放独立线程 + `Future.result(timeout)` 硬超时，或子进程隔离；`probe` 真正使用 `timeout_s` | 兑现 P0-3；改动涉及流生命周期，风险中等 | 不可达 RTSP 地址在 8s 内返回失败 |
| D10 | 预取与主循环拆成**两个 VideoCapture**（各自连接同一路流），或预取改为只读主循环已取帧的缩略副本；去掉双消费者的 drain 竞争 | 低延迟语义与预取 fps 都可控；代价是多一路解码 | 预取帧率稳定接近配置值，主循环取帧延迟不随预取开启而上升 |
| D12 | overrides 白名单（只允许采样/阈值/开关类字段）+ `model_validate` 校验 | 低风险 | 非法 override 返回 400 而非运行期异常 |

### 阶段 C：准确率与及时性的结构性变更（需先有 A2 的数据）

三个候选方案，建议按 C1 → C2 → C3 顺序评估，**不要同时上**：

**C1 分级触发（推荐先做）**
- 评估：直接针对 §6.3 根因。用廉价信号（帧差/运动区域、YOLO 只在运动帧跑、或传感器 MQTT 输入）把"发现"从 5s 巡检中解放出来；姿态/人脸门控保持；VLM 只在门控确认后调用。
- 方案：新增 `TriggerMode.SENSOR`/`MOTION`（或独立 watcher 线程）→ 命中即把对应规则切到 active 节拍；`idle_interval_s` 退化为兜底巡检。可复用现有 `Supervisor`/`RuleRuntime` 结构，无需重写状态机。
- 收益/风险：摔倒发现延迟从 0～5s 降到亚秒级；运动检测会引入窗帘/光影误触发，需与姿态门控串联。多路并发时必须同时做 C3。
- 验收：P95 告警延迟分解中"等待巡检"一项接近 0；误报数不高于评估集基线。

**C2 VLM 降级为复核 / 两阶段判定**
- 评估：当前 VLM 是主判且串行，是延迟主因。让确定性门控（姿态持续确认 + 人脸库）直接产出"候选事件"先行通知，VLM 异步复核并补充/撤回。
- 方案：`_submit_vlm` 改为可选 `async_verify`；先落"候选"事件（低严重级别）+ 通知，VLM 返回后升级或标记误报；或先用 2B 级 VLM 快速否决明显负例，仅存疑样本送 7B。
- 收益/风险：及时性大幅改善，但会引入"候选告警"噪声，需要布防状态与告警去重/升级机制（P2-4）配套。
- 验收：候选到通知 P95 ≤ 3s；最终误报数不高于基线；VLM 调用量不高于 P0 的 30%。

**C3 全局推理队列 + 并发上限**
- 评估：`CAPACITY_ASSESSMENT §7` 已列为第 1/2 条，是"6～8 路"结论的前提。
- 方案：YOLO/姿态/人脸推理统一进一个按"快照时间 + 规则优先级"排序的执行器；VLM 全局并发 1～2 + 有界队列，摔倒/漏水优先、宠物/陌生人降级；模型常驻避免首次加载延迟。
- 验收：2/4/6 路压测记录 CPU、内存、YOLO/VLM 延迟、排队时长、重连成功率；多路同时触发时 P95 延迟不劣化超过阈值。

**C4 状态类事件**（P2，依赖 C1/C3）
- 窗户：空间级 ROI 配置 + `open/closed/partially_open` + 连续两次一致 + 状态持久化入库 + 仅翻转告警；漏水：水浸传感器走 MQTT 主判、视觉只复核，并把 `severity` 与实际响应能力对齐；宠物丢失：`pet_state` 表 + `last_seen` 超时 + 重现恢复。
- 验收：状态重启不丢、无重复告警；漏水告警延迟从约 13 分钟降到传感器级。

### 阶段 D：产品化与安全（P3）

- **认证与权限**（D11 必须最先做）：至少 HTTP Basic/令牌 + 写操作保护；`/evidence` 走鉴权接口而非静态挂载；`CAMWATCH_HOST` 默认改 `127.0.0.1` 并文档说明反向代理；RTSP 凭据加密存储、日志脱敏、`.env` 权限。
- 通知闭环：MQTT 之外补手机推送/HA 发现、静默时段、告警去重与升级；事件确认/忽略/处理人、审计记录。
- 录像与证据：事件关联的短片段回放、证据保留策略、DB 与证据目录备份恢复。
- 部署：launchd/systemd/Docker Compose 一键启动（含 mediamtx、Ollama、emqx 的可选编排）。
- 评估闭环：基于真实样本逐类调阈值（一次只改一个变量，`P1_POSE_FACE §5.2`），把 `P1_POSE_FACE §5.4` 的目标改成实测达标项。

### 明确"不建议做"

- 在没有 A2 评估集之前不要调阈值、不要宣称任何召回/误报数字；
- 不要把 VLM 自评 `confidence` 当作校准概率或验收指标；
- 不要承诺"摔倒召回 ≥95%""零误报""陌生人绝对准确"（`CAPACITY_ASSESSMENT §5.3` 已列）；
- 不要恢复 homesec/MQTT orchestrator 双轨，规则逻辑应抽取进主应用；
- 不要为"全覆盖"在卫生间/卧室无差别部署高帧率 VLM 描述。

---

## 9. 建议的验收口径（把文档目标改成可测项）

沿用 `CAPACITY_ASSESSMENT §8` 的样本要求，补充三点：

1. **分层统计**：分别记录 YOLO 命中、门控放行/拦截（按原因）、窗口帧数、VLM 判定、最终事件数，这样才能定位误差发生在哪一层。
2. **延迟分解**：事发 → 首次取帧 → 门控确认 → 窗口完成 → VLM 返回 → 通知，分别记 P50/P95，而不是只看端到端总数。
3. **成本指标**：每路每天 YOLO/姿态/人脸/VLM 次数与单次耗时、排队时长、VLM 失败率——用于验证"相比 P0 下降 ≥70% 调用量"这类目标。

---

## 10. 本次交付边界

本次仅新增本评估文档（`docs/ASSESSMENT_2026-12-13.md`），**未修改任何 `.py`/`.html`/`.sh`/`.env`/数据库内容，也未执行启动、推流或测试命令改变运行状态**。所有变更均为 §8 中的方案建议，待确认后再分阶段实施。

---

## 11. 修复记录（2026-12-14，按最新启动脚本实施）

> 本节记录 12-13 评估之后的**已完成变更**。§1～§9 是 12-13 的历史评估与方案，保留原样以便对照；
> §3 的"当前现状"也是历史事实，不要再拿它描述今天的状态。
> 实施基线：启动脚本已换用新默认视频 `fall_mix_input.mp4`（9 次跌倒样本），支持文件名/路径指定。

### 11.1 已修复的缺陷（阶段 A3 + 阶段 B + D11/D13/D14 基础部分）

| # | 修复内容 | 关键文件 |
|---|---|---|
| D1 | `_poll_vlm` 从主取帧循环拆开；VLM 状态不再进 `_next_due` 的取帧节拍，全部规则在 VLM 时返回 `None`，主循环只低频轮询 future、不读帧不跑 YOLO | `pipeline/sampler.py` |
| D2 | `_pose_gate` 放行后清零 `pose_since`/`pose_hits`，进入 TRIGGERED 时也重置；`gates.pose` 增加 `persons`/`fall_candidates` | `pipeline/sampler.py` |
| D3 | 装配前显式探测 insightface/onnxruntime，缺依赖时 `face=None` 真正退回 P0 纯 VLM；`/api/health`、`/api/faces`、家人库页给出回退提示与 `model_ready`/`fallback`/`error` | `api/deps.py`、`api/routes.py`、`web/index.html` |
| D4 | 规则级 `face_threshold` 作为 `recognize(threshold=...)` 参数传入，识别器不再自行用全局阈值判 `known`；`FaceAssessment` 始终返回 `best_name`，门控不再依赖它非空 | `vision/face.py`、`pipeline/sampler.py` |
| D5 | `YoloPoseEstimator.estimate_all` / `FaceAssessment.per_face`：逐人、逐脸评估，任一人倒地或任一张脸非家人即放行，`gates` 记录对应框/脸 | `vision/pose.py`、`vision/face.py`、`pipeline/sampler.py` |
| D6 | `FrameItem` 增加 `source` 标记；`window_prefetch_frames` 按来源统计（不再用 `ts <= trigger_ts` 猜），另记 `window_main_frames`、`vlm_elapsed_s` | `pipeline/ring.py`、`pipeline/sampler.py` |
| D7 | VLM 失败进短重试（`CAMWATCH_VLM_ERROR_RETRY_S`，默认 2s）而非规则长冷却；`/api/status` 新增 `vlm_errors`/`degraded`，恢复后自动清除；写 WARNING 日志 | `pipeline/sampler.py`、`models.py`、`config.py` |
| D8 | 仅命中事件后冷却；未命中立即回 IDLE，恢复事件也不进长冷却 | `pipeline/sampler.py` |
| D9 | `VideoStream.open` daemon 线程 + `open_timeout_s` 硬超时；`probe` 真正使用 `timeout_s` | `streaming/source.py` |
| D10 | 预取线程与主循环各用一条独立 `VideoCapture`（预取流按 `prefetch_width` 缩放），不再共享锁与 drain 竞争 | `pipeline/sampler.py` |
| D11（基础） | `CAMWATCH_HOST` 默认 `127.0.0.1`（`.env`/`.env.example` 同步）；可选 `CAMWATCH_API_TOKEN` Bearer 鉴权覆盖全部 `/api` 与 API 文档；`/evidence` 静态挂载移除，证据图只经 `/api/incidents/{id}/frame`；前端统一带令牌、401 提示输入 | `config.py`、`api/main.py`、`web/index.html`、`scripts/start_all.sh`、`.env*` |
| D12 | overrides 白名单 `OVERRIDE_FIELDS` + `EventRule.model_validate`，API 层非法值返回 400；worker 重建走校验后的模型 | `pipeline/supervisor.py`、`api/routes.py` |
| D13 | 文档一致性系统修正（见 11.4）；`requirements.txt` 注释承诺的"退回纯 VLM"现已成为事实 | `docs/*`、`README.md`、`requirements.txt` |
| D14 | `--check` 补查 VLM 服务可达性、insightface/onnxruntime、YOLO/姿态权重**可加载性**（zip 内 `data.pkl`）；不可达/权重残缺时退出码 1 并明确告警；`/api/health` 暴露 `pose_ready`/`face_ready`/`detector_ready`/`vlm_reachable`/`errors` | `cli.py`、`api/routes.py` |
| D15 | 真实 Ollama 联调暴露：8 帧请求必被 400（上下文 8192 vs 8585 tokens）、6 帧 84.5s 超过 60s 超时。改为客户端按上下文预算自动裁帧（`max_frames`）、默认超时提到 180s、prompt 明确"字段名不得翻译/改写"、400 时把服务端正文带进 `error`；启动脚本加带重试的拉流就绪等待，消除 DESCRIBE 404 竞态 | `vision/vlm.py`、`config.py`、`api/deps.py`、`.env*`、`scripts/start_all.sh` |

**新增能力**：`CameraStatus.vlm_errors`/`degraded`、事件证据 `vlm_elapsed_s`/`window_main_frames`/`vlm_frames_used`/`vlm_frames_dropped`，均为 §9「延迟分解 / 分层统计」提供原始字段。

### 11.2 脏数据清理

- 删除 `incidents` 表中 **46 条 stub 演示事件**（`detail` 全为"演示模式：VLM 判定命中"、`confidence` 恒 0.92），删除其引用的 **46 张证据图**，证据目录现为空。
- 演示摄像头运行状态从 `triggered` 复位为 `stopped`；验证结束后再次复位。
- **保留**：1 个空间、5 条预置规则、1 个摄像头配置（其 `pull_url` 指向本机 mediamtx）、`data/test_videos/*.log` 历史日志（§3 的一手证据）。
- 清理前已备份数据库到 `data/camwatch.db.bak-20261214`（`app/data/` 在 .gitignore 内，不入库）。

### 11.3 验证结果（2026-12-14）

| 验证项 | 结果 |
|---|---|
| 6 套自测（原 5 套 + 新增 `tests/test_regressions.py` 11 项缺陷回归） | **全 PASS**；回归覆盖 D1/D2/D3/D4/D5/D6/D7/D8/D9/D10/D11/D12 |
| `bash -n` 全部脚本、`python -m compileall` | PASS |
| `.venv/bin/python -m camwatch.cli --check` | 正确报出 VLM 不可达 + 姿态权重残缺（退出码 1），不再"假通过" |
| `./scripts/start_all.sh --check` | PASS，正确解析新默认视频 13M |
| 按新脚本真实模式启动（非 stub） | `/api/health`: `stub=false`、`face_ready=false`、`vlm_reachable=false`；MQTT 已连；worker + 独立预取线程启动 |
| 分段链路 | `push.log` 推流 720p30 → 拉流验证通过 → 真实 YOLO 推理（手动抽帧确认检出 `person 0.795`）→ 主循环 `samples_total` 稳定增长；预取 `prefetch_frames` ≈ 4fps 稳定（D10 生效） |
| VLM 失败可观测（临时 schedule 规则实测） | 9s 内 `vlm_calls=3`、`vlm_errors=3`、`degraded=true`，短重试持续工作，未污染事件表；验证后已恢复原规则配置 |
| D12 实测 | 非法 override 返回 HTTP 400 与明确错误 |
| 收尾 | 服务停止、无残留 ffmpeg、8080 未监听；`incidents=0`，摄像头 `status=stopped` |

**启动脚本本身在验证中修掉一个真实缺陷**：去掉硬编码 `--host 0.0.0.0` 后，空数组在 macOS bash 3.2 + `set -u` 下报 `APP_ARGS[@]: unbound variable`，应用根本没起来；改为条件化传参后真实模式正常启动。

### 11.3.1 续测：Ollama 启动后的真实全链路（2026-12-14 01:07 之后）

用户启动本地 Ollama（`0.40.15`，`qwen2.5vl:7b`，`/api/tags` 正常）后继续验证，**A1 真实全链路已打通**。

**启动报错定位**：`INFO: Application startup complete.` 之后的 `[rtsp @ ...] method DESCRIBE failed: 404` 是启动竞态——`start_all.sh` 原本 `sleep 3` 后只探测一次就启动应用，mediamtx 在 ffmpeg 尚未发布 path 时对该路径的 DESCRIBE 返回 404；worker 有重连机制所以随后恢复，并非配置错误。已改为**最多 15 次、每次 1s 的就绪等待**，探针期间的 ffmpeg 报错重定向，只在最终失败时输出；修复后启动日志干净，`拉流验证通过（等待 1s）`，无 404。等待期间还发现并修掉 4 处「`$VAR` 紧跟全角标点被 bash 3.2 当成变量名」的隐患（`unbound variable`）。

**VLM 请求的两个硬故障**（这两项让上表的"分段链路"始终走不到落库）：

| 现象 | 根因 | 实测 |
|---|---|---|
| `POST /v1/chat/completions` 400 | Ollama OpenAI 兼容层按**每图固定 ≈1050 tokens** 估算（与图片分辨率无关），8 帧 ≈ 8400～8585 > 上下文 8192；`options.num_ctx` 与缩小图片都无效 | 1 图 1073、4 图 4199、6 图 6283、8 图 8367～8585 tokens；8 帧报 `request (8585 tokens) exceeds the available context size (8192 tokens)` |
| 60s 超时被判 VLM 失败 | 7B 本地多图推理很慢 | 单图 9.4～52.1s、4 图 34～36s、6 图 84.5s；真实事件 `vlm_elapsed_s` 达 113.052s / 104.931s |

修复：客户端按 `(context_tokens - prompt_tokens) / tokens_per_image` 算 `max_frames` 自动裁帧（8→7），`CAMWATCH_VLM_TIMEOUT` 默认 60→180，prompt 加"字段名必须是 Schema 里的英文字段，不得翻译、改写或增加"，400 时把服务端正文写进 `VlmVerdict.error`。另确认规则自带的完整 prompt + schema 能让模型稳定输出 `is_event`/`confidence`/`reason`；此前实验里出现 `{"人是否摔倒在地":"否"}` 是因为用了过短的自定义 prompt，不是实现缺陷。

**真实模式端到端结果**（`fall_mix_input.mp4`，非 stub）：

- 日志出现 `VLM 输入裁剪: 8 帧 -> 7 帧`，8 次 `POST .../chat/completions` 全部 **200 OK**，`vlm_calls=8`、`vlm_errors=0`、`degraded=false`。
- **落库 2 条真实 `fall` 事件**（`c634444404e8`、`46b8017356b8`，confidence 均 0.90，`is_event=true`，reason/description 完整），状态机进入 `cooldown 30s`；证据图 67K（640×360）经 `/api/incidents/{id}/frame` 返回 200 `image/jpeg`。
- **MQTT 通知端到端实测**：临时订阅 `camwatch/incident/#` 收到 `camwatch/incident/9b1ce76bdc98/fall`（QoS 1），payload 的 `incident_type`/`title`/`confidence` 与落库事件一致，说明 `on_incident → MqttNotifier.publish → emqx` 这一环也通了。
- 证据链完整：`window_frames=21`、`window_prefetch_frames=4`、`window_main_frames=17`、`vlm_frames_used=7`、`vlm_frames_dropped=1`、`vlm_elapsed_s=113.052`。D6 的来源口径、D15 的裁剪口径都可在真实事件上复核。
- 回归自测扩到 **12 项**（新增 D15 上下文预算裁帧 + 400 正文可观测），6 套仍全 PASS。

**本轮实测暴露的剩余问题**（比"跑通"更重要）：

1. **及时性目标不成立**：本次事件仅 VLM 一段就 113s，加巡检 0～5s + 窗口 4s + 门控，端到端远超 `P95 ≤ 15s`。§6 的结构性判断被实测证实；`vlm_elapsed_s` 现在能直接量化它，C1/C2 的优先级提高。
2. **姿态初筛实际未工作**：`yolov8n-pose.pt` 仍是 108KB 残缺权重（正常约 6MB），`_pose_gate` 捕获异常后放行，本次事件 `gates={}`。等于摔倒判定**完全依赖 VLM 单环节**，D2/D5 的修复尚未在真实模式生效。需删除该权重让 ultralytics 重新下载后重测。
3. **解码噪声**：双 `VideoCapture` + ffmpeg 循环推流下日志持续出现 `h264 corrupted macroblock` / `cbp too large` / `RTP bad cseq`，虽未断流，但说明 D10 之后解码链路的健康度需要单独观测。
4. 准确率仍无标注集：1 条命中只能证明链路可用，不能说明召回/误报（A2 未做）。

### 11.4 文档一致性同步清单

`README.md`、`requirements.txt`、`docs/USAGE.md`、`docs/USER_GUIDE.md`、`docs/REAL_MODE_SETUP.md`、`docs/PROJECT_SUMMARY.md`、`docs/P1_POSE_FACE.md`、`docs/CAPACITY_ASSESSMENT.md` 已同步：

- 监听/认证：`0.0.0.0` 示例改为 `127.0.0.1`、"没有登录认证"改为可选令牌鉴权的真实边界；配置表新增 `CAMWATCH_API_TOKEN`、`CAMWATCH_VLM_ERROR_RETRY_S`；API 表 `/evidence/...` 改为 `/api/incidents/{id}/frame`。
- 语义：冷却改为"仅命中后"；`window_prefetch_frames` 改为按来源统计（`pre_buffer_s=0` 恒 0）；`--check` 覆盖项；证据新增字段。
- D13 的三处不一致：`P1_POSE_FACE §4.2/§6` 明确"P1-3 只解耦了预取小图，姿态确认仍受 5s 巡检节拍"；"只分析最大的人"改为已逐框评估；`PROJECT_SUMMARY §5` 的"试点可用"改为"工程试点（未经真实样本验证）"；`P1_POSE_FACE §5.4` 补注 P95≤15s 与结构矛盾。
- 容量文档补记"每 worker 两条独立流，解码开销按路数 × 2 计"。
- 续测（11.3.1）后同步：`docs/USER_GUIDE.md`、`docs/REAL_MODE_SETUP.md` 的 `CAMWATCH_VLM_TIMEOUT` 改为 180，配置表新增 `CAMWATCH_VLM_CONTEXT_TOKENS`/`CAMWATCH_VLM_TOKENS_PER_IMAGE`/`CAMWATCH_VLM_PROMPT_TOKENS`，排障表新增"400 exceeds the available context size"与读超时两种情形的区分；`.env`/`.env.example` 同步新增三项并去掉"本地默认未起 Ollama"的过时注释。

### 11.5 仍未做（下一轮起点）

1. ~~**A1**：起 Ollama + `pull qwen2.5vl:7b`，用 `fall_mix_input.mp4` 打通真实全链路~~ **✅ 已完成**（见 11.3.1，含 1 条真实 `fall` 事件落库）。剩余：修好残缺的 `yolov8n-pose.pt` 后重测姿态门控（`gates` 目前为空）。
2. **A2**：基于证据链建标注评估集与分层指标（门控拦截原因、YOLO/VLM 耗时、排队时长仍需补记）。
3. **阶段 C**（须先有 A2 数据）：C1 分级触发 / C2 VLM 降级为异步复核 / C3 全局推理队列与 VLM 并发上限 / C4 状态类事件。
4. **阶段 D 剩余**：角色权限、CSRF、RTSP 凭据加密与日志脱敏、通知闭环、事件片段回放、一键部署。
5. D11 的令牌目前是"可选"：本机默认不设令牌也能匿名访问，仅靠默认监听 127.0.0.1 收敛暴露面——局域网部署前必须显式开启。
