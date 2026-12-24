"""OpenAI 兼容 VLM 客户端：多帧输入、上下文预算裁剪与契约校验。

一次 ``analyze()`` 的流程：按 ``frame_limit`` 扣除参考照与输出预留后裁剪监控帧
（保留首尾，因为摔倒判定依赖「变化前」与「持续不起」两端证据）→ 拼装
chat/completions 请求（参考照最多 2 张 + 监控帧 + 格式指令）→ 宽松解析响应并校验
Schema → 按规则声明的 verdict_key / confidence_key 解释出 ``VlmVerdict``。

设计取舍：
  - 上下文超限（400）时仅对本次请求把帧数减半重试，不修改实例预算：``VlmClient``
    是全局单例，一次超限若写回预算会污染后续所有摄像头的请求；各网关 400 文案不同，
    统一按错误码/文案识别超限，减到 1 帧仍超限则判失败；
  - 契约不匹配单独归类为 contract_mismatch（确定性错误），与「模型判未命中」区分：
    前者是配置/提示词问题，会记日志并置降级态，后者是正常业务结论；
  - 其余异常经 ``errors.classify_vlm_error`` 判定是否可重试，交由上层有限重试，
    客户端内不做无限循环。

模块分工：``parsing.py`` 负责 JSON 抽取与抽帧，``contract.py`` 负责 Schema 校验与
判定解释，``errors.py`` 负责错误分类，``models.py`` 导出契约符号与固定名称 logger。
"""

from __future__ import annotations

import base64
import json
import math
import time
from typing import Any

try:
    import cv2
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]

from .contract import interpret_verdict, validate_response_contract
from .errors import classify_vlm_error, is_context_overflow
from .models import VlmVerdict, logger
from .parsing import (
    _extract_json,
    _find_verdict_object,
    _flat_example,
    _trim_frames,
    _unwrap_verdict_obj,
)


