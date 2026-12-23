# `track_enabled` 用法说明：锚点式跨帧身份跟踪开关

> 本文说明 `CAMWATCH_TRACK_ENABLED` 及相关参数的**配置位置、作用域、生效链路、运行时行为和回退方式**。
> 它是人员识别优化方案（阶段 1）的总开关，代码对应 `camwatch/vision/identity.py`、`pipeline/sampler.py`（构造与跟踪器选择）与 `pipeline/worker_parts/_schedule.py` / `_gate.py`（每帧分流与门控）。
>
> 一句话结论：**全局配置，一路开=全开；但锚点状态严格按摄像头隔离，绝不跨路共享。**
> 日期：2026-12-18

---

## 1. 它是什么

`track_enabled` 决定陌生人/家人识别走哪条路径：

| 取值 | 识别路径 | 说明 |
|---|---|---|
| `0`（默认） | 逐帧判定 | 每帧独立检测人脸、比对、出结论。人走动时人脸忽大忽小，身份结论可能上下跳（漂移） |
| `1` | 锚点式跨帧继承 | 用 ByteTrack 给 person 加 `track_id`；一条轨迹内前几帧清晰时建"身份锚点"，后续模糊帧/侧脸/背对帧继承这条轨迹的身份，不再各自误判 |

设计目标：**增加可识别帧、减少因走动造成的识别漂移**。判定粒度从"帧"上移到"轨迹"。

---

## 2. 配置位置与作用域

### 2.1 配置在哪

- **唯一入口**：环境变量 `CAMWATCH_TRACK_ENABLED`，写在 `.env`（模板见 `.env.example` 第 60–73 行）。
- **代码定义**：`camwatch/config.py:126` 的 `Settings.track_enabled` 字段，`default_factory=lambda: os.getenv("CAMWATCH_TRACK_ENABLED", "0") == "1"`。
- **默认值 `0`**：不开开关，行为与改造前完全一致。

```bash
# .env
CAMWATCH_TRACK_ENABLED=1    # 改为 1 开启，0 关闭
```

### 2.2 作用域：**全局默认 + 单路覆盖（三态）**

开关有两层，最终取值"单路优先、全局兜底"：

| 层 | 配置位置 | 默认 | 作用 |
|---|---|---|---|
| 全局默认 | `.env` 的 `CAMWATCH_TRACK_ENABLED`（`Settings.track_enabled`） | `0`（关） | 所有未单独设置的摄像头的默认值 |
| 单路覆盖 | `Camera.track_enabled`（`models.py:CameraBase`） | `None`（沿用全局） | 对某一路强制开/关，忽略全局 |

三态语义（由 `sampler.py:resolve_track_enabled()` 统一解析）：

| `Camera.track_enabled` | 含义 | 最终值 |
|---|---|---|
| `None`（默认） | 沿用全局 | = `settings.track_enabled` |
| `True` | 本路强制开 | 开（无视全局） |
| `False` | 本路强制关 | 关（无视全局） |

启动链路：`cli.py` 用 `Settings.load()` 加载一次全局配置成单例 → `build_state(settings)` → `Supervisor` → 每个 `CameraWorker` 用 `resolve_track_enabled(camera, settings)` 算出本路最终值。所以**不开覆盖时行为与纯全局一致**；要按路控制，在对应摄像头配置里设 `track_enabled` 即可。摄像头配置字段的变化会进入 supervisor 的配置签名，保存后自动热更新管道、重建 worker 生效。

> Web UI：摄像头编辑弹窗的「高级配置」折叠区里有「跨帧身份跟踪」三态下拉（沿用全局 / 本路强制开启 / 本路强制关闭），默认收起、默认沿用全局（即不开）。新增摄像头默认也是沿用全局。

### 2.3 但要区分：配置 ≠ 状态，且状态始终按路隔离

| 维度 | 作用域 | 依据 |
|---|---|---|
| **开关配置**（`track_enabled`） | 全局默认 + 单路三态覆盖 | `resolve_track_enabled()` |
| **锚点状态**（`IdentityTracker`） | 每摄像头独立，key = `(camera_id, track_id)` | `sampler.py`，每路一个实例 |
| **跟踪检测器**（ByteTrack 实例） | 每摄像头独立 | `sampler.py`，避免 persist 状态跨路串号 |

即：无论开关从哪层拨动，各路都是各建各的锚、各跟各的轨迹，数据不共享。这符合方案 §2.6 的"多路严格隔离"要求。

---

## 3. 六个参数一览

