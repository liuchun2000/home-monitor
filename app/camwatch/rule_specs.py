"""预置事件规则的唯一事实来源（single source of truth）。

所有新建规则用到的人格提示词、VLM 输出契约、以及 5 条预置规则的完整参数，
都集中在本文件。修改规则初始化信息只需改这里：

  - 后端 ``models.DEFAULT_PROMPT`` / ``DEFAULT_VLM_SCHEMA`` 从本文件导入；
  - 后端 ``db._default_rules()`` 从 ``PRESET_RULES`` 构造 EventRule；
  - 前端新建规则通过 ``GET /api/meta/defaults`` 拉取本文件的默认值；
  - ``scripts/sync_rules.py`` 读取 ``PRESET_RULES`` 把线上规则同步到最新定义。

设计取舍：本模块刻意不 import models / db，只依赖标准库。枚举值（如
trigger_mode）用字符串表示，由消费方（db）转成 Pydantic 枚举，从而避免
``models <- rule_specs <- models`` 的循环导入。
"""

from __future__ import annotations

from typing import Any

# --------------------------------------------------------------------------- VLM 默认契约
# 全局共享一份：所有预置规则都用这份 schema，单条规则可在界面另行覆盖。
DEFAULT_VLM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_event": {"type": "boolean", "description": "画面中是否正在发生该事件"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reason": {"type": "string", "description": "判断依据，简短"},
        "description": {"type": "string", "description": "画面内容客观描述"},
    },
    "required": ["is_event", "confidence", "reason"],
}

DEFAULT_PROMPT = (
    "你是家庭安全监控分析助手。下面按时间顺序给出一组来自同一摄像头的连续画面。"
    "请判断画面中是否正在发生目标事件，只依据可见事实，不要臆测。"
    "只输出一个 JSON 对象、不要多余文字；每个字段直接给值，不要输出类型定义或 schema 结构。"
)

# prompt 结尾的统一格式指令——改动这一处，PRESET_RULES 的各条 prompt 自动带上。
# 明确禁止回显 schema 结构 / {"type","value"} 包装，规避 tokenhub 类服务的格式漂移。
PROMPT_OUTPUT_SUFFIX = (
    "只输出一个 JSON 对象、不要多余文字；每个字段直接给值，"
    "不要输出类型定义、schema 结构或 {\"type\",\"value\"} 包装。"
)

