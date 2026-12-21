"""模型配置 token 限制 + 上下文超限自愈 回归自测。

运行：
    cd app && .venv/bin/python tests/test_context_budget.py

纯假 HTTP，不需要真实 VLM / 模型：
  T1 模型配置四参数：输入预算 = CONTEXT − OUTPUT_RESERVE，帧预算扣输出预留与参考照；
  T2 400 超限（TokenHub 400003 JSON）→ 帧数减半重试成功，且不改实例级预算；
  T3 已退无可退（仅 1 帧）不重试，错误保留服务端正文且归类 http_permanent；
  T4 context_overflow_retries=2 生效：最多 3 次请求、6→3→1 逐级减半；
  T5 Settings 从环境变量读取 VLM 参数（含新增两项）；
  T6 is_context_overflow 多网关识别（Ollama/TokenHub/vLLM）与误伤防护；
  T7 response_format 默认不发、显式开启才发；
  T8 去掉 response_format 后，宽松解析兜底仍能读出别名/百分号置信度。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings                       # noqa: E402
from camwatch.vision.vlm import (                          # noqa: E402
    VlmClient, is_context_overflow,
)

passed: list[str] = []
SCHEMA = {"type": "object", "properties": {"is_event": {"type": "boolean"}}}


class _Resp:
    def __init__(self, status: int, text: str = "", data: dict | None = None):
        self.status_code = status
        self.text = text
        self._data = data or {}

    def json(self) -> dict:
        return self._data


class _ScriptedHttp:
    """按脚本依次返回响应，并记录每次 payload 里的图片数。"""

    def __init__(self, responses: list[_Resp]):
        self.responses = list(responses)
        self.payloads: list[dict] = []

    def post(self, path: str, json: dict | None = None) -> _Resp:
        self.payloads.append(json or {})
        idx = min(len(self.payloads) - 1, len(self.responses) - 1)
        return self.responses[idx]

    def image_counts(self) -> list[int]:
        return [
            sum(1 for part in p["messages"][0]["content"] if part.get("type") == "image_url")
            for p in self.payloads
        ]


def _ok_resp() -> _Resp:
    return _Resp(200, "", {
        "choices": [{"message": {"content": '{"is_event": false, "confidence": 0.8, "reason": "ok"}'}}]
    })


def _frame() -> np.ndarray:
    return np.zeros((16, 16, 3), dtype="uint8")


def _overflow_body(code: str = "400003", message: str = "输入 Token 数超出模型上下文限制") -> str:
    """TokenHub / OpenAI 兼容网关的 400 超限错误体（不含 token 数字）。"""
    return json.dumps({"error": {"code": code, "message": message, "request_id": "req-1"}})


def test_t1_model_config_budget():
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=2000, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    assert c.input_budget_tokens == 8192 - 512
    # (8192 − 512 − 800) // 2000 = 3
    assert c.max_frames == 3, c.max_frames
    # 再扣 2 张参考照 → 1 帧
    assert c.frame_limit("p", references=2) == 1
    assert c.frame_limit("p", references=0) == 3
    # 长 prompt 走动态估算
    long_prompt = "测试" * 5000
    assert c.frame_limit(long_prompt, references=0) == 1
    # 预留为 0 时回到旧口径
    c0 = VlmClient("http://x/v1", "k", "m", context_tokens=3000,
                   tokens_per_image=1000, prompt_tokens=0, output_reserve_tokens=0)
    assert c0.max_frames == 3
    passed.append("T1 模型配置预算：输出预留/每图估算/参考照/长 prompt 动态裁剪")


def test_t2_overflow_halves_frames_and_retries():
    """TokenHub 400003 → 帧数减半重试；关键：不写回实例级预算。"""
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    assert c.frame_limit("p", references=2) == 4, c.frame_limit("p", references=2)
    frames = [_frame() for _ in range(6)]
    refs = [np.ones((16, 16, 3), dtype="uint8"), np.full((16, 16, 3), 2, dtype="uint8")]
    http = _ScriptedHttp([_Resp(400, _overflow_body()), _ok_resp()])
    c._client = http

    v = c.analyze(frames, "p", SCHEMA, reference_frames=refs)
    assert not v.error, v.error
    assert len(http.payloads) == 2, f"应减半重试一次，实际 {len(http.payloads)} 次"
    # 首次 4 帧 + 2 参考照 = 6 图；减半后 2 帧 + 2 参考照 = 4 图
    assert http.image_counts() == [6, 4], http.image_counts()
    assert v.frames_used == 2 and v.frames_dropped == 4
    # 核心回归点：一次超限不能污染所有 worker 共享的客户端预算
    assert c.context_tokens == 8192 and c.tokens_per_image == 1100
    assert c.frame_limit("p", references=2) == 4
    passed.append("T2 400 超限→帧数减半重试成功，且不改实例级预算")


def test_t3_no_retry_when_cannot_shrink():
    """仅 1 帧时无可再减：不重试，保留服务端正文，归类 http_permanent。"""
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    http = _ScriptedHttp([_Resp(400, _overflow_body())])
    c._client = http
    v = c.analyze([_frame()], "p", SCHEMA)
    assert v.error, "无法再减帧时应失败而不是无限重试"
    assert len(http.payloads) == 1, "仅 1 帧时不应重试"
    assert "400003" in v.error and "400" in v.error
    assert v.error_class == "http_permanent" and not v.retryable
    assert c.context_tokens == 8192 and c.tokens_per_image == 1100
    passed.append("T3 减无可减不重试，保留 400 正文并归类 http_permanent")


def test_t4_configured_overflow_retries():
    """context_overflow_retries=2 → 最多 3 次请求，帧数 6→3→1 逐级减半。"""
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512, context_overflow_retries=2,
    )
    frames = [_frame() for _ in range(8)]
    http = _ScriptedHttp([
        _Resp(400, _overflow_body()), _Resp(400, _overflow_body()), _ok_resp(),
    ])
    c._client = http
    v = c.analyze(frames, "p", SCHEMA)
    assert not v.error, v.error
    assert len(http.payloads) == 3, len(http.payloads)
    assert http.image_counts() == [6, 3, 1], http.image_counts()
    assert v.frames_used == 1 and v.frames_dropped == 7
    passed.append("T4 自适应次数可配：最多 N+1 次请求、逐级减半")


def test_t5_settings_model_config_env():
    keys = (
        "CAMWATCH_VLM_CONTEXT_TOKENS",
        "CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS",
        "CAMWATCH_VLM_TOKENS_PER_IMAGE",
        "CAMWATCH_VLM_PROMPT_TOKENS",
        "CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES",
        "CAMWATCH_VLM_RESPONSE_FORMAT",
    )
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["CAMWATCH_VLM_CONTEXT_TOKENS"] = "32768"
        os.environ["CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS"] = "1024"
        os.environ["CAMWATCH_VLM_TOKENS_PER_IMAGE"] = "1800"
        os.environ["CAMWATCH_VLM_PROMPT_TOKENS"] = "600"
        os.environ["CAMWATCH_VLM_CONTEXT_OVERFLOW_RETRIES"] = "3"
        os.environ["CAMWATCH_VLM_RESPONSE_FORMAT"] = "1"
        s = Settings()
        assert s.vlm_context_tokens == 32768
        assert s.vlm_output_reserve_tokens == 1024
        assert s.vlm_tokens_per_image == 1800
        assert s.vlm_prompt_tokens == 600
        assert s.vlm_context_overflow_retries == 3
        assert s.vlm_response_format is True
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    # 默认值（无环境变量时）：8192 / 512 / 2000 / 800 / 1 / False
    old2 = {k: os.environ.pop(k, None) for k in keys}
    try:
        s2 = Settings()
        assert (s2.vlm_context_tokens, s2.vlm_output_reserve_tokens,
                s2.vlm_tokens_per_image, s2.vlm_prompt_tokens) == (8192, 512, 2000, 800)
        assert s2.vlm_context_overflow_retries == 1
        assert s2.vlm_response_format is False
    finally:
        for k, v in old2.items():
            if v is not None:
                os.environ[k] = v
    passed.append("T5 Settings 模型配置：环境变量读取 + 默认值（含新增两项）")


def test_t6_overflow_detection_multi_gateway():
    """超限识别覆盖三类网关文案，且不误伤其它 4xx。"""
    positives = [
        '{"error":{"code":"400003","message":"输入 Token 数超出模型上下文限制"}}',
        '{"error":{"code":"400003","message":"Input token count exceeds limit"}}',
        '{"error":{"message":"This model\'s maximum context length is 8192 tokens, '
        'however you requested 12605 tokens"}}',
        "request (12605 tokens) exceeds the available context size (8192 tokens)",
    ]
    negatives = [
        '{"error":{"code":"400006","message":"当前模型不支持 response_format"}}',
        '{"error":{"code":"401","message":"invalid api key"}}',
        '{"error":{"message":"context cancelled by client"}}',
        "",
    ]
    for body in positives:
        assert is_context_overflow(body), f"应识别为超限: {body}"
    for body in negatives:
        assert not is_context_overflow(body), f"不应误判为超限: {body}"
    passed.append("T6 超限识别：Ollama/TokenHub/vLLM + 误伤防护")


def test_t7_response_format_default_off():
    """默认不发 response_format；显式开启才发送。"""
    http1 = _ScriptedHttp([_ok_resp()])
    c1 = VlmClient("http://x/v1", "k", "m")
    c1._client = http1
    v1 = c1.analyze([_frame()], "p", SCHEMA)
    assert not v1.error, v1.error
    assert "response_format" not in http1.payloads[0], http1.payloads[0]

    http2 = _ScriptedHttp([_ok_resp()])
    c2 = VlmClient("http://x/v1", "k", "m", response_format=True)
    c2._client = http2
    v2 = c2.analyze([_frame()], "p", SCHEMA)
    assert not v2.error, v2.error
    assert http2.payloads[0]["response_format"] == {"type": "json_object"}
    passed.append("T7 response_format 默认不发、显式开启才发")


def test_t8_lenient_parse_without_response_format():
    """无 response_format 时，模型返回别名 + 包裹文字仍能被宽松解析读出。"""
    text = (
        '好的，判定如下：\n```json\n'
        '{"是否发生":"true","置信度":"92%","原因":"老人倒地久未起身"}\n'
        '```\n以上供参考。'
    )
    http = _ScriptedHttp([_Resp(200, "", {
        "choices": [{"message": {"content": text}}]
    })])
    c = VlmClient("http://x/v1", "k", "m", context_tokens=8192, tokens_per_image=1100)
    c._client = http
    v = c.analyze([_frame()], "p", SCHEMA, confidence_threshold=0.6)
    assert not v.error, v.error
    assert v.is_event is True, (v.raw, v.reason)
    assert abs(v.confidence - 0.92) < 1e-6, v.confidence
    passed.append("T8 无 response_format 时宽松解析（别名/百分号/包裹文字）仍生效")


if __name__ == "__main__":
    test_t1_model_config_budget()
    test_t2_overflow_halves_frames_and_retries()
    test_t3_no_retry_when_cannot_shrink()
    test_t4_configured_overflow_retries()
    test_t5_settings_model_config_env()
    test_t6_overflow_detection_multi_gateway()
    test_t7_response_format_default_off()
    test_t8_lenient_parse_without_response_format()
    for p in passed:
        print("PASS:", p)
    print(f"PASS={len(passed)} FAIL=0")