全部定义在 `config.py:126-148`，全部读环境变量，全部是全局配置。

| 环境变量 | 代码字段 | 默认 | 含义 |
|---|---|---|---|
| `CAMWATCH_TRACK_ENABLED` | `track_enabled` | `0` | 总开关。`0`=关闭走逐帧判定；`1`=开启跨帧身份继承 |
| `CAMWATCH_TRACK_ANCHOR_MIN_PX` | `track_anchor_min_px` | `96` | 人脸短边 ≥ 此值才有资格建锚 |
| `CAMWATCH_TRACK_ANCHOR_MIN_DET` | `track_anchor_min_det` | `0.6` | 检测分（`det_score`）下限，与上一项同时满足才算"高质量帧" |
| `CAMWATCH_TRACK_ANCHOR_TOPK` | `track_anchor_top_k` | `3` | 连续 top-K 个高质量帧身份一致才建锚，防首帧误锁 |
| `CAMWATCH_TRACK_MAX_AGE_S` | `track_max_age_s` | `3.0` | track 多久未见则归档（秒） |
| `CAMWATCH_TRACK_GRACE_S` | `track_grace_s` | `2.0` | 锚点宽限期，扛短时遮挡 |

> 注意：环境变量名里 top_k 是 `_TOPK`（无下划线），代码字段是 `track_anchor_top_k`，两者拼写不同，改配置时按上表对应。

**为什么 `MIN_PX=96` 这么高**：基线实测现场证据帧人脸仅 21~30px，远景单帧根本达不到建锚门槛——这是**刻意设计**：只有走近的清晰帧才建锚，其余帧靠继承。现场可用 `scripts/calibrate_face_threshold.py` 重新标定后再调整。

---

## 4. 生效链路（代码走到哪）

### 4.1 启动期：读开关，建跟踪器

`sampler.py:CameraWorker.__init__`：

```
settings.track_enabled
  ├─ self.identity = IdentityTracker(...)              # line 130，按 6 个参数建锚状态机
  ├─ self.track_enabled = resolve_track_enabled(...)   # line 137，全局/摄像头三态覆盖
  └─ if self.track_enabled:                            # line 144-168
       ├─ 注入的 detector 自带 track() → 复用（如 StubDetector / 第三方 TrackableDetector）
       ├─ 否则由显式注入的 track_factory() 创建每路独立跟踪器（仅内置 YoloDetector 时由 deps 提供）
       └─ 两者都没有 → 关闭该路跟踪并告警，绝不静默回退到内置 YoloDetector
```

关闭时 `IdentityTracker` 仍会构造，但不被任何门控调用，**零开销、行为等同旧版**。第三方 detector 若未实现 `track()` 且未注入 `track_factory`，该路会关闭跟踪并告警，不会被静默旁路为 YOLO（见 `docs/PLUGIN_DEVELOPMENT.md`）。

### 4.2 每帧：detect / track 分流

`pipeline/worker_parts/_schedule.py:235-250`：

```
if self.track_enabled and self._track_detector is not None:
    detections = self._track_detector.track(frame)   # 带 track_id
    self.identity.prune(ts)                          # 顺带清理过期锚
else:
    detections = self.detector.detect(frame) if self.detector else []   # 原路径，无 track_id
```

`track()` 抛异常时自动回退 `detect()`，不会让整条链停摆。

### 4.3 门控期：身份继承或落回原逻辑

`pipeline/worker_parts/_gate.py:201`（`_identity_gate`）：

- `track_enabled=0` → 直接返回 `None`，调用方 `_face_gate` 完全走原来的逐帧三档判定；
- `track_enabled=1` → 把逐帧人脸结果按 bbox 归属到各 person track：
  - **无脸但有 person 框**（背对/侧脸/低头）且已有锚 → 继承锚身份（家人跳过 / 陌生人放行）；
  - 明确区（家人 `sim≥threshold` 或陌生人 `sim<ceiling`）→ 喂给 `IdentityTracker.observe` 建锚/更新；
  - 不确定带 `[ceiling, threshold)` → 不建锚，落回原逻辑由 VLM/以人脸为准处理；
  - 仍在候选期（未达 top-K）或无有效 `track_id` → 返回 `None`，落回原逐帧门控。

---

## 5. 开启后的预期行为