# --------------------------------------------------------------------------- 预置规则
# 每条规则的完整初始化字段（dict）。id/name/参数沿用历史折中值，vlm_prompt 是
# 线上现行定制版（保留 fall 的前置姿态复核、stranger 的身份判断等语义），结尾统一
# 拼 PROMPT_OUTPUT_SUFFIX，避免每处重复写格式指令。
# 注意：vlm_schema 不在这里逐条写——用全局 DEFAULT_VLM_SCHEMA（见上方取舍）。
PRESET_RULES: list[dict[str, Any]] = [
    {
        "id": "fall",
        "name": "摔倒",
        "description": "家中有人意外摔倒、躺地不起",
        "trigger_classes": ["person"],
        "object_min_confidence": 0.4,
        "idle_interval_s": 5.0,
        "active_interval_s": 0.25,
        "pre_buffer_s": 1.0,
        "window_s": 4.0,
        "vlm_max_frames": 8,
        "cooldown_s": 30.0,
        "severity": "critical",
        "use_pose": True,
        "pose_fall_threshold": 0.6,
        "pose_confirm_s": 2.0,
        "vlm_prompt": (
            "你是家庭安全监控分析助手。下面按时间顺序给出一组同一摄像头的连续画面。"
            "前置姿态检测已确认画面中至少一人较长时间保持倒地姿态，请复核是否有人摔倒、"
            "滑倒或被撞倒后躺在地上起不来。重点判断：是否有人平躺或侧卧于地面、是否持续不起、"
            "周围环境是否像意外倒地。正常躺卧在沙发/床上、弯腰捡东西、蹲下、坐下，都不算摔倒。"
            "即使画面没有完整展示从站立到倒地的过程，只要连续多帧清楚显示有人倒地且长时间不起，"
            "也应判定为事件。只依据可见事实，不要臆测。"
        ) + PROMPT_OUTPUT_SUFFIX,
    },
    {
        "id": "stranger",
        "name": "陌生人",
        "description": "出现非家庭成员的人",
        "trigger_classes": ["person"],
        "object_min_confidence": 0.45,
        "idle_interval_s": 3.0,
        "active_interval_s": 0.5,
        "pre_buffer_s": 0.0,
        "window_s": 3.0,
        "vlm_max_frames": 6,
        "cooldown_s": 60.0,
        "severity": "high",
        "use_face": True,
        "face_threshold": 0.45,
        "face_empty_as_stranger": True,
        "face_authoritative": False,
        "vlm_prompt": (
            "你是家庭安全监控分析助手。下面按时间顺序给出同一摄像头的连续画面。"
            "请判断画面中是否出现了不属于这个家庭的人（陌生人、快递员、上门维修人员等）。"
            "只依据可见事实，不要臆测身份。"
        ) + PROMPT_OUTPUT_SUFFIX,
    },
    {
        "id": "pet_appear",
        "name": "宠物出现",
        "description": "画面中出现猫或狗",
        "trigger_classes": ["cat", "dog"],
        "object_min_confidence": 0.35,
        "idle_interval_s": 5.0,
        "active_interval_s": 0.5,
        "pre_buffer_s": 1.0,
        "window_s": 3.0,
        "vlm_max_frames": 6,
        "cooldown_s": 60.0,
        "severity": "medium",
        "vlm_prompt": (
            "你是家庭安全监控分析助手。下面按时间顺序给出同一摄像头的连续画面。"
            "请判断画面中是否出现了猫或狗等宠物，并说明它在做什么（走动、进食、扒门、异常挣扎等）。"
            "只依据可见事实，不要臆测。"
        ) + PROMPT_OUTPUT_SUFFIX,
    },
    {
        "id": "window_open",
        "name": "窗户未关",
        "description": "窗户处于打开状态",
        "trigger_mode": "schedule",
        "idle_interval_s": 120.0,
        "window_s": 0.0,
        "vlm_max_frames": 1,
        "cooldown_s": 300.0,
        "severity": "medium",
        "vlm_prompt": (
            "你是家庭安全监控分析助手。请看这张画面，判断画面里的窗户是打开还是关闭的。"
            "以窗扇与窗框的位置关系为准；看不清或没有窗户时应判为未命中。"
            "只依据可见事实。"
        ) + PROMPT_OUTPUT_SUFFIX,
    },
    {
        "id": "water_leak",
        "name": "漏水",
        "description": "地面出现积水或渗水",
        "trigger_mode": "schedule",
        "idle_interval_s": 180.0,
        "window_s": 0.0,
        "vlm_max_frames": 1,
        "cooldown_s": 600.0,
        "severity": "critical",
        "vlm_prompt": (
            "你是家庭安全监控分析助手。请看这张画面，判断地面或墙边是否出现积水、渗水、反光水渍。"
            "注意区分：瓷砖正常反光、拖地后未干、地毯纹理，都不算漏水。"
            "只依据可见事实。"
        ) + PROMPT_OUTPUT_SUFFIX,
    },
]


def preset_prompt(rule_id: str) -> str | None:
    """取某条预置规则的现行 prompt（脚本/测试用）。"""
    for r in PRESET_RULES:
        if r["id"] == rule_id:
            return r["vlm_prompt"]
    return None


# --------------------------------------------------------------------------- 人脸分区 prompt
# 陌生人规则按人脸相似度分三档：
#   明确陌生人区（sim < threshold-band）：人脸是铁证，VLM 无权推翻，prompt 明确告知身份已定；
#   不确定带（[threshold-band, threshold)）：人脸拿不准，附 top1-2 家人参考照让 VLM 辅助比对；
#   家人区（sim >= threshold）：不告警、不进 VLM。
# 旧版 prompt 里的"家庭成员通常神态自然…陌生人常在门口徘徊…"是行为反推身份的误导源，
# 已在 PRESET_RULES 删除；运行期再兜底清一次，兼容历史库里已存的旧 prompt。

