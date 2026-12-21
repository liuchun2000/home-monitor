"""per-camera 跨帧身份跟踪开关覆盖的自测。

运行：
    cd app && .venv/bin/python tests/test_per_camera_track.py

覆盖点：
  1. Camera 模型新字段 track_enabled 默认 None（不开）
  2. resolve_track_enabled 三态取值：None→全局、True→强制开、False→强制关
  3. 四种组合（全局开/关 × 覆盖 None/True/False）的最终值
  4. supervisor 配置签名随该字段变化（改单路开关会触发热更新重建）
  5. API PUT 的 _merge 能透传 null（沿用全局）覆盖旧的非 null 值
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.pipeline.sampler import resolve_track_enabled  # noqa: E402
from camwatch.models import Camera  # noqa: E402
from camwatch.api.routes import _merge  # noqa: E402
from camwatch.pipeline.supervisor import Supervisor  # noqa: E402

passed: list[str] = []


def check(cond: bool, label: str) -> None:
    assert cond, label
    passed.append(label)


def cam(track_enabled: bool | None) -> Camera:
    return Camera(space_id="s1", name="客厅", track_enabled=track_enabled)


def settings(track_enabled: bool) -> types.SimpleNamespace:
    return types.SimpleNamespace(track_enabled=track_enabled)


# --- 1. 模型默认值 ---
check(cam(None).track_enabled is None, "Camera.track_enabled 默认 None")

# --- 2/3. 三态 × 全局四种组合 ---
check(resolve_track_enabled(cam(None), settings(False)) is False, "全局关 + 沿用 → 关")
check(resolve_track_enabled(cam(None), settings(True)) is True, "全局开 + 沿用 → 开")
check(resolve_track_enabled(cam(True), settings(False)) is True, "全局关 + 强制开 → 开")
check(resolve_track_enabled(cam(False), settings(True)) is False, "全局开 + 强制关 → 关")
check(resolve_track_enabled(cam(True), settings(True)) is True, "全局开 + 强制开 → 开")
check(resolve_track_enabled(cam(False), settings(False)) is False, "全局关 + 强制关 → 关")

# --- 4. 配置签名随字段变化 ---
sig_off = Supervisor._signature(cam(True), [])
sig_on = Supervisor._signature(cam(False), [])
sig_none = Supervisor._signature(cam(None), [])
check(sig_off != sig_on != sig_none and sig_off != sig_none,
      "签名含 track_enabled：True/False/None 三者互不相同（触发热更新）")

# --- 5. API _merge 透传 null 覆盖旧值 ---
base = cam(True)
merged_none = Camera(**_merge(base, {"track_enabled": None}))
merged_true = Camera(**_merge(base, {"track_enabled": True}))
merged_false = Camera(**_merge(base, {"track_enabled": False}))
check(merged_none.track_enabled is None, "PUT track_enabled=null → None（覆盖旧 True）")
check(merged_true.track_enabled is True, "PUT track_enabled=true → True")
check(merged_false.track_enabled is False, "PUT track_enabled=false → False")

print(f"PASS: {len(passed)} checks")
for p in passed:
    print("  -", p)
