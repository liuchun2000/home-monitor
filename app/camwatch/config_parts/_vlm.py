"""VLM 判定配置：网关、重试/队列/上下文预算、降级与探测。"""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

from ._env import _env_bool, _env_float, _env_int, _env_str


class VlmSettings(BaseModel):
    # VLM (OpenAI 兼容)
    # 调试开关：默认不跳过 VLM；设为 0 时保留采样和 P1 门控，仅跳过 VLM 与事件判定。
    vlm_enabled: bool = Field(default_factory=lambda: _env_bool("CAMWATCH_VLM_ENABLED", True))
    vlm_base_url: str = Field(
        default_factory=lambda: os.getenv("CAMWATCH_VLM_BASE_URL", "http://127.0.0.1:11434/v1")
    )
    vlm_api_key: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_API_KEY", "ollama"))
    vlm_model: str = Field(default_factory=lambda: os.getenv("CAMWATCH_VLM_MODEL", "qwen2.5vl:7b"))
    # 7B 多图 VLM 实测单图 10~50s、6 图可达 85s，60s 会把正常请求判成失败
    vlm_timeout_s: float = Field(default_factory=lambda: _env_float("CAMWATCH_VLM_TIMEOUT", 180))
    # VLM 请求失败后的短重试间隔（不进入规则的长冷却，避免静默漏报）
    vlm_error_retry_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_VLM_ERROR_RETRY_S", 2.0)
    )
    # 错误分类重试（块①）：只对瞬态错误（429/5xx/网络）有限重试，确定性错误（4xx/
    # 缺依赖/JSON）直接判失败。重试对同一帧窗口重新提交，不重走门控、不重发候选。
    vlm_error_classify: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_VLM_ERROR_CLASSIFY", True)
    )
    vlm_max_retries: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_MAX_RETRIES", 2)
    )  # 瞬态错误最多重试次数（不含首次）

    # C3 全局 VLM 队列（P1 起默认开启）：
    # 所有 worker 共享一个调度器，按 severity 优先级排队，并发上限对齐 Ollama。
    # 不开时并发压在 Ollama 内部排队，客户端完全不可见、无上限、无超时。
    vlm_global_queue_enabled: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_VLM_GLOBAL_QUEUE", True)
    )
    vlm_max_concurrency: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_MAX_CONCURRENCY", 1)
    )  # 全局在途 VLM 请求上限；1=对齐 Ollama 默认串行
    vlm_queue_max: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_QUEUE_MAX", 8)
    )  # 等待位容量，满时按优先级挤占/丢弃
    # P1：排队等待超时（秒）。0=不限。避免 queue_max × 单次 VLM 耗时的不可见挂起。
    vlm_queue_wait_timeout_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_VLM_QUEUE_WAIT_TIMEOUT", 240)
    )
    # 连续 N 次采样队列深度上升即判"积压且越来越多"，写进 stats / /api/status / 前端
    vlm_backlog_streak: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_BACKLOG_STREAK", 4)
    )
    # 上下文预算（模型配置参数）：请求输入预算 = CONTEXT − OUTPUT_RESERVE，
    # 客户端据此在提交前自动裁帧：上限 = (CONTEXT − OUTPUT_RESERVE − PROMPT) / TOKENS_PER_IMAGE
    # （再扣除家人参考照张数）。
    # 现场实测 qwen2.5vl 每图实际约 1900~2000 tokens（远高于早期按 1050 写的值），
    # 估算偏低会放过超限请求直接 400；客户端识别到 400 超限（错误码/文案，不依赖
    # 服务端返回 token 数字）后会帧数减半重试，次数见 CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES。
    vlm_context_tokens: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_CONTEXT_TOKENS", 8192)
    )
    vlm_output_reserve_tokens: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS", 512)
    )
    vlm_tokens_per_image: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_TOKENS_PER_IMAGE", 2000)
    )
    # 指令/输出示例/帧标签的保守 token 预算（中文约 1 token/字）。运行期还会按
    # 实际 prompt 长度动态取 max（见 VlmClient.frame_limit），长 prompt 自动少送一帧。
    vlm_prompt_tokens: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_PROMPT_TOKENS", 800)
    )
    # 上下文超限（400）时的"帧数减半重试"次数（不含首次请求）。
    # 不依赖服务端返回 token 数字：不同网关文案各异（Ollama 纯文本 / TokenHub
    # 400003 JSON / vLLM maximum context length），识别到超限就把本次帧数减半重试，
    # 最低 1 帧；减到 1 帧仍超限则判失败。0=关闭自愈；1（默认）= 最多减半一次。
    vlm_context_overflow_retries: int = Field(
        default_factory=lambda: _env_int("CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES", 1)
    )
    # 是否向服务端发送 response_format=json_object（默认关）。
    # TokenHub 等网关对该参数有 400006 CodeUnsupportedFormat，写死会导致稳定 400；
    # 项目自身已有宽松 JSON 解析 + 字段别名 + Schema 校验兜底，不依赖它。
    vlm_response_format: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_VLM_RESPONSE_FORMAT", False)
    )
    # 未命中退避（秒）：OBJECT 规则 VLM 判未命中后短暂冷却，压住"人持续躺地 /
    # 宠物常驻 / YOLO 误检"造成的周期性重复调用。0=关闭（旧行为，立即回巡检）。
    # 人脸不确定带仲裁未命中不受此值限制（至少按规则 cooldown_s 退避）。
    vlm_miss_backoff_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_VLM_MISS_BACKOFF_S", 0)
    )

    # VLM 失败降级到姿态判定（仅 use_pose 的规则，当前=摔倒）：
    # 默认关闭，保持"VLM 不可用则不出事件"的保守行为。开启后：确定性错误
    # （403/401/404/契约不匹配/解析失败）立即降级、瞬态错误重试耗尽才降级，
    # 用姿态门控快照直接发一条带 POSE_FALLBACK 标记的摔倒告警，不等 VLM。
    vlm_fallback_to_pose: bool = Field(
        default_factory=lambda: _env_bool("CAMWATCH_VLM_FALLBACK_TO_POSE", False)
    )
    # 降级态下探测 VLM 是否恢复的间隔（秒）：全局节流，多个规则/摄像头共享一个节拍，
    # 避免 VLM 持续不可用时被 N 个规则各探一次放大调用量。探测成功即清降级标志。
    vlm_probe_interval_s: float = Field(
        default_factory=lambda: _env_float("CAMWATCH_VLM_PROBE_INTERVAL_S", 30)
    )
