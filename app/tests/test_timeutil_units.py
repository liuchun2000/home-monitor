"""纯函数单元测试：时区工具（timeutil）、家人库目录纯函数（face/gallery）、路由共享工具（routes/_common）。

覆盖边界与异常分支：
  - normalize_time_bound 的日期/带偏移/朴素/非法输入，iso_to_epoch 与 epoch_to_local_iso 的容错；
  - gallery 的姓名校验、参考照 top-K 排序与裁剪、家人库目录统计；
  - _decode_upload_image 的 cv2 主路径与 Pillow 兜底、_merge/_time_bound/_check_time_range 校验。
"""
from __future__ import annotations

import base64
import io
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException  # noqa: E402

from camwatch import timeutil  # noqa: E402
from camwatch.api.routes import _common  # noqa: E402
from camwatch.models import Space  # noqa: E402
from camwatch.vision.face.gallery import (  # noqa: E402
    _top_reference_photos,
    list_known_people,
    valid_face_name,
)


@pytest.fixture(autouse=True)
def _restore_tz() -> Any:
    yield
    timeutil.configure_timezone("Asia/Shanghai")


# --------------------------------------------------------------------------- timeutil
def test_configure_timezone_env_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_TIMEZONE", "UTC")
    assert timeutil.configure_timezone("") == "UTC"
    assert timeutil.get_timezone_name() == "UTC"
    assert timeutil.configure_timezone("  ") == "UTC"
    # 非法时区名回退默认
    assert timeutil.configure_timezone("Bad/Zone") == timeutil.DEFAULT_TIMEZONE
    assert timeutil.get_timezone_name() == timeutil.DEFAULT_TIMEZONE
    assert timeutil.now_local().tzinfo is not None
    assert timeutil.now_iso().endswith("+08:00")


def test_normalize_time_bound_variants() -> None:
    timeutil.configure_timezone("Asia/Shanghai")
    assert timeutil.normalize_time_bound(None) == ""
    assert timeutil.normalize_time_bound("   ") == ""
    # 纯日期：from 取 00:00:00，end_of_day 取 23:59:59.999999
    assert timeutil.normalize_time_bound("2026-12-14").startswith("2026-12-14T00:00:00")
    end = timeutil.normalize_time_bound("2026-12-14", end_of_day=True)
    assert end.startswith("2026-12-14T23:59:59.999999")
    # 带 Z / 带偏移 → 绝对时刻转配置时区
    assert timeutil.normalize_time_bound("2026-12-14T02:30:00Z") == "2026-12-14T10:30:00+08:00"
    assert timeutil.normalize_time_bound("2026-12-14T02:30:00+00:00") == "2026-12-14T10:30:00+08:00"
    # 朴素日期时间按配置时区解释
    assert timeutil.normalize_time_bound("2026-12-14T10:00") == "2026-12-14T10:00:00+08:00"
    # 非法输入抛 ValueError
    with pytest.raises(ValueError):
        timeutil.normalize_time_bound("2026-13-40")
    with pytest.raises(ValueError):
        timeutil.normalize_time_bound("2026-12-14T25:99:00")
    with pytest.raises(ValueError):
        timeutil.normalize_time_bound("not-a-date")


def test_mono_to_local_iso() -> None:
    timeutil.configure_timezone("UTC")
    # 帧时刻“就是现在” → 接近当前墙上时间；未来帧时间被钳制为 0 差值
    import time

    now_iso = timeutil.mono_to_local_iso(time.monotonic())
    dt = datetime.fromisoformat(now_iso)
    assert abs((datetime.now(timeutil.get_timezone()) - dt).total_seconds()) < 5
    future = timeutil.mono_to_local_iso(time.monotonic() + 1000)
    assert datetime.fromisoformat(future) <= datetime.now(timeutil.get_timezone()) + timedelta(seconds=2)


def test_to_local_iso_edge_cases() -> None:
    timeutil.configure_timezone("Asia/Shanghai")
    assert timeutil.to_local_iso(None) is None
    assert timeutil.to_local_iso(123) == 123
    assert timeutil.to_local_iso("") == ""
    assert timeutil.to_local_iso("   ") == "   "
    assert timeutil.to_local_iso("2026-12-14T02:30:00z") == "2026-12-14T10:30:00+08:00"
    assert timeutil.to_local_iso("2026-12-14T02:30:00") == "2026-12-14T10:30:00+08:00"
    assert timeutil.to_local_iso("garbage") == "garbage"


def test_iso_to_epoch_variants() -> None:
    assert timeutil.iso_to_epoch(None) is None
    assert timeutil.iso_to_epoch(True) is None
    assert timeutil.iso_to_epoch(False) is None
    assert timeutil.iso_to_epoch(12) == 12.0
    assert timeutil.iso_to_epoch(1.5) == 1.5
    assert timeutil.iso_to_epoch("") is None
    assert timeutil.iso_to_epoch("   ") is None
    # Z 结尾与带偏移等价；朴素串按 UTC
    assert timeutil.iso_to_epoch("1970-01-01T00:00:00Z") == 0.0
    assert timeutil.iso_to_epoch("1970-01-01T00:00:00") == 0.0
    assert timeutil.iso_to_epoch("1970-01-01T08:00:00+08:00") == 0.0
    # 日期串之外的非法 ISO 尝试按数值解析
    assert timeutil.iso_to_epoch("1700000000.5") == 1700000000.5
    assert timeutil.iso_to_epoch("not-a-time") is None


