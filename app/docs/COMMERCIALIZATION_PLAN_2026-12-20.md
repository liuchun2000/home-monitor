# 商用化能力扩展：修改方案与改动评估

> 日期：2026-12-20
> 性质：**仅方案与评估，未修改任何代码、配置或数据**（2026-12-20 19:52 已按当前版本复核，见 §0.1）
> 依据：`camwatch/` 全部源码、`mediamtx.yml`、`scripts/start_all.sh`、24 项自测、既有评估报告
> 三项产品取舍已确认：① 事件录像用现有 640px 主环帧（高清待需求触发再做）；② 静默期不补发；③ 撤防不停流

## 0. 范围

### 本次要做（10 项）

| 组 | 功能 |
|---|---|
| A | 静默时段 / 免打扰 / 告警去重聚合（**摄像头级别**） |
| B | 事件处置工作流 → 改为**事件标注**（状态 + 说明），并设计标注反哺识别的闭环 |
| C | 布防 / 撤防（在家 / 离家 / 夜间 / 日程 / 一键） |
| D | 录像取证与检索 4 条：事件触发录像 + 保留策略、事件↔片段关联与回放、事件检索分页导出、存储配额与清理 |
| E | 系统健康告警（摄像头离线、画面卡死、VLM 不可用、磁盘水位） |
| F | 一键部署与可分发配置 |
| G | HLS/WebRTC 实时预览替代 JPEG 轮询 |
| H | 真实评估集与分层指标 + 界面标记漏报/误报 |
| I | 空间级 ROI/隐私区、平面图、跨摄像头状态 |

### 本次明确不做

- 安全/账号/隐私合规大类（多用户、角色、HTTPS、凭据加密、审计日志等）全部不碰；
- 7×24 连续录像（D1 只做**事件触发**片段）；
- 其他 P2 项（多站点、传感器融合、许可证/API 版本化等）。

### 设计原则

1. **配置尽量进现有 JSON 列**：`Camera.data` / `Space` / `Incident.data` 都是 JSON，新增字段走 Pydantic 默认值即可，避免 SQLite migration；只有确实需要索引/查询的表（标注、漏报、健康告警、实体状态）才新建表。
2. **策略层与识别层解耦**：通知策略、布防、健康告警都做在 `on_incident` 回调/独立服务层，不侵入 `sampler.py` 的状态机；录像与评估复用已有窗口/证据数据。
3. **每项都带回退开关**：新增能力默认关闭或可一键关掉，行为回到当前版本。
4. **先复用现成组件**：`on_incident`、`CameraStatus`、`/api/health`、`FrameRing`、mediamtx 的 HLS/录制能力，能不写新链路就不写。

### 0.1 与当前版本的一致性核对（2026-12-20 19:52 复核）

方案初稿写于 10:19；此后仓库又合入 4 笔人脸识别相关提交（13:27 / 13:42 / 14:05 / 15:09），改动集中在 `sampler.py`、`models.py`、`config.py`。逐条复核结论：**方案可继续实施，无需返工，仅行号漂移 + 少量适配**。

| 锚点 | 方案记录 | 当前版本 | 结论 |
|---|---|---|---|
| 通知装配 | `deps.py:164 on_incident=notifier.publish` | 同位置，实际为 `notifier.publish if notifier else None` | 语义一致 |
| 通知实现 | `notify.py: MqttNotifier/NoopNotifier/build_notifier` | 未变 | 一致 |
| 事件落库回调 | `sampler.py:2382` | `_emit` 在 2429，落库 2514、回调 2523 | 行号漂移，语义一致 |
| 规则评估入口 | `sampler.py _step_rule` | 907 | 一致 |
| worker 同步 | `supervisor.py:87 sync/_signature` | 未变 | 一致 |
| 单帧证据 | `FrameRing` 300 帧 | 未变 | 一致 |
| 模型字段 | `Incident.note` / `review_status` | 未变；另新增 `coarse_notified`/`candidate_first` 一等字段 | 一致（新字段利于评估） |
| 分层证据 | `evidence.gates/vlm_*/window_*` | 全部保留 | 一致 |
| 状态字段 | `CameraStatus` 离线/卡顿/VLM 字段 | 全部保留，另增 per-rule `rules[]`、`delay_queue` | 更丰富，E 组直接复用 |
| 网关 | `record:no` / `hls:no` / `webrtc:no` | 未变 | 一致 |
| 部署脚本 | `start_all.sh:27` 硬编码 `VIDEO_DIR` | 实际在 25 行，仍硬编码 | 一致 |
| incidents API | 仅 `camera_id`+`limit` + note 端点 | `routes.py:591/608` 未变 | 一致 |
| 验收基线 | 22 项自测 | 现为 24 项（新增 onvif/timezone/log_rotate/mqtt_notify） | 基线已更新 |

