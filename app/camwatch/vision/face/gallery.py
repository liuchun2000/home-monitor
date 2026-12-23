"""家人库目录相关的纯函数：姓名校验、扩展名白名单、目录统计与参考照 top-K。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

_IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def valid_face_name(name: Any) -> bool:
    """姓名能否作为家人库子目录名：非空、单层、非 . / ..、不含分隔符。"""
    if not isinstance(name, str):
        return False
    n = name.strip()
    return bool(n) and n not in (".", "..") and "/" not in n and "\\" not in n and Path(n).name == n


def _top_reference_photos(best_emb: Any, gallery: dict, top_k: int) -> list[dict[str, Any]]:
    """用最像家人的向量与家人库每张原始照片比对，取全局 top-K。

    纯计算，从 InsightFaceRecognizer.recognize 提取；numpy 延迟导入以保持
    「无 insightface 环境仍可 import 本模块」的特性。
    """
    if top_k <= 0 or best_emb is None:
        return []
    import numpy as np

    scored: list[tuple[float, str, str]] = []
    for name, ref in gallery.items():
        photos = ref.get("photos", []) if isinstance(ref, dict) else []
        for ph in photos:
            pemb = ph.get("emb")
            if pemb is None:
                continue
            scored.append((float(np.dot(best_emb, pemb)), name, str(ph.get("path", ""))))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [
        {"name": n, "similarity": max(0.0, s), "path": p}
        for s, n, p in scored[:top_k]
    ]


def list_known_people(known_dir: str | Path) -> dict[str, int]:
    """不加载模型，仅统计家人库目录（供界面展示）。"""
    root = Path(known_dir)
    if not root.exists():
        return {}
    out: dict[str, int] = {}
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        n = sum(1 for f in d.iterdir() if f.suffix.lower() in _IMG_EXT)
        if n:
            out[d.name] = n
    return out
