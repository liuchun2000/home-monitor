"""C3：全局 VLM 执行器——有界队列 + 优先级 + 并发上限 + 溢出丢弃。

背景：Ollama 默认 OLLAMA_NUM_PARALLEL=1（非 MLX 后端串行处理），每个并行 slot
独占 KV cache；多路 worker 各自 2 线程并发打过去只会排队 → 撞 180s timeout →
判失败 → 重试 → 雪崩。重试治不了过载，必须把并发在客户端收敛。

设计：所有 worker 共享同一个 GlobalVlmExecutor 实例（在 deps.build_state 里装配）。
它包装真实的 VlmAnalyzer，对外仍暴露同步阻塞的 ``analyze()``：
  - worker 原本就把 analyze 提交到自己的 executor 线程里异步执行，这里再包一层
    信号量/优先队列即可实现全局限流，worker 结构完全不变；
  - 优先级：摔倒/漏水 > 陌生人 > 宠物/窗户，由规则的 severity 映射；
  - 有界队列：等待位满时，高优先级任务可挤掉最低优先级任务；无处可放则快速
    返回一个 retryable 的 queue_full 失败（让上层按瞬态错误有限重试）；
  - 并发上限：dispatcher 单线程按优先级取任务，仅在在途数 < max_concurrency 时
    提交到固定大小线程池。默认 1，对齐 Ollama 默认；设 2 需配套
    OLLAMA_NUM_PARALLEL=2 且显存足够。

默认 enabled=False，此时 analyze 直接透传 inner，行为与 C3 之前完全一致（兼容
现有测试与单路部署）。
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from .vlm import VlmAnalyzer, VlmVerdict

logger = logging.getLogger(__name__)

# severity → 优先级（数值大者优先）
_SEVERITY_PRIORITY = {
    "critical": 40,
    "high": 30,
    "medium": 20,
    "low": 10,
    "info": 5,
}


def priority_for_severity(severity: str) -> int:
    return _SEVERITY_PRIORITY.get((severity or "").lower(), 20)


class GlobalVlmExecutor:
    """全局 VLM 调度器，实现 VlmAnalyzer 协议（analyze 签名兼容，多一个 priority 关键字）。"""

    def __init__(
        self,
        inner: VlmAnalyzer,
        *,
        enabled: bool = False,
        max_concurrency: int = 1,
        queue_max: int = 8,
    ) -> None:
        self.inner = inner
        self.enabled = bool(enabled)
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_max = max(0, int(queue_max))
        self._pool: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=self.max_concurrency, thread_name_prefix="vlm-global")
            if self.enabled else None
        )
        self._cv = threading.Condition()
        # 元素：(priority, seq, frames, prompt, schema, kwargs, future)
        self._queue: list[tuple[int, int, list[Any], str, dict[str, Any], dict[str, Any], Future]] = []
        self._seq = 0
        self._inflight = 0
        # 观测计数
        self._submitted = 0
        self._dropped = 0
        self._displaced = 0
        self._completed = 0
        self._max_inflight = 0
        self._stop = threading.Event()
        self._dispatcher: threading.Thread | None = None
        if self.enabled:
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop, name="vlm-global-dispatch", daemon=True
            )
            self._dispatcher.start()

    # ---------------------------------------------------------------- public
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
        priority: int = 20,
        **_: Any,
    ) -> VlmVerdict:
        if not self.enabled:
            return self.inner.analyze(
                frames, prompt, schema,
                verdict_key=verdict_key, verdict_value=verdict_value,
                confidence_key=confidence_key, confidence_threshold=confidence_threshold,
            )
        fut: Future[VlmVerdict] = Future()
        kwargs = {
            "verdict_key": verdict_key,
            "verdict_value": verdict_value,
            "confidence_key": confidence_key,
            "confidence_threshold": confidence_threshold,
        }
        with self._cv:
            if len(self._queue) >= self.queue_max:
                # 队列满：尝试挤掉最低优先级任务；否则快速失败（交给上层有限重试）。
                victim_i = self._lowest_priority_index()
                if victim_i is not None and self._queue[victim_i][0] < priority:
                    victim = self._queue.pop(victim_i)
                    self._displaced += 1
                    victim[-1].set_result(_queue_full_verdict("被高优先级任务挤占"))
                else:
                    self._dropped += 1
                    fut.set_result(_queue_full_verdict("VLM 全局队列已满"))
                    return fut.result()
            self._seq += 1
            self._queue.append((priority, self._seq, frames, prompt, schema, kwargs, fut))
            self._submitted += 1
            self._cv.notify()
        return fut.result()

    def stats(self) -> dict[str, Any]:
        with self._cv:
            return {
                "enabled": self.enabled,
                "max_concurrency": self.max_concurrency,
                "queue_max": self.queue_max,
                "queued": len(self._queue),
                "inflight": self._inflight,
                "max_inflight": self._max_inflight,
                "submitted": self._submitted,
                "dropped": self._dropped,
                "displaced": self._displaced,
                "completed": self._completed,
            }

    def close(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # ---------------------------------------------------------------- internal
    def _lowest_priority_index(self) -> int | None:
        if not self._queue:
            return None
        return min(range(len(self._queue)), key=lambda i: (self._queue[i][0], self._queue[i][1]))

    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while not self._queue and not self._stop.is_set():
                    self._cv.wait(0.2)
                if self._stop.is_set():
                    break
                best = max(range(len(self._queue)), key=lambda i: (self._queue[i][0], -self._queue[i][1]))
                priority, seq, frames, prompt, schema, kwargs, fut = self._queue.pop(best)
                while self._inflight >= self.max_concurrency and not self._stop.is_set():
                    self._cv.wait(0.2)
                if self._stop.is_set():
                    fut.set_result(_queue_full_verdict("调度器关闭"))
                    break
                self._inflight += 1
                self._max_inflight = max(self._max_inflight, self._inflight)
            assert self._pool is not None
            self._pool.submit(self._run, frames, prompt, schema, kwargs, fut)

    def _run(
        self,
        frames: list[Any],
        prompt: str,
        schema: dict[str, Any],
        kwargs: dict[str, Any],
        fut: Future[VlmVerdict],
    ) -> None:
        try:
            result = self.inner.analyze(frames, prompt, schema, **kwargs)
        except Exception as exc:  # noqa: BLE001
            result = VlmVerdict(
                False, 0.0, "", {}, error=str(exc),
                retryable=True, error_class="dispatch",
            )
        finally:
            with self._cv:
                self._inflight -= 1
                self._completed += 1
                self._cv.notify()
        if not fut.set_running_or_notify_cancel() or fut.cancelled():
            return
        fut.set_result(result)


def _queue_full_verdict(reason: str) -> VlmVerdict:
    """队列溢出：返回可重试的瞬态失败，让上层按有限重试退避后再提交。"""
    return VlmVerdict(
        False, 0.0, "", {}, error=f"VLM 队列溢出: {reason}",
        retryable=True, error_class="queue_full",
    )