class VlmClient:
    """VLM 请求编排：持有模型上下文预算、超时与超限重试配置，不持有请求级状态。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 180.0,
        jpeg_quality: int = 80,
        context_tokens: int = 8192,
        tokens_per_image: int = 1100,
        prompt_tokens: int = 800,
        output_reserve_tokens: int = 512,
        context_overflow_retries: int = 1,
        response_format: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.jpeg_quality = jpeg_quality
        # 上下文预算（模型配置参数，见 config.py 的 CAMWATCH_VLM_*）：
        # context_tokens 为模型上下文窗口，output_reserve_tokens 给模型输出预留，
        # 输入预算 = context - output_reserve；超了服务端直接 400。
        self.context_tokens = context_tokens
        self.tokens_per_image = max(1, tokens_per_image)
        self.prompt_tokens = max(0, prompt_tokens)
        self.output_reserve_tokens = max(0, int(output_reserve_tokens))
        # 自适应参数只影响"本次请求怎么重试"，不写回 context/tokens 预算：
        # VlmClient 是全局单例，改预算会让一次超限污染所有摄像头的后续请求。
        self.context_overflow_retries = max(0, int(context_overflow_retries))
        self.response_format = bool(response_format)
        self._client: Any = None

    @property
    def input_budget_tokens(self) -> int:
        """请求输入 token 预算 = 模型上下文窗口 − 输出预留（至少留 256）。"""
        return max(256, self.context_tokens - self.output_reserve_tokens)

    @property
    def max_frames(self) -> int:
        """按配置的静态 prompt 预算能送的最大帧数（至少 1 帧）。"""
        return max(1, (self.input_budget_tokens - self.prompt_tokens) // self.tokens_per_image)

    def _overflow_retry_frames(self, body: str, current: int) -> int:
        """上下文超限（400）时给出重试帧数：当前实际帧数减半，最低 1 帧。

        返回 0 表示"本次错误不是上下文超限，或已减到 1 帧无可再减"，调用方应直接
        失败。纯判断 + 计算，不改实例级预算（context_tokens / tokens_per_image），
        避免一个摄像头的超限污染所有 worker 共享的客户端。
        """
        if current <= 1 or not is_context_overflow(body):
            return 0
        return max(1, current // 2)

    def _prompt_budget_tokens(self, prompt: str) -> int:
        """本次请求的 prompt token 预算：配置下限与实际内容估算取大者。

        客户端还要拼格式指令、扁平输出示例、每张图的 [帧 n/N] 标签，中文约
        1 token/字。按 0.8 系数保守估算文本长度，另计固定开销，避免长 prompt
        （不确定带注入的比对指令 + 参考照说明）把帧预算顶到边界而返回 400。
        """
        fixed_overhead = 400
        estimated = math.ceil((len(prompt or "") + fixed_overhead) * 0.8)
        return max(self.prompt_tokens, estimated)

    def frame_limit(self, prompt: str = "", references: int = 0) -> int:
        """本次实际可送的监控帧数（已扣除参考照占用的图片预算与输出预留）。

        sampler 用它在提交前主动抽帧，VlmClient 内部再用同一结果兜底一次，
        避免"选 8 帧再被裁成 7 帧"每次刷 WARNING、且真实 token 超估算时 400。
        """
        budget = max(
            1,
            (self.input_budget_tokens - self._prompt_budget_tokens(prompt))
            // self.tokens_per_image,
        )
        return max(1, budget - max(0, int(references)))

    def _http(self) -> Any:
        if self._client is None:
            try:
                import httpx
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("未安装 httpx，无法调用 VLM") from exc
            self._client = httpx.Client(
                base_url=self.base_url,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=self.timeout_s,
            )
        return self._client

    def _encode(self, frame: Any) -> str:
        if cv2 is None:
            raise RuntimeError("未安装 opencv-python，无法编码帧")
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality])
        if not ok:
            raise RuntimeError("帧编码失败")
        return base64.b64encode(buf.tobytes()).decode("ascii")

    def _build_payload(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        used: list[Any],
        refs: list[Any],
        verdict_key: str,
        verdict_value: Any,
        confidence_key: str,
        temperature: float,
    ) -> dict[str, Any]:
        """拼装 OpenAI 兼容 chat/completions 请求体（参考照 + 监控帧 + 格式指令）。"""
        header = (
            f"{prompt}\n\n"
            "只输出一个 JSON 对象，不要任何解释文字。字段名用英文，"
            f"必须包含 {verdict_key} 和 {confidence_key}。\n"
            "每个字段直接给出【值本身】（true/false、数字或文字字符串），"
            "不要写成 {\"type\":..., \"value\":...} 这种带类型包装的结构，"
            "也不要回显字段的定义/说明。\n"
            f"输出示例（仅示意结构，值按你的判断填写）：{_flat_example(schema, verdict_key, verdict_value, confidence_key)}"
        )
        if refs:
            header += f"\n\n以下为家人库参考照片（共 {len(refs)} 张，用于与监控帧中的人脸比对）："
        content: list[dict[str, Any]] = [{"type": "text", "text": header}]
        for idx, ref in enumerate(refs, 1):
            content.append({"type": "text", "text": f"[家人参考照 {idx}/{len(refs)}]"})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{self._encode(ref)}"},
                }
            )
        content.append(
            {"type": "text", "text": f"以下为按时间顺序排列的连续帧（共 {len(used)} 帧）："}
        )
        for idx, frame in enumerate(used, 1):
            content.append({"type": "text", "text": f"[帧 {idx}/{len(used)}]"})
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{self._encode(frame)}"},
                }
            )

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": content}],
            "temperature": temperature,
        }
        # 默认不发送 response_format：TokenHub 等网关回 400006 不支持该参数；
        # 解析侧已有宽松 JSON + 字段别名 + Schema 校验兜底，不依赖强制 JSON 模式。
        if self.response_format:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def _parse_response(
        self,
        resp: Any,
        *,
        schema: dict[str, Any],
        verdict_key: str,
        verdict_value: Any,
        confidence_key: str,
        confidence_threshold: float,
        started: float,
        used: list[Any],
        dropped: int,
    ) -> VlmVerdict:
        """解析模型响应、校验契约并生成 VlmVerdict（异常交由 analyze 统一分类）。"""
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        raw = _extract_json(text, verdict_key)
        verdict_obj = _find_verdict_object(raw, verdict_key)
        # 模型把 Schema 当模板回填时，叶子值会是 {"type":..., "value":...}；
        # 统一解成裸值再校验/判定/记日志。raw 仍保留原文供审计。
        verdict_obj = _unwrap_verdict_obj(verdict_obj)

        try:
            raw_json = json.dumps(raw, ensure_ascii=False)
        except (TypeError, ValueError):  # pragma: no cover - raw 已是 dict
            raw_json = repr(raw)

        # 契约不匹配 ≠ 模型判未命中。前者是 Schema/提示词配置问题，
        # 必须显性报错而不是静默走"未命中"，否则永远查不出为什么不告警。
        problems = validate_response_contract(
            verdict_obj, schema, verdict_key=verdict_key, confidence_key=confidence_key
        )
        if problems:
            detail = "；".join(problems)
            logger.warning("VLM 返回契约不匹配: %s；raw=%s", detail, raw_json)
            return VlmVerdict(
                False, 0.0, "", raw, elapsed_s=time.monotonic() - started,
                error=f"VLM 返回契约不匹配: {detail}",
                retryable=False, error_class="contract_mismatch", contract_ok=False,
                frames_used=len(used), frames_dropped=dropped,
                inference_s=time.monotonic() - started,
            )

        is_event, conf, reason, description = interpret_verdict(
            verdict_obj,
            verdict_key=verdict_key, verdict_value=verdict_value,
            confidence_key=confidence_key, confidence_threshold=confidence_threshold,
        )
        # 无论命中与否都打印完整判定 JSON（含 description / reason），
        # 便于审计多帧综合结论与身份线索、排查"放行 VLM 后未告警"。
        elapsed = time.monotonic() - started
        logger.info(
            "VLM 判定结果: %s=%s（期望 %s），%s=%.2f（阈值 %.2f）→ %s；"
            "reason=%s；description=%s；raw=%s",
            verdict_key, verdict_obj.get(verdict_key), verdict_value,
            confidence_key, conf, confidence_threshold,
            "命中" if is_event else "未命中",
            reason or "(空)", description or "(空)", raw_json,
        )
        return VlmVerdict(
            is_event=is_event,
            confidence=conf,
            reason=reason,
            raw=raw,
            elapsed_s=elapsed,
            frames_used=len(used),
            frames_dropped=dropped,
            inference_s=elapsed,
        )

    def analyze(
        self,
        frames: list[Any],
        prompt: str,
        schema: dict[str, Any],
        *,
        verdict_key: str = "is_event",
        verdict_value: Any = True,
        confidence_key: str = "confidence",
        confidence_threshold: float = 0.6,
        temperature: float = 0.0,
        reference_frames: list[Any] | None = None,
    ) -> VlmVerdict:
        started = time.monotonic()
        if not frames:
            return VlmVerdict(False, 0.0, "无帧可分析", {}, error="空帧列表")
        # 不确定带辅助：家人参考照随监控帧一起送 VLM（与帧共用上下文预算，最多 2 张）。
        refs = list(reference_frames or [])[:2]
        # 上下文预算裁剪：宁可少送几帧，也不要让整次请求被 400 拒掉（D15）。
        # 预算同时计入实际 prompt 长度与参考照，sampler 已按 frame_limit 主动抽帧，
        # 这里只作最后防线（正常情况下不会再裁、不再刷 WARNING）。
        # 必须保留首尾：摔倒判定依赖"变化前"和"持续不起"的两端证据，不能简单截掉尾部。
        limit = self.frame_limit(prompt, len(refs))
        used = _trim_frames(frames, limit)
        dropped = max(0, len(frames) - len(used))
        if dropped:
            logger.warning(
                "VLM 输入裁剪: %d 帧 -> %d 帧（上下文 %d tokens，每图约 %d），丢弃 %d 帧",
                len(frames), len(used), self.context_tokens, self.tokens_per_image, dropped,
            )
        status_code: int | None = None
        try:
            for attempt in range(self.context_overflow_retries + 1):
                payload = self._build_payload(
                    prompt=prompt, schema=schema, used=used, refs=refs,
                    verdict_key=verdict_key, verdict_value=verdict_value,
                    confidence_key=confidence_key, temperature=temperature,
                )
                resp = self._http().post("/chat/completions", json=payload)
                status_code = resp.status_code
                if resp.status_code < 400:
                    break
                # 上下文超限：帧数减半重试，不读服务端 token 数字、不改实例预算。
                # 各网关 400 文案不同（Ollama 纯文本 / TokenHub 400003 / vLLM），
                # 统一按错误码/文案识别；减到 1 帧仍超限则判失败。
                next_n = (
                    self._overflow_retry_frames(resp.text, len(used))
                    if attempt < self.context_overflow_retries else 0
                )
                if next_n:
                    old_n = len(used)
                    used = _trim_frames(frames, next_n)
                    dropped = max(0, len(frames) - len(used))
                    logger.warning(
                        "VLM 上下文超限（HTTP %d）：帧数减半重试 %d -> %d 帧"
                        "（第 %d/%d 次自适应，参考照 %d 张）",
                        resp.status_code, old_n, len(used),
                        attempt + 1, self.context_overflow_retries, len(refs),
                    )
                    continue
                # 把服务端错误正文带出来（如 "exceeds the available context size"），
                # 否则 raise_for_status 只剩 "400 Bad Request"，无法定位原因。
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            return self._parse_response(
                resp,
                schema=schema, verdict_key=verdict_key, verdict_value=verdict_value,
                confidence_key=confidence_key, confidence_threshold=confidence_threshold,
                started=started, used=used, dropped=dropped,
            )
        except Exception as exc:  # noqa: BLE001
            retryable, error_class = classify_vlm_error(str(exc), status_code)
            return VlmVerdict(
                False, 0.0, "", {}, elapsed_s=time.monotonic() - started, error=str(exc),
                frames_used=len(used), frames_dropped=dropped,
                retryable=retryable, error_class=error_class,
                inference_s=time.monotonic() - started,
            )