STRANGER_MISLEADING_SENTENCE = (
    "家庭成员通常神态自然、直接进门或做家务；陌生人常在门口徘徊、张望、按门铃。"
)

STRANGER_FACE_CONFIRMED_DIRECTIVE = (
    "【前置人脸比对已判定此人为陌生人】与家人库最高相似度 {sim:.2f}，判定阈值 {threshold:.2f}"
    "（陌生人确认线 {ceiling:.2f}）。身份已由人脸比对确定：你只需复核是否存在需要处置的可疑行为，"
    "不要重新判断身份，也不要因画面中的人神态自然、在室内活动等就推断其为家庭成员。"
)

STRANGER_FACE_UNCERTAIN_DIRECTIVE = (
    "【前置人脸比对结果不确定】最高相似度 {sim:.2f} 位于不确定带 [{ceiling:.2f}, {threshold:.2f})，"
    "单靠人脸无法确认身份。随附 {n} 张与画面人脸最接近的家人库参考照片（{refs}）。"
    "请把这些参考照片与监控帧中的人脸逐一比对：若确为同一人则判未命中；若明显不是同一人则判为陌生人。"
    "只依据可见外貌特征比对，不要臆测。"
)


def strip_stranger_misleading(prompt: str) -> str:
    """删除引导 VLM 用行为反推身份的旧句子（幂等，兼容历史 prompt）。"""
    return (prompt or "").replace(STRANGER_MISLEADING_SENTENCE, "")


def stranger_confirmed_prompt(
    base_prompt: str, *, similarity: float, threshold: float, ceiling: float
) -> str:
    """明确陌生人区：前置身份结论 + 清洗后的原始规则描述。"""
    directive = STRANGER_FACE_CONFIRMED_DIRECTIVE.format(
        sim=max(0.0, float(similarity)), threshold=float(threshold), ceiling=float(ceiling)
    )
    return directive + "\n" + strip_stranger_misleading(base_prompt)


def stranger_uncertain_prompt(
    base_prompt: str, *, similarity: float, threshold: float, ceiling: float,
    references: list[dict[str, Any]],
) -> str:
    """不确定带：附参考照说明，让 VLM 做外貌比对仲裁。"""
    labels = "、".join(
        f"{r.get('name') or '未知'} sim={float(r.get('similarity', 0.0)):.2f}"
        for r in references
    ) or "无"
    directive = STRANGER_FACE_UNCERTAIN_DIRECTIVE.format(
        sim=max(0.0, float(similarity)), threshold=float(threshold),
        ceiling=float(ceiling), n=len(references), refs=labels,
    )
    return directive + "\n" + strip_stranger_misleading(base_prompt)


# --------------------------------------------------------------------------- 规则字段展示元数据
# 通过 GET /api/schema/rules 暴露给前端/新客户端，作为「一个事件类型有哪些可配字段、
# 各自类型/边界/联动」的权威来源。与 models.EventRule 的字段一一对应。
#
# 说明：前端 web/static/modules/rules.js 已在启动时通过 loadRuleDefaults()
# 请求本端点，派生 RULE_FIELDS / RULE_FIELD_LIMITS / GATED_FIELDS / GATE_CONTROLS /
# RULE_HINTS；本 schema 即规则字段元数据的单一事实来源。
#
# 每项：field=字段名，label=中文标签，type=控件类型，section=common/advanced，
# limit=数值边界(可选)，gate=依赖开关/下拉(可选)。