**新增文件对方案的影响（均为利好或单点适配）：**
- `timeutil.py` 统一 `Asia/Shanghai`：A 组静默时段、C 组日程直接复用其 `now_local()`，不再另写时区换算。
- `rule_specs.py` 是预置规则的唯一事实来源，`sync_rules.py` 会覆盖线上规则 → **C 组把 `RuleArmPolicy` 放进 `EventRuleBase` 时，必须让 `sync_rules` 保留该字段**，否则一同步就丢布防矩阵。
- `streaming/shared.py` 单 RTSP 连接共享帧源：D1 录像取帧从此处取最新帧 + `FrameRing` 前 5s，不新开连接。
- `logrotate.py` 的"总量超限删最老"逻辑 → D4 `StorageManager` 可直接复用同一策略。
- `discovery.py`（ONVIF）与方案无交叉。

**结论**：A/B/D/F/G/H 不受影响可直接进入实施；C 组增加一条 sync_rules 适配要求；E 组因 `CameraStatus` 字段更全而更容易；D 组取帧路径按 shared 帧源微调。四波实施顺序维持不变。

---

## A. 静默时段 / 免打扰 / 告警去重聚合（摄像头级别）

### 现状锚点
- `api/deps.py:164`：`on_incident = notifier.publish`，所有通知直接透传，无任何策略。
- `notify.py`：`MqttNotifier.publish` 只管发，失败仅 warning。
- `sampler.py:2382`：事件落库后调用回调，`notify` 参数只区分 C2 粗判是否告警。
- `Camera` 模型没有任何通知相关字段。

### 设计

**1) 模型（`models.py`）** — 新增 `NotificationPolicy`，作为 `CameraBase` 的可选字段（摄像头级别；全局默认值放 `Settings`）：

```
class QuietWindow: start: str("HH:MM"), end: str("HH:MM"), days: list[int](0=周一), allow_critical: bool = True
class NotificationPolicy:
    enabled: bool = True
    quiet_windows: list[QuietWindow] = []
    dedup_window_s: float = 0.0      # 0=不去重；(camera_id, rule_id, incident_type) 相同即聚合
    dedup_scope: str = "rule"        # rule | type | camera
    summary_notify: bool = False     # 窗口结束时补发一条"同类 N 条"摘要
```

`CameraBase.notify_policy: NotificationPolicy | None = None`，`None` 表示沿用 `Settings.default_notify_policy`。这样不需要 DB migration，旧摄像头读出即"无策略 = 老行为"。

**2) 通知策略层（`notify.py` 新增 `PolicyNotifier` 包装器）**

- 实现同一 `Notifier` 协议，包裹真实 notifier；`deps.py` 里装配为 `on_incident = PolicyNotifier(MqttNotifier, db).publish`。
- 决策顺序（对每条 incident）：
  1. 查摄像头策略（按 `incident.camera_id`）→ 无策略直接放行；
  2. **静默时段**：复用 `timeutil.now_local()`（已统一 `Asia/Shanghai`）判断当前时刻 + 星期，跨天窗口（如 22:00–07:00）用"起点 <= 现在 或 现在 <= 终点"判定；命中且 `allow_critical=True` 且 `severity=critical` → 放行；否则记为 `suppressed`（事件照常落库，不缓存补发，避免延迟误导）——**已确认取舍：静默期不补发，时段结束不发历史消息，只落库 + 计数**；
  3. **去重/聚合**：`dedup_window_s > 0` 时以 `(camera, scope, type)` 为键在内存计数；窗口内首条放行并记 `aggregation_key`，后续只累计（`summary_notify=True` 时到窗口结束发一条摘要通知，主题 `camwatch/summary/...`）；
  4. 记录决策到事件 `evidence["notify_decision"] = {quiet, suppressed, dedup_skipped, group_count}` —— 这是评估"通知是否被策略吞掉"的唯一依据。
- 策略状态（当前是否静默、抑制计数）暴露在 `/api/status` 的每路状态里，前端运行状态页显示"免打扰中 / 今日抑制 N 条"。

**3) API**：无新增端点，复用 `PUT /api/cameras/{id}` 的 `notify_policy` 字段；`GET /api/cameras` 返回策略。`Settings` 增加 `CAMWATCH_NOTIFY_DEDUP_S` 等全局默认，写进 `.env.example`。

**4) 前端**：摄像头编辑弹窗加「通知策略」高级分组（静默时段可增删多行、严重级别穿透勾选、去重窗口秒数）；运行状态页加当前免打扰状态。

**5) 测试**：新增 `tests/test_notify_policy.py` — 跨天窗口、星期匹配、critical 穿透、去重窗口首条放行+N 条抑制、摘要开关、策略缺失回退透传。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 小—中：4 个文件（`models.py` / `notify.py` / `deps.py` / `index.html`）+ 1 个测试 + `.env.example` |
| 风险 | 低。策略层完全外挂，关掉 `notify_policy` 即回到今天的行为；唯一要注意的是静默时段的时区与跨天边界 |
| 依赖 | 无前置依赖；可与健康告警（E）共享 `PolicyNotifier` |
| 价值 | 直接解决夜间刷屏；告警不再"一有风吹草动就响"，是留存类能力 |

---

## B. 事件处置工作流 → 事件标注（状态 + 说明），及标注反哺识别

