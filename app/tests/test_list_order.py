"""列表稳定排序回归：编辑参数、更新运行状态不得改变展示顺序。"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.config import Settings
from camwatch.db import Database
from camwatch.models import Camera, CameraRule, EventRule, Space


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-order-"))
    settings = Settings(db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"))
    db = Database(settings.db_path)
    try:
        spaces = [
            Space(id="s2", name="第二", created_at="2026-01-01T00:00:01+08:00"),
            Space(id="s1", name="第一", created_at="2026-01-01T00:00:00+08:00"),
        ]
        for space in spaces:
            db.save_space(space)
        assert [s.id for s in db.list_spaces()] == ["s1", "s2"]

        cameras = [
            Camera(id="c2", name="第二", space_id="s1", created_at="2026-01-01T00:00:01+08:00"),
            Camera(id="c1", name="第一", space_id="s1", created_at="2026-01-01T00:00:00+08:00"),
        ]
        for cam in cameras:
            db.save_camera(cam)
        assert [c.id for c in db.list_cameras()] == ["c1", "c2"]

        # 修改参数、启停状态都不应让摄像头换位置。
        edited = db.get_camera("c2")
        edited.name = "第二（已编辑）"
        edited.updated_at = "2026-12-20T00:00:00+08:00"
        db.save_camera(edited)
        db.set_camera_status("c2", "cooldown")
        db.set_camera_status("c1", "idle")
        assert [c.id for c in db.list_cameras()] == ["c1", "c2"]
        assert db.get_camera("c2").updated_at == edited.updated_at

        rules = [
            EventRule(id="r2", name="第二", created_at="2026-01-01T00:00:01+08:00"),
            EventRule(id="r1", name="第一", created_at="2026-01-01T00:00:00+08:00"),
        ]
        for rule in rules:
            db.save_rule(rule)
        rules_before = [r.id for r in db.list_rules()]
        assert rules_before[:2] == ["r1", "r2"]
        edited_rule = db.get_rule("r2")
        edited_rule.name = "第二（已编辑）"
        edited_rule.updated_at = "2026-12-20T00:00:00+08:00"
        db.save_rule(edited_rule)
        assert [r.id for r in db.list_rules()] == rules_before

        # 相同创建时间也必须由 id 决定确定性顺序。
        same_time = "2026-01-01T00:00:00+08:00"
        for cid in ("c3", "c0"):
            db.save_camera(Camera(id=cid, name=cid, space_id="s1", created_at=same_time,
                                  rules=[CameraRule(rule_id="r1")]))
        assert [c.id for c in db.list_cameras()] == ["c0", "c1", "c3", "c2"]
        print("PASS 摄像头、空间、规则列表稳定排序")
    finally:
        db.close()


if __name__ == "__main__":
    main()