RULE_FIELD_SCHEMA: list[dict[str, Any]] = [
    # 通用
    {"field": "name", "label": "名称", "type": "text", "section": "common"},
    {"field": "description", "label": "说明", "type": "text", "section": "common"},
    {"field": "trigger_mode", "label": "触发方式", "type": "select:object,schedule,motion", "section": "common"},
    {"field": "trigger_classes", "label": "关联物(逗号分隔)", "type": "csv", "section": "common"},
    {"field": "severity", "label": "级别", "type": "select:info,low,medium,high,critical", "section": "common"},
    {"field": "cooldown_s", "label": "冷却(s)", "type": "number", "section": "common",
     "limit": {"min": 0, "max": 86400, "step": 0.01, "unit": "s"}, "tip": "合法 0~86400s（1天）。防重复告警的静默期，过长会漏报。"},
    {"field": "use_face", "label": "启用人脸初筛", "type": "bool", "section": "common"},
    {"field": "face_empty_as_stranger", "label": "家人库空时见到人即陌生人", "type": "bool",
     "section": "common", "gate": "use_face"},
    {"field": "face_authoritative", "label": "以人脸比对为准（不调用 VLM）", "type": "bool",
     "section": "common", "gate": "use_face"},
    {"field": "save_evidence", "label": "保存证据图", "type": "bool", "section": "common"},
    # 高级
    {"field": "idle_interval_s", "label": "巡检周期(s)", "type": "number", "section": "advanced",
     "limit": {"min": 0.01, "max": 3600, "step": 0.01, "unit": "s"}, "tip": "合法 0.01~3600s，必须>0（为0会让取帧循环空转）。建议：实时事件 3~5s，状态类 120~180s。"},
    {"field": "active_interval_s", "label": "触发后周期(s)", "type": "number", "section": "advanced",
     "limit": {"min": 0.01, "max": 60, "step": 0.01, "unit": "s"}, "tip": "合法 0.01~60s，必须>0 且小于窗口时长。建议 0.2~1s。"},
    {"field": "pre_buffer_s", "label": "触发前缓冲(s)", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 300, "step": 0.01, "unit": "s"}, "tip": "合法 0~300s。超过预取缓冲能力（ring_max_frames/prefetch_fps）会被截断。"},
    {"field": "window_s", "label": "窗口时长(s)", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 3600, "step": 0.01, "unit": "s"}, "tip": "合法 0~3600s。object 模式必须>0；schedule 模式为 0（单帧快照）。"},
    {"field": "vlm_max_frames", "label": "送 VLM 帧数", "type": "number", "section": "advanced",
     "limit": {"min": 1, "max": 32, "step": 1, "unit": "帧"}, "tip": "合法 1~32 帧。实际送 VLM 还会按 token 预算再裁减。"},
    {"field": "confidence_threshold", "label": "VLM 置信阈值", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 1, "step": 0.01, "unit": ""}, "tip": "合法 0~1，建议 0.6。"},
    {"field": "object_min_confidence", "label": "关联物最低置信度", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 1, "step": 0.01, "unit": ""}, "tip": "合法 0~1，建议 0.35。"},
    {"field": "use_pose", "label": "启用姿态初筛", "type": "bool", "section": "advanced"},
    {"field": "pose_fall_threshold", "label": "倒地分阈值", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 1, "step": 0.01, "unit": ""}, "gate": "use_pose", "tip": "合法 0~1，建议 0.6。"},
    {"field": "pose_confirm_s", "label": "持续确认(s)", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 60, "step": 0.01, "unit": "s"}, "gate": "use_pose", "tip": "合法 0~60s。在巡检节拍上累计，太小无意义（详见下方关联说明）。"},
    {"field": "face_threshold", "label": "人脸相似度阈值", "type": "number", "section": "advanced",
     "limit": {"min": 0, "max": 1, "step": 0.01, "unit": ""}, "gate": "use_face", "tip": "合法 0~1，建议 0.45。"},
    {"field": "face_min_px", "label": "人脸最小像素(留空用全局)", "type": "number", "section": "advanced",
     "limit": {"min": 4, "max": 4000, "step": 1, "unit": "px"}, "tip": "按 全局→规则→摄像头 逐级覆盖，以更精确层级为准（可放宽可收紧）。留空=沿用上一级（规则未设则用全局 CAMWATCH_FACE_MIN_PX）。顶装俯拍脸小调低、通道平拍脸大调高。"},
    {"field": "motion_hold_s", "label": "运动保持(s)·C1", "type": "number", "section": "advanced",
     "limit": {"min": 0.1, "max": 120, "step": 0.1, "unit": "s"}, "gate": "trigger_mode:motion", "tip": "合法 0.1~120s，默认 8s。一次运动信号保持多久算运动期，应覆盖\"持续确认+窗口\"时长。仅 motion 模式有意义。"},
    {"field": "motion_threshold", "label": "运动帧差阈值·C1", "type": "number", "section": "advanced",
     "limit": {"min": 0.001, "max": 1, "step": 0.001, "unit": ""}, "gate": "trigger_mode:motion", "tip": "合法 0.001~1，默认 0.02。缩略帧灰度差像素占比阈值，超过即判定有运动。仅 motion 模式有意义。"},
    {"field": "candidate_first", "label": "候选先行告警·C2", "type": "bool", "section": "advanced"},
    {"field": "candidate_notify", "label": "粗判立即发告警·C2增强", "type": "bool", "section": "advanced"},
    {"field": "verdict_key", "label": "判定字段", "type": "text", "section": "advanced"},
    {"field": "verdict_value", "label": "判定命中值", "type": "text", "section": "advanced"},
    {"field": "confidence_key", "label": "置信字段", "type": "text", "section": "advanced"},
    {"field": "vlm_schema", "label": "VLM 输出 Schema (JSON)", "type": "json", "section": "advanced"},
    {"field": "vlm_prompt", "label": "VLM 提示词", "type": "textarea", "section": "advanced"},
]