### 现状锚点
- `Incident.note: str` 是唯一人工字段（`db.update_incident_note` + `PATCH /api/incidents/{id}/note`）。
- `Incident.review_status` 是 **C2 的 VLM 复核状态**（confirmed/false_positive/pending/...），语义是"机器复核"，不能拿来做人工标注。
- `evidence` 里已有 `gates`、`verdict`、`confidence`、`vlm_elapsed_s`、`window_*`、`gates` 等分层原始字段（`sampler.py:2321-2363`）。

### 设计

**1) 数据模型：把 note 升级为结构化标注，保留兼容**

- `Incident` 新增 `annotation: IncidentAnnotation | None = None`：
  ```
  class AnnotationLabel(str, Enum):
      UNREVIEWED = "unreviewed"
      CONFIRMED = "confirmed"          # 人工确认是真事件
      FALSE_POSITIVE = "false_positive"# 人工判定误报
      IGNORED = "ignored"              # 看到了但不需要处理
      NEEDS_REVIEW = "needs_review"    # 存疑，待复盘
  class Annotation: label, reason, actor, annotated_ts, history: list[AnnotationEvent]
  ```
- `note` 字段**保留**（旧数据/旧客户端兼容），写入标注时把 `reason` 同步到 `note`；读取时若 `annotation is None` 但 `note` 非空，视为 `unreviewed + reason=note`。这样不改 DB schema（`data` JSON 列），也不需要数据迁移。
- 新表 `annotations`（`id, incident_id, label, reason, actor, ts`）用于**查询与统计**；事件 JSON 内保存最新状态 + 完整历史，两边双写。

**2) API**

| 端点 | 说明 |
|---|---|
| `PATCH /api/incidents/{id}/annotation` | `{label, reason, actor}` → 更新事件 + 写 annotations 表 + 同步 note |
| `GET /api/incidents/{id}/annotations` | 标注历史时间线 |
| `POST /api/incidents/batch-annotate` | 批量标注（ids + label + reason） |
| `GET /api/incidents?annotation_label=&space_id=&from=&to=&severity=` | 按标注/空间/时间/级别筛选（与 D3 的检索改造合并做） |
| `GET /api/incidents/export.csv` | 导出含标注列（与 D3 合并做） |

注意：`PATCH .../note` 保留但内部转调标注接口，前端统一走新端点。

**3) 前端**（事件记录页）
- 列表每行加彩色状态徽标（确认/误报/忽略/待复核）+ 说明摘要；
- 点开事件详情弹窗：原"备注"输入框改为「标注」区：状态单选 + 说明文本 + 处理人 + 时间线（谁在何时改成什么）；
- 批量勾选后可批量标注；导出按钮。

**4) 标注能否增强识别？——能，但走"评估/调参"路径，不走"直接训练"路径**

明确分层，按投入产出排序：

| 路径 | 做法 | 价值与风险 |
|---|---|---|
| ① 阈值标定（先做） | 把误报/确认样本的 `evidence.gates.pose.score`、`face.similarity`、`vlm.confidence` 做分布统计，给出每规则阈值建议报告 | 零训练成本、可解释；解决"门控阈值靠拍脑袋"的问题。风险低 |
| ② 难例回归集（必须做） | 标注样本 + 时间窗固化为 `eval set`，每次改 prompt/阈值/模型前跑一遍回归，比较误报/漏报 | 防止调参越调越差；是后续所有优化的安全网 |
| ③ VLM few-shot 示例（谨慎做） | 从确认/误报样本各选 2~3 条，把精简后的判定理由加入 `vlm_prompt` 的示例区 | 对语义类误报（把躺沙发判摔倒）有效；**受 token 预算约束**（`.env` 已有上下文裁帧机制），且有过拟合/隐私风险，必须可一键关掉 |
| ④ 人脸库修正（人工闭环） | "家人被判陌生人"的误报 → 引导补拍多角度照片；"确认 stranger" 暂不建库（用户本次不做合规能力，避免敏感数据扩张） | 直接改善陌生人规则，且符合数据最小化 |
| ⑤ 自动改阈值 / 微调模型 | **不建议本阶段做** | 家庭样本量小、分布漂移大，自动调参容易把系统调坏 |

实现上新增 `EvaluationService`（H 组共用）：`GET /api/evaluation/summary` 读取 annotations + incidents.evidence，输出分规则/摄像头的混淆矩阵、阈值分布、延迟分解；界面「评估」页展示。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 中：`models.py`、`db.py`、`routes.py`、`web/index.html` + 新表 + 2 个测试文件 |
| 风险 | 低。`note` 兼容层是关键，旧数据不能丢；`review_status` 与新 `annotation.label` 语义必须写进文档，避免 UI 混淆 |
| 依赖 | B 是 H（评估集）的前置；D3（筛选/导出）与 H 共用同一批 API 改造，建议一次做完 |
| 价值 | 把"人工看一眼就忘"变成可复用的调参资产；是识别准确率能否持续改善的基础设施 |

---

## C. 布防 / 撤防（在家 / 离家 / 夜间 / 日程 / 一键）

### 现状锚点
- `Supervisor.sync()`（`supervisor.py:87`）按摄像头/规则配置重建 worker；签名变化会重建 worker 并迁移冷却。
- `CameraWorker._step_rule()` 是规则评估入口；`RuleRuntime` 有状态机但不感知"模式"。
- 无 arm 相关表/API/配置。

