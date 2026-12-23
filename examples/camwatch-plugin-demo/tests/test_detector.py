"""示例插件自身单测：纯逻辑，不依赖 camwatch 运行时装配。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from camwatch_plugin_demo import (
    CONTRACT,
    FrameDeltaDetector,
    JsonlNotifier,
    PassThroughGate,
    build_detector,
)


def test_frame_delta_detector() -> None:
    assert CONTRACT == "1.1"
    assert build_detector.__dict__["camwatch_contract"] == "1.1"
    d = FrameDeltaDetector(threshold=0.05)
    dark = np.full((64, 64, 3), 10, dtype=np.uint8)
    bright = np.full((64, 64, 3), 220, dtype=np.uint8)
    assert d.detect(dark) == [], "首帧只建立基线"
    assert d.detect(dark) == [], "无变化不报"
    hits = d.detect(bright)
    assert len(hits) == 1 and hits[0].class_name == "person"
    assert hits[0].confidence >= 0.5
    d.close()
    assert d.closed == 1


def test_jsonl_notifier() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-demo-notify-"))
    out = tmp / "events.jsonl"
    try:
        n = JsonlNotifier(out_path=str(out))
        assert n.publish({"id": "e1", "title": "测试"}) is True
        assert json.loads(out.read_text(encoding="utf-8").strip()) == {"id": "e1", "title": "测试"}
        n.close()
        assert n.closed == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pass_through_gate() -> None:
    g = PassThroughGate()
    d = g.decide(None)  # type: ignore[arg-type]
    assert d.passed is True and d.decision == "known"
    assert d.note is not None and d.note["_decision"] == "known"
    g.close()
    assert g.closed == 1


if __name__ == "__main__":
    test_frame_delta_detector()
    print("ALL PASS: camwatch-plugin-demo")
