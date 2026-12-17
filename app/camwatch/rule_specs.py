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
]
