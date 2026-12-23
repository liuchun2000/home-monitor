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

P1 增强（本次）：
  - ``wait_timeout_s``：fut.result() 加排队等待上限，避免"8 个等待位 × 100s = 800s"
    的不可见长时间挂起；超时返回 retryable 的 queue_timeout，交给上层有限重试；
  - 队列深度时序：每次队列变化都记 ``(时刻, 深度)``，stats() 计算增长率、
    连续上升次数与积压告警，解决"只有瞬时数、看不出越来越多"；
  - 拆分排队等待 / 推理耗时：VlmVerdict.queue_wait_s / inference_s / elapsed_s。

enabled=False 时 analyze 直接透传 inner，行为与 C3 之前完全一致（兼容
现有测试与单路部署）。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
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
        wait_timeout_s: float = 0.0,
        backlog_streak: int = 4,
    ) -> None:
        self.inner = inner
        self.enabled = bool(enabled)
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_max = max(0, int(queue_max))
        # 0 = 不限制（旧行为）；>0 时 fut.result 的排队等待上限（秒）
        self.wait_timeout_s = max(0.0, float(wait_timeout_s))
        # 连续 N 次队列深度上升即判"积压且越来越多"
        self.backlog_streak = max(2, int(backlog_streak))
        # 积压告警的深度门槛：默认达到等待位的一半
        self.backlog_threshold = max(1, self.queue_max // 2)
        self._pool: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=self.max_concurrency, thread_name_prefix="vlm-global")
            if self.enabled else None
        )
        self._cv = threading.Condition()
        # 元素：(priority, seq, enqueued_ts, frames, prompt, schema, kwargs, future)
        self._queue: list[tuple[int, int, float, list[Any], str, dict[str, Any], dict[str, Any], Future]] = []
        self._seq = 0
        self._inflight = 0
        # 观测计数
        self._submitted = 0
        self._dropped = 0
        self._displaced = 0
        self._completed = 0
        self._max_inflight = 0
        self._wait_timeouts = 0
        self._max_queue_depth = 0
        # 队列深度时序（monotonic 时刻, 深度），用于趋势/增长率判断
        self._depth_history: deque[tuple[float, int]] = deque(maxlen=96)
        self._stop = threading.Event()
        self._dispatcher: threading.Thread | None = None
        if self.enabled:
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop, name="vlm-global-dispatch", daemon=True
            )
            self._dispatcher.start()

    # ---------------------------------------------------------------- public
    def swap_inner(self, new_inner: VlmAnalyzer) -> VlmAnalyzer:
        """热替换内层 VLM 实现（1.5 组件重载）：返回旧实例供调用方延迟关闭。

        已排队但尚未执行的任务在 ``_run`` 中读取 ``self.inner``，因此替换后新执行的
        任务使用新实现；正在执行中的请求仍用旧实例完成。
        """
        with self._cv:
            old = self.inner
            self.inner = new_inner
            self._cv.notify_all()
        return old

    def frame_limit(self, prompt: str = "", references: int = 0) -> int:
        """透传真实客户端的动态帧预算，供 worker 在提交前主动抽帧。

        inner 是 StubVlm 等不带预算的实现时返回 0，调用方按"不限"处理。
        """
        fn = getattr(self.inner, "frame_limit", None)
        if not callable(fn):
            return 0
        try:
            return max(1, int(fn(prompt, references)))
        except (TypeError, ValueError):  # 兼容只接受 keyword 的旧实现
            try:
                return max(1, int(fn(prompt=prompt, references=references)))
            except Exception:  # noqa: BLE001
                return 0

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
        reference_frames: list[Any] | None = None,
        **_: Any,
    ) -> VlmVerdict:
        if not self.enabled:
            return self.inner.analyze(
                frames, prompt, schema,
                verdict_key=verdict_key, verdict_value=verdict_value,
                confidence_key=confidence_key, confidence_threshold=confidence_threshold,
                reference_frames=reference_frames,
            )
        fut: Future[VlmVerdict] = Future()
        kwargs = {
            "verdict_key": verdict_key,
            "verdict_value": verdict_value,
            "confidence_key": confidence_key,
            "confidence_threshold": confidence_threshold,
            "reference_frames": reference_frames,
        }
        with self._cv:
            if len(self._queue) >= self.queue_max:
                # 队列满：尝试挤掉最低优先级任务；否则快速失败（交给上层有限重试）。
                victim_i = self._lowest_priority_index()
                if victim_i is not None and self._queue[victim_i][0] < priority:
                    victim = self._queue.pop(victim_i)
                    self._displaced += 1
                    # 被挤占的任务可能已被调用方 cancel（排队超时）或已完成，
                    # 此时 set_result 会抛 InvalidStateError 并打死提交线程。
                    victim_fut = victim[-1]
                    if not victim_fut.done() and not victim_fut.cancelled():
                        victim_fut.set_result(_queue_full_verdict("被高优先级任务挤占"))
                    self._record_depth_locked()
                else:
                    self._dropped += 1
                    fut.set_result(_queue_full_verdict("VLM 全局队列已满"))
                    return fut.result()
            self._seq += 1
            enqueued = time.monotonic()
            self._queue.append((priority, self._seq, enqueued, frames, prompt, schema, kwargs, fut))
            self._submitted += 1
            self._cv.notify()
            self._record_depth_locked()
        # P1：排队等待必须有上限。否则 queue_max 个等待位 × 单次 VLM 100s
        # 可能让 worker 在 fut.result() 上挂 800s，且不产生任何可观测信号。
        try:
            return fut.result(timeout=self.wait_timeout_s or None)
        except FutureTimeout:
            fut.cancel()
            with self._cv:
                self._wait_timeouts += 1
                # 该任务可能仍在队列里，取消后由 dispatcher 丢弃，深度随之下降
                self._record_depth_locked()
            logger.warning(
                "VLM 排队等待超时（%.1fs），取消本次提交；当前 queued=%d inflight=%d",
                self.wait_timeout_s, len(self._queue), self._inflight,
            )
            return VlmVerdict(
                False, 0.0, "", {},
                error=f"VLM 排队等待超时（{self.wait_timeout_s:.0f}s）",
                retryable=True, error_class="queue_timeout",
                queue_wait_s=self.wait_timeout_s,
            )

    def stats(self) -> dict[str, Any]:
        with self._cv:
            now = time.monotonic()
            # stats() 是每 2s 一次的只读轮询，绝不能写 _depth_history：同深度
            # 采样点会把连续上升段冲断，backlog_alert 因此几乎永远不触发。
            # 只在必要时追加一个"当前观测点"用于计算趋势，不落到历史里。
            history = list(self._depth_history)
            depth = len(self._queue)
            if not history or history[-1][1] != depth:
                history.append((now, depth))
            oldest_wait_s = round(now - self._queue[0][2], 2) if self._queue else 0.0
            # 连续上升次数：从最后一个采样点往前，深度严格递增的段长
            rising = 0
            for i in range(len(history) - 1, 0, -1):
                if history[i][1] > history[i - 1][1]:
                    rising += 1
                else:
                    break
            # 近 10s 的增长率（点/秒），正值表示队列在膨胀
            recent = [(t, d) for t, d in history if now - t <= 10.0]
            growth = 0.0
            if len(recent) >= 2 and recent[-1][0] > recent[0][0]:
                growth = (recent[-1][1] - recent[0][1]) / (recent[-1][0] - recent[0][0])
            trend = "rising" if rising > 0 else ("falling" if len(history) >= 2 and history[-1][1] < history[-2][1] else "flat")
            alert = bool(depth >= self.backlog_threshold and rising >= self.backlog_streak)
            return {
                "enabled": self.enabled,
                "max_concurrency": self.max_concurrency,
                "queue_max": self.queue_max,
                "queued": depth,
                "inflight": self._inflight,
                "max_inflight": self._max_inflight,
                "max_queued": self._max_queue_depth,
                "queue_fill_pct": round(100.0 * depth / self.queue_max, 1) if self.queue_max else 0.0,
                "oldest_wait_s": oldest_wait_s,
                "wait_timeout_s": self.wait_timeout_s,
                "wait_timeouts": self._wait_timeouts,
                "submitted": self._submitted,
                "dropped": self._dropped,
                "displaced": self._displaced,
                "completed": self._completed,
                # 趋势与告警：解决"只有瞬时数、没有越来越多判断"
                "depth_trend": trend,
                "rising_streak": rising,
                "growth_per_s": round(growth, 3),
                "backlog_threshold": self.backlog_threshold,
                "backlog_streak_needed": self.backlog_streak,
                "backlog_alert": alert,
                "backlog_reason": (
                    f"队列深度 {depth} 连续 {rising} 次上升（阈值 {self.backlog_threshold}/"
                    f"{self.backlog_streak} 次），疑似积压"
                    if alert else ""
                ),
                # 最近队列深度时序，供前端画微型趋势/审计
                "depth_history": [[round(t - now, 2), d] for t, d in history[-24:]],
            }

    def close(self) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    # ---------------------------------------------------------------- internal
    def _record_depth_locked(self, *, now: float | None = None) -> None:
        """在 cv 锁内记录一次队列深度采样（入队/出队/超时/stats 调用）。"""
        now = time.monotonic() if now is None else now
        depth = len(self._queue)
        self._max_queue_depth = max(self._max_queue_depth, depth)
        last = self._depth_history[-1] if self._depth_history else None
        # 同一时刻/同一深度不重复记点，避免刷屏但保留"静止"证据
        if last is not None and depth == last[1] and now - last[0] < 0.2:
            return
        self._depth_history.append((now, depth))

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
                priority, seq, enqueued, frames, prompt, schema, kwargs, fut = self._queue.pop(best)
                self._record_depth_locked()
                while self._inflight >= self.max_concurrency and not self._stop.is_set():
                    self._cv.wait(0.2)
                if self._stop.is_set():
                    # 排队超时的调用方已 cancel 这个 future，set_result 会抛
                    # InvalidStateError 并打死 dispatcher 线程，必须先判状态。
                    if not fut.done():
                        fut.set_result(_queue_full_verdict("调度器关闭"))
                    break
                if fut.cancelled():
                    # 排队超时已被调用方取消，不再占用在途名额
                    continue
                self._inflight += 1
                self._max_inflight = max(self._max_inflight, self._inflight)
            assert self._pool is not None
            self._pool.submit(self._run, frames, prompt, schema, kwargs, fut, enqueued)

    def _run(
        self,
        frames: list[Any],
        prompt: str,
        schema: dict[str, Any],
        kwargs: dict[str, Any],
        fut: Future[VlmVerdict],
        enqueued: float,
    ) -> None:
        started = time.monotonic()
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
        # P4：把端到端耗时拆成"排队等待"与"模型推理"，两者都写进结果与证据，
        # 避免过去 vlm_elapsed_s 把服务端排队误记成推理耗时。
        result.queue_wait_s = round(max(0.0, started - enqueued), 3)
        result.inference_s = round(max(0.0, result.elapsed_s), 3)
        result.elapsed_s = round(max(0.0, time.monotonic() - enqueued), 3)
        if not fut.done():
            fut.set_result(result)


def _queue_full_verdict(reason: str) -> VlmVerdict:
    """队列溢出：返回可重试的瞬态失败，让上层按有限重试退避后再提交。"""
    return VlmVerdict(
        False, 0.0, "", {}, error=f"VLM 队列溢出: {reason}",
        retryable=True, error_class="queue_full",
    )