def test_epoch_to_local_iso_variants() -> None:
    timeutil.configure_timezone("Asia/Shanghai")
    assert timeutil.epoch_to_local_iso(0) == "1970-01-01T08:00:00+08:00"
    assert timeutil.epoch_to_local_iso("1700000000").startswith("2023-11-15T")
    assert timeutil.epoch_to_local_iso(None) == ""
    assert timeutil.epoch_to_local_iso("bad") == ""
    assert timeutil.epoch_to_local_iso(1e30) == ""


# --------------------------------------------------------------------------- gallery
def test_valid_face_name() -> None:
    assert valid_face_name("张三")
    assert valid_face_name("  Alice  ")
    for bad in (None, 123, "", "   ", ".", "..", "a/b", "a\\b", "../x"):
        assert not valid_face_name(bad), bad


def test_top_reference_photos() -> None:
    import numpy as np

    assert _top_reference_photos(None, {}, 3) == []
    assert _top_reference_photos(np.array([1.0, 0.0]), {}, 0) == []
    best = np.array([1.0, 0.0])
    gallery = {
        "alice": {
            "photos": [
                {"emb": np.array([1.0, 0.0]), "path": "a1.jpg"},
                {"emb": None, "path": "a2.jpg"},
                {"emb": np.array([-1.0, 0.0]), "path": "a3.jpg"},
            ]
        },
        "bob": "not-a-dict",
        "carol": {"photos": [{"emb": np.array([0.0, 1.0]), "path": "c1.jpg"}]},
    }
    top = _top_reference_photos(best, gallery, 2)
    assert [t["path"] for t in top] == ["a1.jpg", "c1.jpg"]
    assert top[0]["similarity"] == pytest.approx(1.0)
    assert top[1]["similarity"] == pytest.approx(0.0)
    # 负相似度钳到 0
    worst = _top_reference_photos(best, gallery, 10)
    assert worst[-1]["path"] == "a3.jpg"
    assert worst[-1]["similarity"] == 0.0


def test_list_known_people(tmp_path: Path) -> None:
    assert list_known_people(tmp_path / "missing") == {}
    root = tmp_path / "faces"
    (root / "alice").mkdir(parents=True)
    (root / "alice" / "1.jpg").write_bytes(b"x")
    (root / "alice" / "2.PNG").write_bytes(b"x")
    (root / "alice" / "note.txt").write_bytes(b"x")
    (root / "empty").mkdir()
    (root / "loose.jpg").write_bytes(b"x")
    assert list_known_people(root) == {"alice": 2}


# --------------------------------------------------------------------------- routes/_common
def _png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (6, 4), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def test_decode_upload_image_main_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    png = _png_bytes()
    img = _common._decode_upload_image(png)
    assert img is not None and img.shape == (4, 6, 3)
    # 强制走 Pillow + pillow-heif 兜底路径
    import cv2

    monkeypatch.setattr(cv2, "imdecode", lambda *a, **k: None)
    fallback = _common._decode_upload_image(png)
    assert fallback is not None and fallback.shape == (4, 6, 3)
    # 完全无效数据返回 None
    assert _common._decode_upload_image(b"not-an-image") is None


def test_touch_and_merge() -> None:
    space = Space(id="s1", name="客厅")
    space.updated_at = "old"
    assert _common._touch(space) is space
    assert space.updated_at != "old"

    base = Space(id="s1", name="客厅", description="old", created_at="fixed")
    merged = _common._merge(base, {"name": "新名", "description": "new", "id": "hack", "created_at": "tamper", "unknown": 1})
    assert merged["name"] == "新名"
    assert merged["description"] == "new"
    assert merged["id"] == "s1"
    assert merged["created_at"] == "fixed"
    assert "unknown" not in merged


def test_time_bound_and_range_helpers() -> None:
    assert _common._time_bound(None) == ""
    assert _common._time_bound("2026-12-14").startswith("2026-12-14T00:00:00")
    with pytest.raises(HTTPException) as exc:
        _common._time_bound("bad-date")
    assert exc.value.status_code == 400

    _common._check_time_range("", "")  # 任一侧为空直接放行
    _common._check_time_range("2026-12-14T00:00:00+08:00", "2026-12-15T00:00:00+08:00")
    with pytest.raises(HTTPException) as exc:
        _common._check_time_range("2026-12-15T00:00:00+08:00", "2026-12-14T00:00:00+08:00")
    assert exc.value.status_code == 400
    assert "结束时间不能早于开始时间" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        _common._check_time_range("bad", "2026-12-14T00:00:00+08:00")
    assert exc.value.status_code == 400
    assert "时间范围不合法" in exc.value.detail


def test_decode_upload_image_accepts_base64_bytes_helper() -> None:
    # 与 faces 路由一致：base64 解码后的字节能走通整条解码链
    raw = base64.b64encode(_png_bytes())
    decoded = base64.b64decode(raw)
    assert decoded.startswith(b"\x89PNG")
    assert _common._decode_upload_image(decoded) is not None