| 场景 | 关闭（逐帧） | 开启（锚点继承） |
|---|---|---|
| 家人正脸走近→侧脸→背对离开 | 每帧各自判，侧脸/背对帧可能因判不出而跳过或误判 | 前几帧建家人锚，后续帧继承，全程身份唯一、不误报 |
| 陌生人走动 | 小脸帧 sim 波动，结论跳变 | 建陌生人锚后稳定继承，检出更稳 |
| 多人同框 | 逐帧判 | 按 `(camera_id, track_id)` 一人一锚，bbox 归属防止身份污染 |
| 短时遮挡 | —— | 宽限期内锚点保留，回来继续继承 |
| 长时间离开再进 | —— | 原 track 超时归档，按新 track 重新建锚 |

---

## 6. 回退与验证

### 6.1 一键回退

```bash
# .env
CAMWATCH_TRACK_ENABLED=0
```

重启服务即可。关闭后所有门控一行不改地走原逐帧逻辑，锚点不再被使用。这是阶段 1 的核心安全保证。

### 6.2 验证开关是否生效

1. **确认配置读入**：启动日志 / `Settings` 中 `track_enabled` 为 `True`；
2. **看事件证据**：开启后 stranger 事件的 `evidence.gates.face` 会多出 `anchor_source` / `track_id` / 身份来源字段（`sampler.py` 证据增记）；
3. **看日志**：跟踪实例创建、建锚/继承会有对应 INFO；
4. **按验收口径对比**：客厅机位，家人进出 + 朋友来访，对比 `CAMWATCH_TRACK_ENABLED=0/1` 两组数据，指标见方案 §6.3。

### 6.3 相关测试

```bash
cd app
.venv/bin/python tests/test_identity.py        # 建锚/继承/隔离/宽限期/EMA/开关回退
.venv/bin/python tests/test_identity_gate.py   # 门控集成：track_enabled=0 恒 None、继承路径
```

---

## 7. 已知限制与注意事项

1. **⚠️ 5 秒巡检节奏下 ByteTrack 轨迹必断**：当前主循环仍是低频取帧，只有触发后的加密窗口内 track 连续。要吃到"覆盖率大幅提升"的完整收益，需把跟踪挂到 prefetch 高频节拍（方案 §2.4 后续项）。仅打开开关只能拿到部分收益。
2. **单路覆盖默认关闭**：`Camera.track_enabled` 默认 `None`（沿用全局），不会自动开；需在该路「高级配置」里显式选「强制开启」才生效。全局与单路的优先级见 §2.2。
3. **算力开销**：开启后每路加载独立 YoloDetector 实例（多一份模型内存，仅内置检测器由 `track_factory` 创建；第三方检测器须自行实现 `track()`），person 检测频率提高；N100/16GB 这类低功耗机 4~6 路会吃紧。
4. **仍然零新增模型**：阶段 1 只加 ultralytics 内置的 ByteTrack（算法，非模型），人脸比对模型 `buffalo_l` 不变。
5. **投票逻辑未改**：`_face_vote_step` 保留原全局票作兜底；建锚本身已是 top-K 确认，二者叠加不冲突（见方案 §9 实现注记）。

---

## 8. 常见问题

**Q：改了 `.env` 没生效？**
A：`Settings.load()` 只在启动时读一次，改完需重启服务。

**Q：只想给大门这一路开跟踪，客厅不开？**
A：可以。把全局 `CAMWATCH_TRACK_ENABLED=0` 保持不变，再到「摄像头」页编辑大门 →「高级配置」→「跨帧身份跟踪」选「本路强制开启」，客厅保持「沿用全局」即可。保存后管道热更新生效（见 §2.2）。

**Q：单路覆盖为什么在编辑弹窗里找不到？**
A：它在摄像头编辑弹窗的「高级配置」折叠区里，默认收起，需点开「高级配置」。这样设计是为了不打扰普通用户，默认不开。

**Q：开了之后误报变多？**
A：先回退 `=0` 确认是否由跟踪引起；再用 `calibrate_face_threshold.py` 重标 `ANCHOR_MIN_PX/ANCHOR_MIN_DET`，或调大 `ANCHOR_TOPK` 让建锚更保守。不要带着漂移上生产（方案 §6.3）。

**Q：锚点会跨天复用吗？**
A：不会。锚点是短时轨迹级缓存，`MAX_AGE_S`/`GRACE_S` 到期即销毁，绝不跨天；跨天稳定身份只由家人脸库负责（方案 §2.5）。

---

## 9. 相关文档

- [OVERVIEW_AND_DEPLOY.md](OVERVIEW_AND_DEPLOY.md)：功能状态、部署与运维（现行口径）
- [USER_GUIDE.md](USER_GUIDE.md)：完整配置表与参数说明
- `.env.example`：全部开关的模板注释