### 设计

**1) 模式与数据模型**（新文件 `camwatch/arm.py`，新表 `arm_state` / `arm_schedules`）

```
ArmMode = home | away | night | disarm
ArmState: mode, since, source(manual|schedule|default), until_wall(临时布防到期)
ModeSchedule: id, days[0..6], start "HH:MM", end "HH:MM", mode, enabled, priority
RuleArmPolicy: per rule_id → {home: bool, away: bool, night: bool, disarm: bool}
```

- `RuleArmPolicy` 放进 `EventRuleBase`（JSON 列，默认四种模式全开 = 老行为）。
- `ArmState` 全局单例一行记录，进程重启后从 DB 恢复；`disarm` 表示全撤防（所有规则不评估，但流可继续用于 HLS 预览）。

**2) 执行链：不重建 worker**

- `Supervisor` 持有 `ArmService`，`sync()` 创建 worker 时把 `arm_service` 注入 `CameraWorker`；
- `CameraWorker._step_rule()` 开头检查：`if not arm_service.allows(rule): return`，跳过该规则的评估（采样/状态机不变，不产生事件）；
- API 切换模式时只调用 `arm_service.set_mode()` 并通知所有 worker 内存态刷新，**不触发 `supervisor.sync()`**，因此不会重建 worker、不丢冷却、不中断预览；
- 后台 tick（30s）根据 `arm_schedules` 计算目标模式：手动模式带 `until_wall` 时优先（临时布防），到期自动回落到排程模式；排程命中多个时取 `priority` 高者。

**3) 与现有能力的联动**

- 事件 `evidence` 增加 `arm_mode`（评估时按场景分层统计，如"在家模式的陌生人告警"要单独看）；
- 静默时段（A）可以选择"按模式覆盖"（夜间模式自动启用该摄像头的 quiet window），但 A 的摄像头策略仍独立可配；
- 标注（B）界面显示事发时的 `arm_mode`，帮助判断"家人回家被判陌生人"类误报；
- 隐私边界（**已确认取舍**）：**撤防不停流**——不因撤防而停止拉流，只停规则评估，保留实时预览；卧室/卫生间的画面采集最小化仍按现有建议由用户配置规则实现。

**4) API / 前端**

| 端点 | 说明 |
|---|---|
| `GET /api/arm/state` | 当前模式、来源、到期倒计时、下一次排程切换 |
| `POST /api/arm/mode` | `{mode, duration_s?}` 一键切换/临时布防 |
| `GET/PUT /api/arm/schedules` | 日程 CRUD |
| `GET /api/arm/policy` / `PUT` | 规则×模式矩阵（也可直接在规则编辑页改） |

前端：顶部常驻「布防状态条」（当前模式 + 倒计时 + 三个一键按钮 + 模式来源提示）；规则编辑页加"生效模式"勾选；新「布防日程」页。

**5) 测试**：`tests/test_arm.py` — 模式过滤不产生事件、切换不重建 worker（签名不变）、临时布防到期回落、跨天日程、优先级冲突、`disarm` 下预览仍可用。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 中：新增 `arm.py` + 2 张表 + 4 个端点；改 `models.py` / `supervisor.py` / `sampler.py`（仅 `_step_rule` 一行守卫）/ 前端 |
| 风险 | 中。主要风险是"切模式导致 worker 重建、冷却丢失"——方案已用"守卫而非重建"规避；其次是日程时区（复用已有 `Asia/Shanghai`） |
| 依赖 | 无前置；依赖标注 B 展示 arm_mode 才有完整评估价值 |
| 价值 | 商用家用监控最高频的日常操作；直接压低"家人被当陌生人"误报，也降低无效 VLM 开销 |

---

## D. 录像取证与检索（4 项）

### D1 事件触发录像 + 保留策略（不做 7×24）

**现状锚点**：`mediamtx.yml:49 record: no`（指南 §11 描述的是连续录像）；`FrameRing` 只有内存帧（300 帧上限）；`_EvidenceSnapshot` 在 `_emit` 时已冻结窗口帧。

**设计**：新增 `RecordingManager`（全局单例，每摄像头一个单线程执行器），在**门控通过/候选事件生成时**（`sampler.py` 中 `candidate` 落库或 `_submit_vlm` 之前）触发录制，不等 VLM 判定完成（事发到落库可达 15–120s，落库时才录已经晚了）：