# 表单顶部的字段关联提示（静态文案，与 models validator 口径一致）
RULE_FIELD_HINTS: list[str] = [
    "触发方式与窗口：`object`/`motion` 才有\"加密采样 + 时序窗口\"，要求「窗口时长」>0；`schedule` 是单帧快照，会忽略窗口时长/加密周期/前置缓冲，窗口时长保持 0 即可。",
    "加密周期 < 窗口时长：否则窗口只剩 1 帧，VLM 看不到\"从直立到倒地\"的过程。建议加密周期 ≤ 窗口的 1/3。",
    "C1 运动触发：`motion` 模式用帧差信号把发现节拍动态提到高频，静止后退回兜底巡检（静止倒地不漏检）。「运动保持」应 ≥ 持续确认+窗口时长；「运动帧差阈值」越小越敏感、也越易被光影误触发。需全局 `CAMWATCH_MOTION_ENABLED=1`。",
    "持续确认 与 巡检周期：pose_confirm_s 在每个评估点上累计，不是连续采样；确认时长小于巡检周期时延迟≈2×巡检周期。motion 模式在运动期走高频节拍可缓解这一点。",
    "C2 候选先行：开启后门控通过即先落一条候选事件（独立类型 `规则id_candidate`）。「粗判立即发告警」开=门控通过即告警（<3s），VLM 复核只更新状态、先发通知不撤回；关=粗判只落本地记录(coarse_only)不告警，VLM 命中才升级正式事件并补发告警、未命中静默标记误报（误报零打扰）。默认关闭。",
    "前置缓冲 与 容量：pre_buffer_s 超过预取环形缓冲能力（ring_max_frames ÷ prefetch_fps 秒）后会被截断，多余部分不生效。",
    "VLM 输出契约：「判定字段」「置信字段」必须出现在「VLM 输出 Schema」的 `properties` 里；「判定命中值」要与判定字段的 `type` 一致（boolean 用 true/false）。改判定字段时必须同步改 Schema，否则 VLM 仍按旧字段输出、判定永远不命中。",
    "数值超界会被拒绝；鼠标悬停任一输入框可看单项合法范围与建议值。",
]


def rule_schema_payload() -> dict[str, Any]:
    """组装 GET /api/schema/rules 的响应：字段元数据 + 预置规则 + 默认契约。"""
    return {
        "fields": RULE_FIELD_SCHEMA,
        "hints": RULE_FIELD_HINTS,
        "preset_rule_ids": [r["id"] for r in PRESET_RULES],
        "vlm_schema": DEFAULT_VLM_SCHEMA,
    }


__all__ = [
    "DEFAULT_VLM_SCHEMA",
    "DEFAULT_PROMPT",
    "PROMPT_OUTPUT_SUFFIX",
    "PRESET_RULES",
    "preset_prompt",
    "STRANGER_MISLEADING_SENTENCE",
    "strip_stranger_misleading",
    "stranger_confirmed_prompt",
    "stranger_uncertain_prompt",
    "RULE_FIELD_SCHEMA",
    "RULE_FIELD_HINTS",
    "rule_schema_payload",
]
