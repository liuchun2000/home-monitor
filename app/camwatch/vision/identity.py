"""轨迹级身份锚点（阶段1，方案 PERSON_RECOGNITION_PLAN §3）。

为什么需要：
  逐帧人脸判定在人员走动时脸忽大忽小、侧脸/背对，导致同一人身份结论上下漂移。
  本模块把判定粒度从"帧"上移到"轨迹"：一条 track 内只要累计 K 个高质量帧
  给出一致身份，就建立"锚点(anchor)"；之后该 track 的低质量帧直接继承锚点身份，
  不再各自误判。锚点是短时、轨迹级的身份缓存，绝不跨天、不跨摄像头。

设计约束（与方案一致）：
  - 按 (camera_id, track_id) 严格隔离；不同摄像头 track_id 命名空间独立，不共享。
  - 建锚条件：人脸短边 >= min_px 且 det_score >= min_det（高质量），且连续
    top_k 个高质量帧给出相同 (label, kind) 标签。
  - 继承：已有锚点后，低质量帧直接返回锚身份；高质量帧用 EMA 平滑锚 embedding。
  - 生命周期：last_seen 超过 max_age_s 销毁；提供宽限(grace)用于短时遮挡续命。
  - 身份污染防护：一条 track 至多一个锚；锚建立后同类标签持续累积置信，
    冲突标签需连续 conflict_k 帧才可能翻转（默认关闭翻转，先求稳）。

零外部依赖：只用标准库 + numpy（可选，缺 numpy 时退化为不做 EMA）。
本模块被 CAMWATCH_TRACK_ENABLED 开关保护；关闭时调用方完全不走这里。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

LABEL_FAMILY = "family"
LABEL_STRANGER = "stranger"


@dataclass
class AnchorState:
    """一条轨迹的身份锚点。"""

    camera_id: str
    track_id: int
    label: str                       # 家人姓名 / "陌生人" 展示名
    kind: str                        # LABEL_FAMILY | LABEL_STRANGER
    embedding: Any = None            # EMA 平滑后的 512 维向量（numpy array 或 None）
    similarity: float = 0.0          # 建锚时的相似度
    face_px: float = 0.0             # 建锚时人脸短边
    det_score: float = 0.0
    hits: int = 0                    # 支持该身份的累计高质量帧数（置信度）
    last_seen: float = 0.0           # 最近一次 observe/touch 的 ts（monotonic）
    created_ts: float = 0.0
    source: str = "built"            # built | inherited

    def as_dict(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "track_id": self.track_id,
            "label": self.label,
            "kind": self.kind,
            "similarity": round(self.similarity, 3),
            "face_px": round(self.face_px, 1),
            "det_score": round(self.det_score, 3),
            "hits": self.hits,
            "source": self.source,
            "age_s": round(max(0.0, time.monotonic() - self.last_seen), 2),
        }


@dataclass
class IdentityDecision:
    """一次 observe 的结果，供门控决定放行/跳过。"""

    kind: str = "none"               # known | stranger | none
    label: str = ""                  # 身份标签（家人姓名或陌生人展示名）
    source: str = "none"             # inherit | anchor | candidate | none
    reason: str = ""
    anchor: AnchorState | None = None

    @property
    def decided(self) -> bool:
        return self.kind in ("known", "stranger")


@dataclass
class _Candidate:
    """建锚前的连续高质量帧累积器（一条 track 一份）。"""

    label: str
    kind: str
    streak: int = 0
    last_seen: float = 0.0


class IdentityTracker:
    """轨迹身份跟踪器。线程安全；所有状态只在内存，不持久化。"""

    def __init__(
        self,
        *,
        min_px: float = 96.0,
        min_det: float = 0.6,
        top_k: int = 3,
        max_age_s: float = 3.0,
        grace_s: float = 0.0,
        ema_alpha: float = 0.3,
        enable_flip: bool = False,
        conflict_k: int = 3,
    ) -> None:
        self.min_px = max(0.0, float(min_px))
        self.min_det = max(0.0, float(min_det))
        self.top_k = max(1, int(top_k))
        self.max_age_s = max(0.1, float(max_age_s))
        self.grace_s = max(0.0, float(grace_s))
        self.ema_alpha = min(1.0, max(0.0, float(ema_alpha)))
        self.enable_flip = bool(enable_flip)
        self.conflict_k = max(1, int(conflict_k))
        # (camera_id, track_id) -> AnchorState
        self._anchors: dict[tuple[str, int], AnchorState] = {}
        # (camera_id, track_id) -> _Candidate
        self._candidates: dict[tuple[str, int], _Candidate] = {}
        # 冲突帧计数（仅在 enable_flip 时用）：key -> (new_label, new_kind, streak)
        self._conflicts: dict[tuple[str, int], tuple[str, str, int]] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _key(camera_id: str, track_id: int) -> tuple[str, int]:
        return (str(camera_id), int(track_id))

    def _high_quality(self, face_px: float, det_score: float) -> bool:
        return float(face_px) >= self.min_px and float(det_score) >= self.min_det

    def _ema(self, old: Any, new: Any) -> Any:
        if old is None or new is None:
            return old if old is not None else new
        try:
            import numpy as np
            a = np.asarray(old, dtype="float32")
            b = np.asarray(new, dtype="float32")
            if a.shape != b.shape:
                return b
            merged = a * (1.0 - self.ema_alpha) + b * self.ema_alpha
            norm = float(np.linalg.norm(merged)) or 1.0
            return merged / norm
        except Exception:  # noqa: BLE001 - 无 numpy / 形状不符时保留旧向量
            return old

    # ------------------------------------------------------------------ core
    def observe(
        self,
        camera_id: str,
        track_id: int,
        *,
        ts: float,
        label: str,
        kind: str,
        sim: float,
        embedding: Any = None,
        face_px: float = 0.0,
        det_score: float = 0.0,
    ) -> IdentityDecision:
        """观测某轨迹的一帧人脸判定，返回身份决策。

        label/kind 来自当前帧的人脸比对（家人姓名 或 陌生人展示名/stranger）。
        高质量帧用于建锚/EMA；低质量帧不破坏已有锚，直接继承。
        """
        if kind not in (LABEL_FAMILY, LABEL_STRANGER):
            return IdentityDecision(reason=f"忽略未知标签类型 {kind!r}")
        key = self._key(camera_id, track_id)
        now = float(ts)
        hq = self._high_quality(face_px, det_score)

        with self._lock:
            anchor = self._anchors.get(key)

            # A) 已有锚：先续命，再决定继承还是更新
            if anchor is not None:
                anchor.last_seen = now
                self._candidates.pop(key, None)
                if hq:
                    anchor.embedding = self._ema(anchor.embedding, embedding)
                    # 高质量帧用更强证据微调锚的相似度/像素（取较大值，反映更清晰的一次观测）
                    anchor.similarity = max(anchor.similarity, float(sim))
                    anchor.face_px = max(anchor.face_px, float(face_px))
                    anchor.det_score = max(anchor.det_score, float(det_score))
                    anchor.hits += 1
                # 冲突处理：默认不翻转（先求稳）；开启时需连续 conflict_k 高质量冲突帧
                if anchor.kind != kind and hq and self.enable_flip:
                    prev = self._conflicts.get(key)
                    n = (prev[2] + 1) if prev and prev[0] == label else 1
                    self._conflicts[key] = (label, kind, n)
                    if n >= self.conflict_k:
                        anchor.label, anchor.kind = label, kind
                        anchor.similarity = float(sim)
                        anchor.hits = 1
                        self._conflicts.pop(key, None)
                        logger.info("轨迹 %s/%s 身份锚点翻转为 %s(%s)", camera_id, track_id, label, kind)
                elif anchor.kind == kind:
                    self._conflicts.pop(key, None)

                # 决策 kind 用门控语义 known/stranger（与 .decided 一致），
                # anchor.kind 仍保留 family/stranger 身份类别。
                decision_kind = "known" if anchor.kind == LABEL_FAMILY else "stranger"
                return IdentityDecision(
                    kind=decision_kind,
                    label=anchor.label,
                    source="inherit",
                    reason=f"继承轨迹锚点 {anchor.label}({anchor.kind}, hits={anchor.hits})",
                    anchor=anchor,
                )

            # B) 无锚：只处理高质量帧，累计 top-K 连续一致候选
            if not hq:
                # 低质量帧且无锚：不建锚、不清候选（让门控走原有 skip/不确定逻辑）
                return IdentityDecision(reason="低质量帧且无锚，不建锚")

            cand = self._candidates.get(key)
            if cand is None or cand.label != label or cand.kind != kind:
                cand = _Candidate(label=label, kind=kind, streak=0)
                self._candidates[key] = cand
            cand.streak += 1
            cand.last_seen = now

            if cand.streak < self.top_k:
                return IdentityDecision(
                    source="candidate",
                    reason=f"建锚候选 {cand.streak}/{self.top_k}（{label}/{kind}）",
                )

            # 达标 → 建锚
            anchor = AnchorState(
                camera_id=camera_id,
                track_id=track_id,
                label=label,
                kind=kind,
                embedding=embedding,
                similarity=float(sim),
                face_px=float(face_px),
                det_score=float(det_score),
                hits=cand.streak,
                last_seen=now,
                created_ts=now,
                source="built",
            )
            self._anchors[key] = anchor
            self._candidates.pop(key, None)
            logger.info(
                "轨迹 %s/%s 建立身份锚点 %s(%s, sim=%.2f, px=%.0f, %d 帧确认)",
                camera_id, track_id, label, kind, sim, face_px, cand.streak,
            )
            decision_kind = "known" if kind == LABEL_FAMILY else "stranger"
            return IdentityDecision(
                kind=decision_kind,
                label=label,
                source="anchor",
                reason=f"新建轨迹锚点 {label}({kind})",
                anchor=anchor,
            )

    def touch(self, camera_id: str, track_id: int, ts: float) -> None:
        """无脸帧继承时给锚点续命（防止宽限期内被误清理）。"""
        key = self._key(camera_id, track_id)
        with self._lock:
            anchor = self._anchors.get(key)
            if anchor is not None:
                anchor.last_seen = float(ts)

    def resolve_anchor(self, camera_id: str, track_id: int) -> AnchorState | None:
        """读取当前轨迹锚点（门控判断"是否可继承"用）。"""
        key = self._key(camera_id, track_id)
        with self._lock:
            return self._anchors.get(key)

    def prune(self, ts: float | None = None) -> int:
        """清理 last_seen 超过 max_age_s 的锚点与候选。返回清理数量。"""
        now = float(ts if ts is not None else time.monotonic())
        removed = 0
        with self._lock:
            for key, anchor in list(self._anchors.items()):
                if now - anchor.last_seen > self.max_age_s:
                    self._anchors.pop(key, None)
                    self._candidates.pop(key, None)
                    self._conflicts.pop(key, None)
                    removed += 1
            for key, cand in list(self._candidates.items()):
                if now - cand.last_seen > self.max_age_s:
                    self._candidates.pop(key, None)
            for key in list(self._conflicts):
                anchor = self._anchors.get(key)
                if anchor is None or now - anchor.last_seen > self.max_age_s:
                    self._conflicts.pop(key, None)
        if removed:
            logger.debug("清理过期轨迹锚点 %d 个", removed)
        return removed

    def clear_camera(self, camera_id: str) -> None:
        """摄像头断开/重置时清空其全部状态，避免跨连接串号。"""
        cid = str(camera_id)
        with self._lock:
            for key in list(self._anchors):
                if key[0] == cid:
                    self._anchors.pop(key, None)
                    self._candidates.pop(key, None)
                    self._conflicts.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._anchors.clear()
            self._candidates.clear()
            self._conflicts.clear()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "anchors": len(self._anchors),
                "candidates": len(self._candidates),
                "anchor_details": [a.as_dict() for a in self._anchors.values()],
            }