- 录制内容：从 `FrameRing` 取触发前 `pre_s=5s` 的帧（**已确认取舍：用现有 640px 主环帧编码，实现简单、时间对齐好；不额外开高清子码流——若要高清片段需再加一路 FFmpeg 录制，待需求触发再做**，文档已注明；不足时用预取小图补，标记来源），加上触发后 `post_s=15s` 的实时帧；
- 编码：ffmpeg 子进程 + rawvideo pipe → `libx264`（`-preset ultrafast -crf 28`），固定 10fps；不足帧用上一帧补齐（`cv2.VideoWriter` 的 `mp4v` 兼容性差，不推荐）；ffmpeg 路径复用 `push_to_mediamtx.sh` 已依赖的二进制，配置 `CAMWATCH_FFMPEG`；
- 停止条件：事件落库后 + `tail_s=2s` 停止；VLM 超时/失败时最多 `max_s=30s` 自动停，避免无限录制；候选事件被复核为误报仍保留片段（供评估）；
- 输出：`data/clips/<camera_id>/<incident_id>.mp4`，回填 `Incident.clip_path` / `clip_meta {pre_s, post_s, fps, frames, codec, size_bytes}`；
- 保留：`retention_days=7` + `clips_max_bytes=10GB`，`StorageManager` 每天定时 + 启动时按最旧优先清理；删除事件时同步删片段（复用 `_cleanup_evidence_files` 的写法）。

**为什么不直接开 mediamtx 的 `record: yes`**：那是 7×24 连续录像，用户明确不要；事件触发必须依赖应用的事件语义，只能做在应用侧。

### D2 事件↔片段关联与回放

- `Incident` 新增 `clip_path` / `clip_meta`；`GET /api/incidents/{id}/clip` 返回 `video/mp4`（支持 `Range` 头以便拖动；先实现 FileResponse，Range 作为增强）；
- 前端事件行加「回放」按钮，弹窗 `<video controls>`；支持"证据图 + 片段"双视图；
- 片段与证据图统一走 `/api` 鉴权（安全项不改，但现有令牌机制天然覆盖）。

### D3 事件检索、分页、导出

- `GET /api/incidents` 扩展参数：`from` / `to` / `incident_type` / `severity` / `space_id` / `annotation_label` / `review_status` / `camera_id` / `page` / `page_size` / `sort`；保留旧的 `limit` 参数兼容；返回 `{items, total, page, page_size}`（旧客户端仍拿 list → 通过 `?legacy=1` 或响应包装兼容，需谨慎，建议新端点 `/api/incidents/search` 避免破坏现有客户端）；
- `GET /api/incidents/export.csv`：流式输出，上限 5000 行，字段含标注、arm_mode、分层指标、clip 路径；
- 前端：事件页筛选栏（时间范围、类型、级别、空间、标注状态）+ 分页 + 导出按钮。

### D4 存储配额与清理

- `StorageManager` 统一管理 `evidence_dir` 与 `clips_dir`：按 `retention_days` 和 `max_total_bytes` 清理最旧文件（证据图同步删对应 `Incident.frame_path` 或置空）；
- 清理结果写入 `/api/health`（`storage: {evidence_bytes, clips_bytes, limit_bytes, oldest_ts, cleaned_count}`），运行状态页显示磁盘水位（同时供 E 组健康告警使用）；
- 配置项：`CAMWATCH_CLIP_PRE_S` / `POST_S` / `MAX_S` / `FPS` / `CLIPS_DIR` / `CLIPS_RETENTION_DAYS` / `CLIPS_MAX_BYTES` / `FFMPEG`。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | **大**：新增 `recording.py` + `storage.py` + 改 `sampler.py`（触发点）/ `models.py` / `db.py` / `routes.py` / 前端事件页 / `.env.example` / 部署卷挂载；3 个测试文件 |
| 风险 | **中—高**。① 事发前帧质量受巡检/预取分辨率限制；② ffmpeg 编码增加 CPU 与磁盘；③ 清理误删证据 → 必须先标记再删、并做单元回归；④ 时间对齐（事件 ts vs 片段首帧）要写进 clip_meta |
| 依赖 | 依赖 B（标注导出）、H（评估集）共用检索 API；建议 D3 先做，D1/D2 随后 |
| 价值 | 把"一张截图"升级为"可回看的事发过程"，是取证与误报归因的核心；也是商用与传统监控差距最大的一块 |

---

## E. 系统健康告警

### 现状锚点
- `CameraStatus` 已有 `state`、`degraded`、`vlm_errors`、`stream_reconnects`、`last_frame_age_s`、`decoded_fps`、`stream_reconnect_reason` 等字段；
- `/api/health` 已有 `vlm_reachable`、`vlm_queue.backlog_alert`、`errors`；
- 但这些都只是"展示"，没有任何主动通知。

### 设计

新增 `HealthMonitor`（后台线程，30s tick） + 新表 `health_alerts`：

| 检测项 | 判据（全部要求持续 N 个 tick，避免启动抖动） | 级别 |
|---|---|---|
| 摄像头离线 | `state in (error, connecting)` 持续 60s，或 `stream_reconnects` 在 5 分钟内 > 3 | critical |
| 画面卡死 | `last_frame_age_s > stream_frozen_timeout_s`（默认 90s）或 `decoded_fps ≈ 0` 持续 60s | critical |
| VLM 不可用 | `vlm_reachable=false` 或 `degraded=true` 且 `vlm_errors` 持续增长，持续 60s | warning→critical |
| 磁盘水位 | `StorageManager` 用量 / 配额 ≥80% → warning；≥95% → critical | warning/critical |

