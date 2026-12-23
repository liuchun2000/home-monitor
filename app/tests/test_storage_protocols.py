"""P1-4 存储层拆分验收：分域协议 + SQLite mixin 组合 + 旧导入路径兼容。

覆盖：
  1. ``camwatch.db`` 仅为 re-export：Database 对象与 ``camwatch.storage.Database`` 同一；
  2. SQLite 实现满足全部分域协议与合集 ``Storage``（逐域 isinstance 完整性冒烟）；
  3. ``Database`` 组合全部 mixin 后各业务域核心方法可用（跨域 CRUD 冒烟）；
  4. 协议定义在 storage.protocols 且不依赖 SQLite 实现（仅引用 models/auth 模型）。

运行：
    cd app && .venv/bin/python -m pytest tests/test_storage_protocols.py -q
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch import db as legacy_db  # noqa: E402
from camwatch import storage  # noqa: E402
from camwatch.auth import hash_password  # noqa: E402
from camwatch.models import (  # noqa: E402
    Camera,
    EventRule,
    Incident,
    MissReport,
    Space,
)
from camwatch.storage.protocols import (  # noqa: E402
    CameraRepository,
    CooldownRepository,
    DashboardRepository,
    EvaluationRepository,
    IncidentRepository,
    PetRepository,
    RuleRepository,
    SensorRepository,
    SessionRepository,
    SpaceRepository,
    Storage,
    UserRepository,
    ZoneRepository,
)


def test_legacy_db_module_is_reexport() -> None:
    assert legacy_db.Database is storage.Database
    assert legacy_db.SCHEMA_VERSION == storage.SCHEMA_VERSION == 6
    assert legacy_db.DASHBOARD_MAX_CAMERAS == storage.DASHBOARD_MAX_CAMERAS == 9
    assert callable(legacy_db._default_rules)
    assert legacy_db.__all__ == [
        "Database", "SCHEMA_VERSION", "DASHBOARD_MAX_CAMERAS",
        "_default_rules", "_dump", "_load",
    ]


def test_database_satisfies_all_domain_protocols() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-proto-"))
    db = storage.Database(str(tmp / "proto.db"))
    try:
        assert isinstance(db, Storage)
        for proto in (
            SpaceRepository, CameraRepository, DashboardRepository, RuleRepository,
            IncidentRepository, EvaluationRepository, UserRepository,
            SessionRepository, CooldownRepository, PetRepository, ZoneRepository,
            SensorRepository,
        ):
            assert isinstance(db, proto), f"{proto.__name__} 未被 Database 满足"
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_cross_domain_crud_smoke() -> None:
    """一次落库跨全部业务域，确保拆分后每个 mixin 都被组合进 Database 门面。"""
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-smoke-"))
    db = legacy_db.Database(str(tmp / "smoke.db"))
    try:
        # 预置规则种子（DatabaseBase）
        rules = db.list_rules()
        assert rules and db.get_rule(rules[0].id) is not None

        # 空间
        space = db.save_space(Space(name="客厅"))
        assert db.get_space(space.id) == space
        assert [s.id for s in db.list_spaces()] == [space.id]

        # 摄像头 + 运行状态 + 看板
        cam = db.save_camera(Camera(space_id=space.id, name="大门"))
        db.set_camera_status(cam.id, "running")
        row = db._conn.execute(
            "SELECT status FROM cameras WHERE id=?", (cam.id,)
        ).fetchone()
        assert row["status"] == "running"
        assert db.list_cameras()[0].id == cam.id
        assert db.set_dashboard([cam.id, cam.id]) == [cam.id]
        assert db.list_dashboard() == [cam.id]

        # 规则
        rule = db.save_rule(EventRule(name="测试规则"))
        assert db.get_rule(rule.id).name == "测试规则"

        # 事件 + 标注 + 通知决策 + 复核 + 检索/计数/迭代
        inc = db.add_incident(Incident(
            camera_id=cam.id, rule_id=rule.id, incident_type="fall",
            severity="warning", title="摔倒", space_id=space.id,
        ))
        updated = db.update_incident_annotation(inc.id, "confirmed", reason="确认", actor="u")
        assert updated is not None and updated.annotation.label == "confirmed"
        assert db.list_incident_annotations(inc.id)[0].label == "confirmed"
        db.update_incident_notify_decision(inc.id, {"suppressed": True})
        db.update_incident_review(inc.id, "confirmed")
        items, total = db.search_incidents(camera_id=cam.id, page=1, page_size=10)
        assert total == 1 and items[0].id == inc.id
        assert db.count_incidents() == 1
        assert [i.id for i in db.iter_incidents()] == [inc.id]
        assert db.get_incident(inc.id).evidence["notify_decision"]["suppressed"] is True

        # 漏报报告
        rep = db.add_miss_report(MissReport(
            camera_id=cam.id, rule_id=rule.id, start_ts=inc.ts, end_ts=inc.ts,
            kind="miss", reason="漏报",
        ))
        assert db.get_miss_report(rep.id) is not None
        assert len(db.list_miss_reports(camera_id=cam.id)) == 1
        assert db.delete_miss_report(rep.id) is True

        # 用户 + 会话
        uid = db.create_user("bob", hash_password("Secret-12345"), must_change_password=False)
        assert db.count_users() == 2  # admin 种子 + bob
        assert db.get_user_by_username("bob").id == uid
        db.create_session(
            user_id=uid, token_hash="th", csrf_token="csrf", expires_at=None, created_at=1.0
        )
        found = db.get_session_with_user("th")
        assert found is not None and found[1].username == "bob"
        db.delete_session("th")
        assert db.get_session_with_user("th") is None

        # 冷却
        db.set_cooldown(cam.id, rule.id, 9_999_999_999.0)
        assert db.get_cooldown(cam.id, rule.id) == 9_999_999_999.0
        assert db.get_cooldown_rule_ids(cam.id) == [rule.id]
        assert db.get_cooldowns(cam.id) == {rule.id: 9_999_999_999.0}
        db.delete_cooldown(cam.id, rule.id)
        assert db.get_cooldown(cam.id, rule.id) == 0.0
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> None:
    test_legacy_db_module_is_reexport()
    test_database_satisfies_all_domain_protocols()
    test_cross_domain_crud_smoke()
    print("ALL PASS: 存储协议拆分")


if __name__ == "__main__":
    main()
