"""模型配置 token 限制 + 上下文超限自适应 回归自测。

运行：
    cd app && .venv/bin/python tests/test_context_budget.py

纯假 HTTP，不需要真实 VLM / 模型：
  T1 模型配置四参数：输入预算 = CONTEXT − OUTPUT_RESERVE，帧预算扣输出预留与参考照；
  T2 400 上下文超限：解析服务端真实 token 数 → 收紧每图估算/上下文 → 自动裁帧重试成功；
  T3 已退无可退（仅 1 帧）时不重试，错误保留服务端 400 正文且归类 http_permanent；
  T4 服务端可用上下文小于配置值时按服务端值收紧 context_tokens；
  T5 Settings 从环境变量读取模型配置参数（CAMWATCH_VLM_*）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings          # noqa: E402
from camwatch.vision.vlm import VlmClient     # noqa: E402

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


def _overflow_body(request_tokens: int, available: int) -> str:
    return json.dumps({"error": {"message": (
        f"request ({request_tokens} tokens) exceeds the available context size "
        f"({available} tokens), try increasing it"
    )}})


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


def test_t2_overflow_adapts_and_retries():
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    initial_limit = c.frame_limit("p", references=2)
    assert initial_limit == 4, initial_limit  # (8192-512-800)//1100=6, 扣 2 参考照
    frames = [np.zeros((16, 16, 3), dtype="uint8") for _ in range(6)]
    refs = [np.ones((16, 16, 3), dtype="uint8"), np.full((16, 16, 3), 2, dtype="uint8")]
    http = _ScriptedHttp([_Resp(400, _overflow_body(12605, 8192)), _ok_resp()])
    c._client = http

    v = c.analyze(frames, "p", SCHEMA, reference_frames=refs)
    assert not v.error, v.error
    assert len(http.payloads) == 2, f"应自动裁帧重试一次，实际请求 {len(http.payloads)} 次"
    # 第一次：4 帧 + 2 参考照 = 6 图（按旧 1100 估算放行）
    assert http.image_counts()[0] == 6, http.image_counts()
    # 自适应后用服务端真实数字校准：per_image = ceil((12605-800)/6) = 1968
    assert c.tokens_per_image == 1968, c.tokens_per_image
    limit = c.frame_limit("p", references=2)
    assert limit == 1, limit  # (8192-512-800)//1968=3, 扣 2 参考照保底 1
    assert http.image_counts()[1] == 3, http.image_counts()
    assert v.frames_used == 1 and v.frames_dropped == 5
    passed.append("T2 400 超限→解析真实 token→收紧预算→裁帧重试成功")


def test_t3_no_retry_when_cannot_shrink():
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=8192, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    frames = [np.zeros((16, 16, 3), dtype="uint8")]
    http = _ScriptedHttp([_Resp(400, _overflow_body(9000, 8192))])
    c._client = http
    v = c.analyze(frames, "p", SCHEMA)
    assert v.error, "无法再裁帧时应失败而不是无限重试"
    assert len(http.payloads) == 1, "仅 1 帧时不应重试"
    assert "exceeds the available context size" in v.error and "400" in v.error
    assert v.error_class == "http_permanent" and not v.retryable
    # 预算仍按服务端数字校准，供后续请求使用
    assert c.tokens_per_image == 9000 - 800, c.tokens_per_image
    passed.append("T3 退无可退不重试，保留 400 正文并归类 http_permanent")


def test_t4_server_context_smaller_than_config():
    c = VlmClient(
        "http://x/v1", "k", "m",
        context_tokens=16384, tokens_per_image=1100, prompt_tokens=800,
        output_reserve_tokens=512,
    )
    frames = [np.zeros((16, 16, 3), dtype="uint8") for _ in range(5)]
    http = _ScriptedHttp([_Resp(400, _overflow_body(9500, 8192)), _ok_resp()])
    c._client = http
    v = c.analyze(frames, "p", SCHEMA)
    assert not v.error, v.error
    assert c.context_tokens == 8192, "服务端可用上下文更小应取服务端值"
    assert c.tokens_per_image > 1100
    assert len(http.payloads) == 2, "收紧后仍超限应裁帧重试"
    assert http.image_counts()[1] < http.image_counts()[0]
    passed.append("T4 服务端可用上下文小于配置：按服务端值收紧后重试")


def test_t5_settings_model_config_env():
    keys = (
        "CAMWATCH_VLM_CONTEXT_TOKENS",
        "CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS",
        "CAMWATCH_VLM_TOKENS_PER_IMAGE",
        "CAMWATCH_VLM_PROMPT_TOKENS",
    )
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["CAMWATCH_VLM_CONTEXT_TOKENS"] = "32768"
        os.environ["CAMWATCH_VLM_OUTPUT_RESERVE_TOKENS"] = "1024"
        os.environ["CAMWATCH_VLM_TOKENS_PER_IMAGE"] = "1800"
        os.environ["CAMWATCH_VLM_PROMPT_TOKENS"] = "600"
        s = Settings()
        assert s.vlm_context_tokens == 32768
        assert s.vlm_output_reserve_tokens == 1024
        assert s.vlm_tokens_per_image == 1800
        assert s.vlm_prompt_tokens == 600
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    # 默认值（无环境变量时）：8192 / 512 / 2000 / 800
    old2 = {k: os.environ.pop(k, None) for k in keys}
    try:
        s2 = Settings()
        assert (s2.vlm_context_tokens, s2.vlm_output_reserve_tokens,
                s2.vlm_tokens_per_image, s2.vlm_prompt_tokens) == (8192, 512, 2000, 800)
    finally:
        for k, v in old2.items():
            if v is not None:
                os.environ[k] = v
    passed.append("T5 Settings 模型配置参数：环境变量读取 + 默认值")


if __name__ == "__main__":
    test_t1_model_config_budget()
    test_t2_overflow_adapts_and_retries()
    test_t3_no_retry_when_cannot_shrink()
    test_t4_server_context_smaller_than_config()
    test_t5_settings_model_config_env()
    for p in passed:
        print("PASS:", p)
    print(f"PASS={len(passed)} FAIL=0")