- 状态机 `healthy → warning → critical → recovered`，每条告警记录 `since / last_seen / recovered_at`，恢复时补发"已恢复"通知；
- 通知复用 `PolicyNotifier`（A 组）：健康告警默认**穿透静默时段**（可配），走独立主题 `camwatch/health/<kind>`；
- 前端在运行状态页顶部加健康横幅，新「系统健康」小页列出当前告警与恢复历史。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 中：新增 `health.py` + 1 张表 + 改 `deps.py` / `routes.py` / 前端；1 个测试 |
| 风险 | 中。最大风险是"重启/配置热更新时的假告警"→ 用持续时间阈值 + 恢复抑制解决；磁盘判据依赖 D4 的 StorageManager |
| 依赖 | A（通知策略）、D4（存储用量）；可先做摄像头/VLM 两项，磁盘项等 D4 |
| 价值 | 把现有可观测性数据变成主动通知，复用现成通知链路，性价比很高；避免"摄像头掉了却以为在监控" |

---

## F. 一键部署与可分发配置

### 现状锚点
- `scripts/start_all.sh:27` 硬编码 `VIDEO_DIR="/Users/chunliu/work/github/video"`；
- 启动脚本依赖**已存在**的 mediamtx / emqx Docker 容器（按镜像名/端口探测，找不到就报错退出）；
- 无 Dockerfile、无 compose、无 Ollama 编排；`--check` 只体检本机环境。

### 设计

新增 `deploy/`：

| 文件 | 内容 |
|---|---|
| `Dockerfile` | Python 3.11-slim + `requirements.txt` + 非 root 用户；模型卷挂载，不把百 MB 权重烤进镜像 |
| `docker-compose.yml` | services: `camwatch`（build）、`mediamtx`（挂载 `mediamtx.yml` + `recordings`）、`ollama`（模型卷 + init 服务 `ollama pull qwen2.5vl:7b`）、`emqx`（**可选 profile**，通知关掉时不启动） |
| `.env.deploy.example` | 全部路径改为相对/变量：`CAMWATCH_DB=data/camwatch.db`、`CAMWATCH_EVIDENCE_DIR=data/evidence`、`VIDEO_DIR=./data/test_videos`（启动脚本读取） |
| `entrypoint.sh` | 容器启动自检（复用 `cli.py --check`）→ 等待 mediamtx/Ollama 就绪（复用现有 15 次探针逻辑）→ 启动 uvicorn |
| `README` 段落 | 三步部署：`cp .env.deploy.example .env` → `docker compose up -d` → 打开 `http://<主机>:8080` |

同时修改 `scripts/start_all.sh` / `push_to_mediamtx.sh`：去掉个人路径硬编码，默认值改为 `APP_DIR/data/test_videos`，允许 `VIDEO_DIR` 环境变量覆盖；保留现有容器探测作为"本机开发模式"，新增 `--compose` 走 compose 路径。

**HLS/录像卷**：compose 中把 `recordings`、`clips`、`evidence`、`known_faces`、`models` 都挂到宿主机 `data/` 下，避免容器重建丢数据。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 中：新增 5 个部署文件 + 改 3 个脚本 + 文档；不动核心 Python |
| 风险 | 中。Docker/网络/路径差异（macOS/Windows/Linux）需实测；首次 `ollama pull` 体积大、耗时长，要有进度提示；GPU profile 先不做（超出家庭默认需求） |
| 依赖 | 无前置，可**独立最先做**；D 组录像与 G 组 HLS 需要部署配置配合 |
| 价值 | 从"作者本机跑得起来"变成"别人照着三步能装"，是可分发/可交付的门槛 |

---

## G. HLS/WebRTC 实时预览替代 JPEG 轮询

### 现状锚点
- `mediamtx.yml:27-29`：`hls: no`、`webrtc: no`；
- `routes.py:424` `/api/cameras/{id}/snapshot` 从 worker 共享帧取 JPEG，前端按固定节拍轮询；看板九宫格同时轮询 9 路；
- `index.html` 无 `<video>` 播放器。

### 设计

1. **网关侧**：`mediamtx.yml` 打开 `hls: yes`（`hlsAddress: :8888`），WebRTC 作为可选（需要额外 UDP 端口映射，建议只在同 LAN 的 profile 开启）；保留 RTSP 给应用拉流。HLS 走网关自带鉴权（`authInternalUsers` 加只读用户），不与应用 API 令牌共用——这一点在方案里标注为已知暴露面（用户本轮不做安全项，但必须记录）。
2. **前端**：`hls.js` 本地化到 `web/vendor/hls.min.js`（离线可部署）；看板每格与实时弹窗改用 `<video>` + HLS 源 `http://<host>:8888/<path>/index.m4s`（ Safari 用原生 HLS，Chromium 用 hls.js）；保留"快照模式"开关，网关不可用时回退到现有 `/snapshot` 轮询。
3. **配置**：`CAMWATCH_PREVIEW_MODE=hls|snapshot|auto`（默认 `auto`：能连 HLS 就用，失败回退）；`CAMWATCH_HLS_BASE_URL`。
4. **评估口径**：预览延迟（HLS 典型 2–10s）、九宫格同时播放的 CPU/带宽、回退路径可用性。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 小—中：mediamtx 配置 + 前端播放器改造 + 配置/文档；无需改管道代码 |
| 风险 | 低—中。浏览器兼容与跨域 CORS、网关鉴权、HLS 延迟不像 WebRTC 那么低；建议先 HLS，WebRTC 作为可选增强 |
| 依赖 | F（部署暴露端口）配合；可与 D 组并行 |
| 价值 | 手机/多屏实时查看体验明显改善，同时把 9 路 JPEG 轮询的 API 压力转给专用媒体网关 |

