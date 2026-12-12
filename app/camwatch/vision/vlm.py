"""VLM 客户端：OpenAI 兼容 chat completions，多帧输入 + 强制 JSON 输出。

事件判定由 VLM 完成，但调用方用 EventRule 的 verdict_key / confidence_key 解释结果，
因此这套客户端不绑定任何具体事件语义。StubVlm 用于无模型自测。
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

try:
    import cv2  # type: ignore
except ImportError:  # pragma: no cover
    cv2 = None  # type: ignore[assignment]


@dataclass
class VlmVerdict:
    is_event: bool
    confidence: float
    reason: str
    raw: dict[str, Any]
    elapsed_s: float = 0.0
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


@runtime_checkable
class VlmAnalyzer(Protocol):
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
    ) -> VlmVerdict:
        ...


def _extract_json(text: str) -> dict[str, Any]:
    """从模型回复里抠出 JSON 对象，容忍 ```json 包裹与前后文字。"""
    if not text:
        raise ValueError("VLM 返回空内容")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"VLM 未返回 JSON: {text[:200]!r}")
    return json.loads(text[start : end + 1])


class VlmClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 60.0,
        jpeg_quality: int = 80,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.jpeg_quality = jpeg_quality
        self._client: Any = None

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
    ) -> VlmVerdict:
        started = time.monotonic()
        if not frames:
            return VlmVerdict(False, 0.0, "无帧可分析", {}, error="空帧列表")
        try:
            content: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        f"{prompt}\n\n严格按以下 JSON Schema 输出，只输出 JSON 对象本身：\n"
                        f"{json.dumps(schema, ensure_ascii=False)}\n\n"
                        "以下为按时间顺序排列的连续帧："
                    ),
                }
            ]
            for idx, frame in enumerate(frames, 1):
                content.append({"type": "text", "text": f"[帧 {idx}/{len(frames)}]"})
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{self._encode(frame)}"},
                    }
                )

            payload = {
                "model": self.model,
                "messages": [{"role": "user", "content": content}],
                "temperature": temperature,
                "response_format": {"type": "json_object"},
            }
            resp = self._http().post("/chat/completions", json=payload)
            resp.raise_for_status()
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            raw = _extract_json(text)

            hit = raw.get(verdict_key) == verdict_value
            try:
                conf = float(raw.get(confidence_key, 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            reason = str(raw.get("reason", ""))
            return VlmVerdict(
                is_event=bool(hit and conf >= confidence_threshold),
                confidence=conf,
                reason=reason,
                raw=raw,
                elapsed_s=time.monotonic() - started,
            )
        except Exception as exc:  # noqa: BLE001
            return VlmVerdict(
                False, 0.0, "", {}, elapsed_s=time.monotonic() - started, error=str(exc)
            )


class StubVlm:
    """按脚本返回判定，用于无模型自测。每项为 dict 或 VlmVerdict。"""

    def __init__(self, script: list[dict[str, Any] | VlmVerdict] | None = None) -> None:
        self.script = script or []
        self.calls = 0
        self.frames_seen: list[list[Any]] = []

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
        **_: Any,
    ) -> VlmVerdict:
        self.calls += 1
        self.frames_seen.append(frames)
        if not self.script:
            return VlmVerdict(False, 0.0, "stub 默认不命中", {}, error="stub 无脚本")
        item = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(item, VlmVerdict):
            return item
        raw = dict(item)
        hit = raw.get(verdict_key) == verdict_value
        try:
            conf = float(raw.get(confidence_key, 0.0))
        except (TypeError, ValueError):
            conf = 0.0
        return VlmVerdict(
            is_event=bool(hit and conf >= confidence_threshold),
            confidence=conf,
            reason=str(raw.get("reason", "")),
            raw=raw,
        )