---

## H. 真实评估集与分层指标 + 界面标记漏报/误报

### 现状锚点
- `USER_GUIDE.md §10` 已给出验收口径（召回/误报/P50-P95/VLM 调用量），但没有可执行的数据集与统计；
- `evidence` 已有分层原始字段（`gates`、`window_*`、`vlm_elapsed_s`、`vlm_queue_wait_s`、`vlm_inference_s`、`vlm_frames_used`）；
- 误报标注走 B 组；**漏报无法标注**（事件没产生），需要"时段负样本标注"。

### 设计

**1) 新表 `miss_reports`**：`id, camera_id, rule_id, start_ts, end_ts, kind(missed|no_event_interval), reason, created_by` —— 用户框选"这段时间发生了 X 但系统没报"或"这段时间本不该有告警"。

**2) 评估集导出**：`GET /api/evaluation/export?from=&to=&format=csv|jsonl` —— 合并 `incidents`（含 annotation、arm_mode、evidence 全字段、clip_path）与 `miss_reports`，按 `CAPACITY_ASSESSMENT §8` 口径生成；正例 ≥50–100/类、负例区间覆盖白天/夜间/遮挡/反光。

**3) 分层指标**：`GET /api/evaluation/summary?from=&to=&group_by=camera|rule`：
- 事件数 / 人工确认数 / 误报数 / 漏报数（漏报分母来自 `miss_reports`）；
- 每路每天误报数、分规则召回（确认 / (确认 + 漏报)）；
- 延迟分解 P50/P95：等待巡检 → 门控确认 → 窗口完成 → VLM 排队 → 推理 → 落库（复用已有 `analysis_delay_s` / `vlm_queue_wait_s` / `vlm_inference_s`）；
- VLM 调用量、失败率、排队积压；
- 全局默认关闭"自动判定是否达标"，只出数字，阈值由人决定。

**4) 前端**：新「评估」页 — 时间范围选择、指标卡、分层表格、"标记漏报"入口（选摄像头 + 拖时间段 + 选规则 + 说明）、导出按钮；事件页的"标记误报"直接走 B 组标注接口。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | 中：新增 `evaluation.py` + 1 张表 + 2 个端点 + 前端新页 + 1 个测试 |
| 风险 | 低—中。难点不是代码而是**用户要愿意标注**；UX 必须做到"框一段时间 = 一条漏报"，不能要求填复杂表单 |
| 依赖 | B（误报标注）；D3（检索/导出可复用）；建议 B → D3 → H |
| 价值 | 把文档里所有"工程估算"变成可验收数据；是从原型走向可承诺准确率系统的唯一路径 |

---

## I. 空间级 ROI/隐私区、平面图、跨摄像头状态

三个子功能互相独立，建议分三期做。

### I1 空间级 ROI / 隐私区

- `Space` 新增 `roi_polygons: list[list[tuple[float,float]]]`（归一化 0~1）、`privacy_masks: list[dict]`（矩形/多边形）；
- 处理点：`CameraWorker` 在 YOLO 结果出来后按 `space_id` 查 Space 配置，**检测框中心不在 ROI 内则不计入关联物**（不跑门控/VLM）；送 VLM 前对隐私区打马赛克/填充（在内存帧上做，不改变存储的证据图策略——需明确：证据图要不要也打码，建议按隐私区打码，避免隐私泄露）；
- 与现有 `roi.py`（人框放大）并存：前者是"空间区域过滤"，后者是"目标放大识别"，不冲突；
- 前端：空间编辑页提供画布拖拽画多边形（归一化坐标保存），预览叠加显示。

### I2 平面图

- `Space.floor_plan: dict {image_path, width, height, camera_markers: {camera_id: {x, y}}}`；上传图片存 `data/floorplans/`（base64 上传，与家人库一致，不引入 multipart 依赖）；
- 新「平面图」页：显示图片 + 摄像头点位，点击点位打开该路实时预览（G 组 HLS）与状态；
- 与 ROI 共用归一化坐标系，点位与 ROI 可在同一张图上编辑。

### I3 跨摄像头状态（宠物丢失等）

- **不复用** `vision/identity.py` —— 该文件明确"轨迹锚点绝不跨天、不跨摄像头"，职责不同；
- 新增 `EntityStateService` + 表 `entity_states`：`entity_key`（pet:名字 / person:姓名）、`kind`、`last_seen_camera`、`last_seen_ts`、`expected_zones`、`current_zone`；
- 由"宠物出现"事件与家人识别结果更新 `last_seen`；规则级配置 `missing_after_s`（如 30 分钟），超时产生 `pet_missing` 事件，重现时产生"已恢复"事件（不重复告警）；
- 无 ReID 时先做粗粒度："所有宠物在预期区域超过 N 分钟未出现"，不承诺识别具体某一只（与 `CAPACITY_ASSESSMENT §5.3` 的克制表述一致）；
- 前端：新「实体状态」小页显示各实体最后出现位置/时长/超时倒计时。

### 改动评估

| 维度 | 评估 |
|---|---|
| 规模 | **大**：三个子功能合计新增 2 个服务 + 2 张表 + 改 `models.py` / `sampler.py`（ROI 过滤与打码在帧路径上）/ 前端 3 个页面 |
| 风险 | **中—高**：① ROI 坐标必须按归一化存，换分辨率才不漂；② 隐私遮罩漏打 = 隐私事故，需要专门的回归测试确认"送 VLM 的帧确实已打码"；③ 跨摄像头状态依赖事件标注质量，误报会污染 last_seen |
| 依赖 | G（平面图点位点击预览）；B（宠物/人员实体命名与标注）；建议 I1 → I2 → I3，I3 最后做 |
| 价值 | I1 直接改善远处目标识别与隐私安全；I2 是家用监控常见的空间化交互；I3 补齐 PROJECT_SUMMARY 承诺的"宠物丢失"能力 |

---

## 总体改动评估与实施顺序

### 依赖关系

```mermaid
flowchart LR
  F[F 一键部署] --> D[D 录像取证]
  F --> G[HLS 预览]
  B[B 事件标注] --> H[评估集与指标]
  B --> I3[跨摄像头状态]
  A[静默/去重] --> E[系统健康告警]
  D4[D4 存储配额] --> E
  G --> I2[平面图点位预览]
  H --> I3
  C[布防/撤防] --> B
  I1[ROI/隐私区] --> I2
```

### 建议四波实施

| 波次 | 内容 | 理由 |
|---|---|---|
| 第 1 波（基础设施，可并行） | **F 部署**、**A 通知策略**、**B 事件标注** | 三者互不依赖；F 让系统可交付，A 止住打扰，B 为评估积累数据 |
| 第 2 波（闭环与可观测） | **D3 检索/导出**、**H 评估集**、**E 健康告警（摄像头/VLM 两项）** | 依赖第 1 波；把"看得见、查得到、出事能通知"补齐 |
| 第 3 波（取证与体验） | **D1/D2/D4 录像片段+回放+配额**、**G HLS 预览**、**C 布防/撤防** | 录像改造最大、布防影响面最广，放在数据基础之后 |
| 第 4 波（空间化能力） | **I1 ROI/隐私区** → **I2 平面图** → **I3 跨摄像头状态** | 风险最高、依赖最多，最后做 |

### 规模与风险总览

| 组 | 规模 | 风险 | 可回退性 |
|---|---|---|---|
| A 静默/去重 | 小—中 | 低 | 策略为空即老行为 |
| B 事件标注 | 中 | 低 | note 兼容层兜底 |
| C 布防/撤防 | 中 | 中 | 全模式默认开 = 老行为 |
| D 录像取证 4 项 | **大** | 中—高 | 开关关闭即不录制，不影响主链路 |
| E 健康告警 | 中 | 中 | 可单独关闭检测器 |
| F 一键部署 | 中 | 中 | 独立文件，不影响现有脚本 |
| G HLS 预览 | 小—中 | 低—中 | snapshot 回退 |
| H 评估集/指标 | 中 | 低—中 | 纯旁路，不影响识别 |
| I 空间化 | **大** | 中—高 | 各子功能独立开关 |

### 统一验收口径（沿用既有文档）

- 功能验收：每组新增自测通过；现有 24 项测试全绿；`python -m camwatch.cli --check` 与 `bash -n` 通过；
- 行为验收：新开关全部关闭时，现有 API 返回与行为与本方案实施前一致（回归基线）；
- 效果验收：H 组出第一版分层指标后，再按 `CAPACITY_ASSESSMENT §8` 的样本口径评估，不在没有数据时宣称任何准确率数字；
- 明确边界：本方案不触及安全合规项，局域网/公网暴露面维持现状，部署文档须继续写明"不要裸奔 8080"。

---

## 附：已确认取舍与暂缓项

1. **连续录像（7×24）不做**：用户明确只要事件触发；mediamtx 的 `record: yes` 保持注释状态。
2. **静默期不补发（✅ 已确认）**：静默期内只落库 + 计数，时段结束不发历史消息，避免用户看到过期消息产生误判；若后续需要摘要，走 A 组的 `summary_notify`。
3. **事件录像画质（✅ 已确认）**：用现有 640px 主环帧编码，不额外开高清子码流；若要高清片段需再加一路 FFmpeg 录制，待需求触发再做。
4. **撤防不停流（✅ 已确认）**：只停规则评估，保留实时预览；隐私场景仍靠"少开规则 + 隐私区"实现。
5. **标注不直接训练模型**：家庭样本量不足以微调，定位为评估集/阈值标定/few-shot 素材；自动调阈值暂不做。
6. **WebRTC 暂列可选**：先 HLS；WebRTC 的 UDP 端口映射与浏览器兼容成本高于收益。
