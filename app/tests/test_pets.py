"""M4 宠物丢失跨摄像头状态机验收。

覆盖：模型校验、SQLite schema（v4 表）迁移（幂等 + 旧数据保留）、可选仓储协议
PetRepository（不并入 Storage 必选）、服务状态机（unknown→home→lost→home、
跨摄像头同空间聚合、空间/物种隔离、个体 re-ID 匹配、迟到观测、阈值覆盖）、
incident 事件派生观测、事件总线派发 pet_lost/pet_returned、re-ID 插件加载与
白名单/契约校验、后台线程启停、无仓储存储降级、REST API 全链路。
"""
from __future__ import annotations

import importlib.metadata as im
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.routes.system import _health_payload  # noqa: E402
from camwatch.api.state import set_state  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.events import EventBus  # noqa: E402
from camwatch.models import (  # noqa: E402
    Camera,
    CameraRule,
    Incident,
    PetEvent,
    PetObservation,
    PetProfile,
    PetState,
    Space,
    now_iso,
)
from camwatch.pets import (  # noqa: E402
    PET_EVENT_LOST,
    PET_EVENT_RETURNED,
    SpeciesOnlyResolver,
    PetPresenceService,
    load_pet_reid,
)
from camwatch.storage import Database, SCHEMA_VERSION, Storage  # noqa: E402
from camwatch.storage.factory import storage_methods  # noqa: E402
from camwatch.storage.protocols import PetRepository  # noqa: E402
from camwatch.timeutil import epoch_to_local_iso  # noqa: E402

_PET_REPO_METHODS = {
    "list_pets", "get_pet", "save_pet", "delete_pet",
    "list_pet_states", "get_pet_state", "save_pet_state", "delete_pet_state",
    "add_pet_event", "list_pet_events", "delete_pet_events",
}


def iso(ts: float) -> str:
    return epoch_to_local_iso(ts)


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "pets.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
        pet_monitor_enabled=False,
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def env() -> Any:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-pets-"))
    settings = _settings(tmp)
    db = Database(str(tmp / "pets.db"))
    bus = EventBus()
    svc = PetPresenceService(settings, db, bus)
    space = Space(name="客厅")
    db.save_space(space)
    cam_a = Camera(space_id=space.id, name="客厅-东")
    cam_b = Camera(space_id=space.id, name="客厅-西")
    db.save_camera(cam_a)
    db.save_camera(cam_b)
    bundle = SimpleNamespace(
        settings=settings, db=db, bus=bus, svc=svc, space=space,
        cam_a=cam_a, cam_b=cam_b, tmp=tmp,
    )
    try:
        yield bundle
    finally:
        svc.close()
        bus.close()
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 模型/存储
def test_pet_models_validation_and_normalization() -> None:
    with pytest.raises(Exception):
        PetProfile(space_id="sp", name="   ")
    with pytest.raises(Exception):
        PetProfile(space_id="sp", name="猫", species=" ")
    with pytest.raises(Exception):
        PetProfile(space_id="sp", name="猫", lost_after_s=-1)
    with pytest.raises(Exception):
        PetProfile(space_id="sp", name="猫", lost_after_s=604801)
    pet = PetProfile(space_id="sp", name=" 橘猫 ", species=" CAT ", reid_key=" Orange-1 ")
    assert pet.name == "橘猫" and pet.species == "cat" and pet.reid_key == "orange-1"
    assert pet.lost_after_s is None and pet.enabled is True
    with pytest.raises(Exception):
        PetState(pet_id="p", state="sleeping")
    with pytest.raises(Exception):
        PetEvent(pet_id="p", event_type="pet_sleep")
    with pytest.raises(Exception):
        PetObservation(species="")
    obs = PetObservation(species=" Dog ", identity=" ABC ", ts="2026-01-01T00:00:00+00:00")
    assert obs.species == "dog" and obs.identity == "abc"
    assert obs.ts.startswith("2026-01-01T08:00:00")


def test_schema_v4_tables_migration_preserves_data_and_is_idempotent() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-pets-mig-"))
    path = str(tmp / "mig.db")
    db = Database(path)
    try:
        db.save_space(Space(name="旧空间"))
        # 模拟 v3 老库：v4/v5/v6 新增表不存在且 user_version=3
        with db._lock, db._conn:
            for table in ("pet_events", "pet_states", "pets"):
                db._conn.execute(f"DROP TABLE {table}")
            db._conn.execute("PRAGMA user_version = 3")
        db.close()
        db = Database(path)
        assert SCHEMA_VERSION == 6 and db.schema_version == 6
        tables = {
            str(r["name"]) for r in db._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"pets", "pet_states", "pet_events"} <= tables
        assert [s.name for s in db.list_spaces()] == ["旧空间"]
        # 迁移与建表幂等
        db._migrate()
        db._init_schema()
        assert db.schema_version == 6
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_pet_repository_crud_cascade_and_optional_protocol_boundary() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-pets-repo-"))
    db = Database(str(tmp / "repo.db"))
    try:
        assert isinstance(db, PetRepository) and isinstance(db, Storage)
        assert "list_pets" not in storage_methods(), "PetRepository 不应并入 Storage 必选协议"
        sp = Space(name="客厅")
        db.save_space(sp)
        pet = PetProfile(space_id=sp.id, name="橘猫", species="cat", reid_key="orange")
        db.save_pet(pet)
        loaded = db.get_pet(pet.id)
        assert loaded is not None and loaded.name == "橘猫" and loaded.reid_key == "orange"
        pet.name = "大橘"
        db.save_pet(pet)
        assert db.get_pet(pet.id).name == "大橘"
        assert [p.id for p in db.list_pets()] == [pet.id]
        assert [p.id for p in db.list_pets(sp.id)] == [pet.id]
        assert db.list_pets("other-space") == []

        state = PetState(
            pet_id=pet.id, space_id=sp.id, state="home",
            last_seen_ts=iso(100), last_seen_camera_id="cam1",
        )
        db.save_pet_state(state)
        got = db.get_pet_state(pet.id)
        assert got is not None and got.state == "home" and got.last_seen_camera_id == "cam1"
        assert [s.pet_id for s in db.list_pet_states(sp.id)] == [pet.id]
        assert db.list_pet_states("other-space") == []
        state.state = "lost"
        state.lost_since_ts = iso(200)
        db.save_pet_state(state)
        assert db.get_pet_state(pet.id).state == "lost"

        ev1 = PetEvent(
            pet_id=pet.id, space_id=sp.id, event_type=PET_EVENT_LOST,
            ts=iso(200), detail={"elapsed_s": 100.0},
        )
        ev2 = PetEvent(
            pet_id=pet.id, space_id=sp.id, event_type=PET_EVENT_RETURNED, ts=iso(300)
        )
        db.add_pet_event(ev1)
        db.add_pet_event(ev2)
        events = db.list_pet_events(pet_id=pet.id)
        assert [e.id for e in events] == [ev2.id, ev1.id]
        assert db.list_pet_events(space_id=sp.id, limit=1)[0].id == ev2.id
        assert db.list_pet_events(space_id="other-space") == []
        assert len(db.list_pet_events(pet_id=pet.id, limit=0)) == 1  # 下限夹到 1
        assert db.delete_pet_events(pet.id) == 2
        assert db.delete_pet_events(pet.id) == 0
        assert db.list_pet_events(pet_id=pet.id) == []
        db.delete_pet_state(pet.id)
        assert db.get_pet_state(pet.id) is None

        # delete_pet 级联清状态与事件
        db.save_pet_state(state)
        db.add_pet_event(ev1)
        assert db.delete_pet(pet.id) is True
        assert db.get_pet(pet.id) is None
        assert db.get_pet_state(pet.id) is None
        assert db.list_pet_events(pet_id=pet.id) == []
        assert db.delete_pet(pet.id) is False
    finally:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 状态机
def test_state_machine_unknown_home_lost_returned_and_bus_events(env: Any) -> None:
    seen: list[dict[str, Any]] = []
    env.bus.subscribe(PET_EVENT_LOST, seen.append)
    env.bus.subscribe(PET_EVENT_RETURNED, seen.append)
    pet = env.svc.save_pet(
        PetProfile(space_id=env.space.id, name="橘猫", species="cat", lost_after_s=60)
    )
    rows = env.svc.status(env.space.id)
    assert len(rows) == 1 and rows[0]["state"] == "unknown"
    assert rows[0]["last_seen_ts"] == "" and rows[0]["effective_lost_after_s"] == 60.0
    assert env.svc.evaluate(now=10_000) == []

    # 首次看到：unknown → home（不算事件）
    assert env.svc.observe(PetObservation(
        space_id=env.space.id, camera_id=env.cam_a.id, species="cat", ts=iso(1000),
    )) == []
    row = env.svc.status()[0]
    assert row["state"] == "home" and row["last_seen_camera_id"] == env.cam_a.id
    assert row["last_seen_camera_name"] == "客厅-东" and row["last_seen_ts"] == iso(1000)
    assert row["lost_since_ts"] == ""
    assert env.svc.evaluate(now=1059) == []  # 59s < 60s

    # 到阈值：home → lost + pet_lost 派发/落库
    lost = env.svc.evaluate(now=1060)
    assert len(lost) == 1
    ev = lost[0]
    assert ev["event"] == PET_EVENT_LOST and ev["pet_id"] == pet.id
    assert ev["pet_name"] == "橘猫" and ev["species"] == "cat"
    assert ev["state"] == "lost" and ev["camera_id"] == env.cam_a.id
    assert ev["last_seen_camera_id"] == env.cam_a.id and ev["lost_after_s"] == 60.0
    assert ev["lost_since_ts"] == iso(1060) and ev["event_id"]
    assert len(seen) == 1 and seen[0]["event_id"] == ev["event_id"]
    assert env.svc.evaluate(now=1200) == [] and len(seen) == 1  # 不重复派发
    row = env.svc.status()[0]
    assert row["state"] == "lost" and row["lost_since_ts"] == iso(1060)

    # 跨摄像头再次看到：lost → home + pet_returned
    returned = env.svc.observe(PetObservation(
        space_id=env.space.id, camera_id=env.cam_b.id, species="cat", ts=iso(1300),
    ))
    assert len(returned) == 1
    ret = returned[0]
    assert ret["event"] == PET_EVENT_RETURNED and ret["state"] == "home"
    assert ret["camera_id"] == env.cam_b.id and ret["lost_since_ts"] == ""
    row = env.svc.status()[0]
    assert row["state"] == "home" and row["last_seen_camera_id"] == env.cam_b.id
    assert row["lost_since_ts"] == "" and row["last_seen_ts"] == iso(1300)
    assert len(seen) == 2 and seen[1]["event"] == PET_EVENT_RETURNED

    events = env.svc.list_events(pet_id=pet.id)
    assert [e.event_type for e in events] == [PET_EVENT_RETURNED, PET_EVENT_LOST]
    assert events[0].detail["lost_since_ts"] == iso(1060)
    assert events[1].detail["elapsed_s"] == 60.0
    stats = env.svc.stats()
    assert stats["available"] is True and stats["observations"] == 2
    assert stats["emitted"] == {PET_EVENT_LOST: 1, PET_EVENT_RETURNED: 1}
    assert stats["last_eval_ts"] == iso(1200)

    # reset：状态清空为 unknown，历史事件保留
    assert env.svc.reset(pet.id) is True
    assert env.svc.status()[0]["state"] == "unknown"
    assert env.svc.reset(pet.id) is True
    assert env.svc.reset("ghost") is False
    assert len(env.svc.list_events(pet_id=pet.id)) == 2


def test_cross_camera_aggregation_and_space_isolation(env: Any) -> None:
    sp1, sp2 = env.space, Space(name="阳台")
    env.db.save_space(sp2)
    cat1 = env.svc.save_pet(
        PetProfile(space_id=sp1.id, name="客厅猫", species="cat", lost_after_s=60)
    )
    cat2 = env.svc.save_pet(
        PetProfile(space_id=sp2.id, name="阳台猫", species="cat", lost_after_s=60)
    )
    env.svc.observe(PetObservation(
        space_id=sp1.id, camera_id=env.cam_a.id, species="cat", ts=iso(1000),
    ))
    # 同空间另一路摄像头看到 → 刷新最后见到，不从原摄像头计时
    env.svc.observe(PetObservation(
        space_id=sp1.id, camera_id=env.cam_b.id, species="cat", ts=iso(1040),
    ))
    row = {r["id"]: r for r in env.svc.status(sp1.id)}[cat1.id]
    assert row["last_seen_camera_id"] == env.cam_b.id and row["last_seen_ts"] == iso(1040)
    assert env.svc.evaluate(now=1099) == []  # 从 1040 起 59s
    lost = env.svc.evaluate(now=1100)  # 60s → 判丢
    assert [e["pet_id"] for e in lost] == [cat1.id]
    assert lost[0]["camera_id"] == env.cam_b.id
    # 另一个空间的档案不受影响
    row2 = env.svc.status(sp2.id)[0]
    assert row2["id"] == cat2.id and row2["state"] == "unknown"


def test_species_identity_disabled_profile_and_threshold_override(env: Any) -> None:
    cat = env.svc.save_pet(PetProfile(space_id=env.space.id, name="猫", species="cat"))
    dog = env.svc.save_pet(PetProfile(space_id=env.space.id, name="狗", species="dog"))
    env.svc.observe(PetObservation(space_id=env.space.id, species="cat", ts=iso(1000)))
    rows = {r["id"]: r for r in env.svc.status()}
    assert rows[cat.id]["state"] == "home" and rows[dog.id]["state"] == "unknown"

    # 停用档案不更新、不判丢
    disabled = env.svc.save_pet(PetProfile(
        space_id=env.space.id, name="旧猫", species="cat", reid_key="old", enabled=False,
    ))
    env.db.save_pet_state(PetState(
        pet_id=disabled.id, space_id=env.space.id, state="home", last_seen_ts=iso(100),
    ))
    emitted = env.svc.evaluate(now=99_999)
    assert all(e["pet_id"] != disabled.id for e in emitted)
    assert {r["id"]: r for r in env.svc.status()}[disabled.id]["state"] == "home"

    # 个体档案：identity 匹配 reid_key；无 identity 不误归到个体
    sp2 = Space(name="卧室")
    env.db.save_space(sp2)
    cam2 = Camera(space_id=sp2.id, name="卧室-门")
    env.db.save_camera(cam2)
    orange = env.svc.save_pet(PetProfile(
        space_id=sp2.id, name="橘猫", species="cat", reid_key="orange-1",
    ))
    black = env.svc.save_pet(PetProfile(
        space_id=sp2.id, name="黑猫", species="cat", reid_key="black-2", lost_after_s=30,
    ))
    env.svc.observe(PetObservation(
        camera_id=cam2.id, species="cat", identity=" ORANGE-1 ", ts=iso(2000),
    ))
    rows = {r["id"]: r for r in env.svc.status(sp2.id)}
    assert rows[orange.id]["state"] == "home" and rows[orange.id]["last_seen_identity"] == "orange-1"
    assert rows[black.id]["state"] == "unknown"
    assert env.svc.observe(PetObservation(camera_id=cam2.id, species="cat", ts=iso(2010))) == []
    assert env.svc.observe(PetObservation(
        camera_id=cam2.id, species="cat", identity="ghost", ts=iso(2020),
    )) == []
    assert env.svc.evaluate(now=2500) == []  # black 从未见过不判丢；orange 默认阈值 1800s

    # 自定义 re-ID 解析器：无 identity 观测归到 black-2；per-pet 阈值 30s 生效
    class _Resolver:
        camwatch_contract = "1.5"

        def resolve(self, observation: Any) -> str | None:
            return "black-2" if observation.species == "cat" else None

    custom = PetPresenceService(env.settings, env.db, env.bus, resolver=_Resolver())
    assert custom.resolver_info["name"] == "custom" and not custom.resolver_info["builtin"]
    custom.observe(PetObservation(camera_id=cam2.id, species="cat", ts=iso(2100)))
    rows = {r["id"]: r for r in custom.status(sp2.id)}
    assert rows[black.id]["state"] == "home" and rows[black.id]["last_seen_identity"] == "black-2"
    assert custom.evaluate(now=2129) == []
    lost = custom.evaluate(now=2130)
    assert [e["pet_id"] for e in lost] == [black.id]
    assert lost[0]["lost_after_s"] == 30.0

    # 解析器抛错：计数并退回观测自带 identity；返回值非字符串同样忽略
    class _Boom:
        def resolve(self, observation: Any) -> Any:
            raise RuntimeError("model down")

    boom = PetPresenceService(env.settings, env.db, env.bus, resolver=_Boom())
    before = boom.stats()["resolver_errors"]
    # orange 上次最后见到 2000；用 2200 的观测经 identity 回退使其回到 home→无转换
    assert boom.observe(PetObservation(
        camera_id=cam2.id, species="cat", identity="orange-1", ts=iso(2200),
    )) == []
    assert boom.stats()["resolver_errors"] == before + 1
    assert {r["id"]: r for r in boom.status(sp2.id)}[orange.id]["last_seen_ts"] == iso(2200)

    class _NonStr:
        def resolve(self, observation: Any) -> Any:
            return 123

    nonstr = PetPresenceService(env.settings, env.db, env.bus, resolver=_NonStr())
    assert nonstr.observe(PetObservation(
        camera_id=cam2.id, species="cat", ts=iso(2300),
    )) == []  # 非字符串 + 无 identity：不归个体
    assert nonstr.stats()["observations"] == 1


def test_stale_observation_ignored_and_unknown_scope(env: Any) -> None:
    pet = env.svc.save_pet(PetProfile(
        space_id=env.space.id, name="猫", species="cat", lost_after_s=50,
    ))
    # camera_id 自动带出所属空间
    env.svc.observe(PetObservation(camera_id=env.cam_a.id, species="cat", ts=iso(1000)))
    assert env.svc.status()[0]["last_seen_camera_id"] == env.cam_a.id
    assert [e["event"] for e in env.svc.evaluate(now=1050)] == [PET_EVENT_LOST]
    # 迟到旧观测（早于最后见到）不回退、不触发“回家”
    assert env.svc.observe(PetObservation(
        camera_id=env.cam_b.id, species="cat", ts=iso(900),
    )) == []
    row = env.svc.status()[0]
    assert row["state"] == "lost" and row["id"] == pet.id
    assert row["last_seen_camera_id"] == env.cam_a.id and row["last_seen_ts"] == iso(1000)
    # 未知空间/摄像头观测被忽略
    assert env.svc.observe(PetObservation(space_id="ghost", species="cat", ts=iso(2000))) == []
    assert env.svc.observe(PetObservation(camera_id="ghost", species="cat", ts=iso(2000))) == []
    assert env.svc.observe(PetObservation(species="cat", ts=iso(2000))) == []
    # 更晚观测回到 home 并派发 pet_returned
    returned = env.svc.observe(PetObservation(
        camera_id=env.cam_b.id, species="cat", ts=iso(1060),
    ))
    assert len(returned) == 1 and returned[0]["event"] == PET_EVENT_RETURNED


def test_incident_derived_observation_and_filters(env: Any) -> None:
    assert env.db.get_rule("pet_appear") is not None
    cat = env.svc.save_pet(PetProfile(space_id=env.space.id, name="橘猫", species="cat"))
    dog = env.svc.save_pet(PetProfile(space_id=env.space.id, name="狗", species="dog"))

    inc = Incident(
        camera_id=env.cam_a.id, space_id=env.space.id, rule_id="pet_appear",
        incident_type="pet_appear", severity="medium", title="宠物出现",
        event_ts=iso(3000), ts=iso(3000), evidence={"gates": {"hit_classes": ["cat"]}},
    )
    env.svc.on_incident(inc)
    row = {r["id"]: r for r in env.svc.status()}[cat.id]
    assert row["state"] == "home" and row["last_seen_camera_id"] == env.cam_a.id
    assert row["last_seen_incident_id"] == inc.id

    # 候选/恢复类事件不当作新的出现
    env.svc.on_incident(inc.model_copy(update={"id": "cand", "incident_type": "pet_appear_candidate"}))
    env.svc.on_incident(inc.model_copy(update={"id": "rec", "incident_type": "pet_appear_recovered"}))
    assert {r["id"]: r for r in env.svc.status()}[cat.id]["last_seen_incident_id"] == inc.id

    # 显式 species / identity 优先；命中类 dog 归到狗档案
    inc2 = Incident(
        camera_id=env.cam_b.id, space_id=env.space.id, rule_id="pet_appear",
        incident_type="pet_appear", severity="medium", title="宠物出现",
        event_ts=iso(3010), ts=iso(3010),
        evidence={"species": "DOG", "pet_identity": "dog-1", "gates": {"hit_classes": ["dog"]}},
    )
    env.svc.on_incident(inc2)
    rows = {r["id"]: r for r in env.svc.status()}
    assert rows[dog.id]["state"] == "home" and rows[dog.id]["last_seen_identity"] == "dog-1"
    assert rows[cat.id]["last_seen_incident_id"] == inc.id

    # 非宠物事件 / 非宠物命中类被忽略
    fall = Incident(
        camera_id=env.cam_a.id, space_id=env.space.id, rule_id="fall",
        incident_type="fall", severity="critical", title="摔倒",
        event_ts=iso(3020), ts=iso(3020), evidence={"gates": {"hit_classes": ["person"]}},
    )
    env.svc.on_incident(fall)
    assert {r["id"]: r for r in env.svc.status()}[cat.id]["last_seen_incident_id"] == inc.id

    # 多物种档案且事件/规则无法区分物种：歧义忽略，不误记任一物种
    sp3 = Space(name="门口")
    env.db.save_space(sp3)
    cam3 = Camera(space_id=sp3.id, name="门口-北")
    env.db.save_camera(cam3)
    env.svc.save_pet(PetProfile(space_id=sp3.id, name="A猫", species="cat"))
    env.svc.save_pet(PetProfile(space_id=sp3.id, name="B狗", species="dog"))
    ambiguous = Incident(
        camera_id=cam3.id, space_id=sp3.id, rule_id="pet_appear",
        incident_type="pet_appear", severity="medium", title="宠物出现",
        event_ts=iso(3030), ts=iso(3030), evidence={},
    )
    env.svc.on_incident(ambiguous)
    assert all(r["state"] == "unknown" for r in env.svc.status(sp3.id))

    # 仅一个物种档案时，无命中类可按规则触发类推断物种
    sp4 = Space(name="书房")
    env.db.save_space(sp4)
    cam4 = Camera(space_id=sp4.id, name="书房-南")
    env.db.save_camera(cam4)
    cat4 = env.svc.save_pet(PetProfile(space_id=sp4.id, name="书房猫", species="cat"))
    inc4 = Incident(
        camera_id=cam4.id, space_id=sp4.id, rule_id="pet_appear",
        incident_type="pet_appear", severity="medium", title="宠物出现",
        event_ts=iso(3035), ts=iso(3035), evidence={},
    )
    env.svc.on_incident(inc4)
    assert {r["id"]: r for r in env.svc.status(sp4.id)}[cat4.id]["state"] == "home"

    # space_id 为空时由 camera 推导；自定义 rule_id（规则不存在）仍按命中类处理
    inc5 = Incident(
        camera_id=env.cam_a.id, rule_id="custom_pet", incident_type="pet_appear",
        severity="medium", title="宠物出现", event_ts=iso(3040), ts=iso(3040),
        evidence={"gates": {"hit_classes": ["cat"]}},
    )
    env.svc.on_incident(inc5)
    assert {r["id"]: r for r in env.svc.status()}[cat.id]["last_seen_incident_id"] == inc5.id
    # 未知摄像头且无空间：忽略不报错
    env.svc.on_incident(Incident(
        camera_id="ghost", rule_id="pet_appear", incident_type="pet_appear",
        severity="medium", title="x", evidence={"gates": {"hit_classes": ["cat"]}},
    ))
    # 兼容 dict 载荷（事件总线队列/插件转发）
    env.svc.on_incident({
        "id": "dict-inc", "camera_id": env.cam_a.id, "space_id": env.space.id,
        "rule_id": "pet_appear", "incident_type": "pet_appear",
        "evidence": {"gates": {"hit_classes": ["cat"]}}, "event_ts": iso(3050),
    })
    assert {r["id"]: r for r in env.svc.status()}[cat.id]["last_seen_incident_id"] == "dict-inc"

    # 订阅处理器异常被吞并记录，不影响主链路
    original = env.svc.observe
    env.svc.observe = lambda obs: (_ for _ in ()).throw(RuntimeError("observe boom"))
    env.svc.on_incident(inc.model_copy(update={"id": "after-boom", "event_ts": iso(3060)}))
    env.svc.observe = original
    assert "observe boom" in env.svc.stats()["last_error"]


def test_pet_appear_species_mismatch_and_vlm_disambiguation(env: Any) -> None:
    """门控物种误判（hit_classes=dog）时的归属：VLM 文案优先，其次规则触发类兜底。"""

    def _space_cam(suffix: str) -> tuple[str, str]:
        sp = Space(name=f"区域-{suffix}")
        env.db.save_space(sp)
        cam = Camera(space_id=sp.id, name=f"摄像头-{suffix}")
        env.db.save_camera(cam)
        return sp.id, cam.id

    def _pet_appear(
        cam_id: str, space_id: str, *, incident_id: str, title: str,
        hit_classes: list[str], verdict: dict[str, Any] | None = None,
        incident_type: str = "pet_appear", rule_id: str = "pet_appear",
    ) -> Incident:
        evidence: dict[str, Any] = {"gates": {"hit_classes": hit_classes}}
        if verdict is not None:
            evidence["verdict"] = verdict
        return Incident(
            id=incident_id, camera_id=cam_id, space_id=space_id, rule_id=rule_id,
            incident_type=incident_type, severity="medium", title=title,
            event_ts=iso(4000), ts=iso(4000), evidence=evidence,
        )

    # 仅猫档案 + 门控误判 dog，但 VLM 结论确认是小猫 → 记到猫，不再静默丢弃
    sp1, cam1 = _space_cam("阳台")
    cat1 = env.svc.save_pet(PetProfile(space_id=sp1, name="橘猫", species="cat"))
    inc1 = _pet_appear(
        cam1, sp1, incident_id="vlm-cat-single",
        title="宠物出现：连续画面中出现小猫并走动",
        hit_classes=["dog"],
        verdict={
            "reason": "连续画面中出现小猫并走动",
            "description": "浅黄白色小猫在水泥地面行走",
        },
    )
    env.svc.on_incident(inc1)
    row1 = {r["id"]: r for r in env.svc.status(sp1)}[cat1.id]
    assert row1["state"] == "home" and row1["last_seen_incident_id"] == inc1.id

    # 同空间猫狗档案都在：门控命中 dog，但 VLM 明确是猫 → 只刷新猫，不误记到狗
    sp2, cam2 = _space_cam("客厅")
    cat2 = env.svc.save_pet(PetProfile(space_id=sp2, name="A猫", species="cat"))
    dog2 = env.svc.save_pet(PetProfile(space_id=sp2, name="B狗", species="dog"))
    inc2 = _pet_appear(
        cam2, sp2, incident_id="vlm-cat-with-dog-profile",
        title="宠物出现：画面中出现小猫",
        hit_classes=["dog"],
        verdict={"reason": "画面中出现小猫", "description": "一只小猫走过"},
    )
    env.svc.on_incident(inc2)
    rows2 = {r["id"]: r for r in env.svc.status(sp2)}
    assert rows2[cat2.id]["last_seen_incident_id"] == inc2.id
    assert rows2[dog2.id]["state"] == "unknown"

    # VLM 确认是猫但空间只有狗档案 → 保持忽略，不能顺势误归到狗
    sp3, cam3 = _space_cam("走廊")
    dog3 = env.svc.save_pet(PetProfile(space_id=sp3, name="C狗", species="dog"))
    inc3 = _pet_appear(
        cam3, sp3, incident_id="vlm-cat-dog-only",
        title="宠物出现：画面中出现小猫", hit_classes=["dog"],
        verdict={"reason": "画面中出现小猫"},
    )
    env.svc.on_incident(inc3)
    assert {r["id"]: r for r in env.svc.status(sp3)}[dog3.id]["state"] == "unknown"

    # 没有 VLM 文案时命中类不匹配，宠物事件仍按规则触发类回退到唯一档案
    sp4, cam4 = _space_cam("书房")
    cat4 = env.svc.save_pet(PetProfile(space_id=sp4, name="书房猫", species="cat"))
    inc4 = _pet_appear(
        cam4, sp4, incident_id="rule-fallback", title="宠物出现",
        hit_classes=["dog"],
    )
    env.svc.on_incident(inc4)
    assert {r["id"]: r for r in env.svc.status(sp4)}[cat4.id]["last_seen_incident_id"] == inc4.id

    # 非宠物事件即使文案提及猫，也不作为宠物观测推进状态
    sp5, cam5 = _space_cam("卧室")
    cat5 = env.svc.save_pet(PetProfile(space_id=sp5, name="卧室猫", species="cat"))
    inc5 = _pet_appear(
        cam5, sp5, incident_id="fall-with-cat", title="摔倒：一名人员抱着猫倒地",
        hit_classes=["person"], verdict={"reason": "人员倒地，旁边有猫"},
        incident_type="fall", rule_id="fall",
    )
    env.svc.on_incident(inc5)
    assert {r["id"]: r for r in env.svc.status(sp5)}[cat5.id]["state"] == "unknown"


def test_cooldown_threshold_conflict_warnings(env: Any) -> None:
    """宠物丢失阈值 <= 已绑定宠物规则冷却时给出软提示（仅告警，不影响状态与保存）。"""
    rule = env.db.get_rule("pet_appear")
    assert rule is not None
    rule.cooldown_s = 60.0
    env.db.save_rule(rule)
    cam_a = env.db.get_camera(env.cam_a.id)
    cam_a.rules = [CameraRule(rule_id="pet_appear", enabled=True)]
    env.db.save_camera(cam_a)
    pet = env.svc.save_pet(PetProfile(
        space_id=env.space.id, name="橘猫", species="cat", lost_after_s=60,
    ))

    def warns() -> list[dict[str, Any]]:
        return {r["id"]: r for r in env.svc.status()}[pet.id]["cooldown_warnings"]

    # 阈值等于冷却也提示（冷却结束前无新观测，仍可能误判丢失）
    got = warns()
    assert len(got) == 1
    assert got[0]["camera_id"] == cam_a.id and got[0]["camera_name"] == cam_a.name
    assert got[0]["rule_id"] == "pet_appear" and got[0]["cooldown_s"] == 60.0
    assert got[0]["threshold_s"] == 60.0 and "冷却 60s" in got[0]["message"]

    # 阈值大于冷却 → 无提示
    pet.lost_after_s = 61.0
    env.svc.save_pet(pet)
    assert warns() == []

    # 阈值小于冷却 → 提示；停用绑定/摄像头/规则或换到其它空间均不提示
    pet.lost_after_s = 30.0
    env.svc.save_pet(pet)
    assert len(warns()) == 1
    cam_a.rules = [CameraRule(rule_id="pet_appear", enabled=False)]
    env.db.save_camera(cam_a)
    assert warns() == []
    cam_a.rules = [CameraRule(rule_id="pet_appear", enabled=True)]
    cam_a.enabled = False
    env.db.save_camera(cam_a)
    assert warns() == []
    cam_a.enabled = True
    env.db.save_camera(cam_a)
    rule.enabled = False
    env.db.save_rule(rule)
    assert warns() == []
    rule.enabled = True
    env.db.save_rule(rule)
    assert len(warns()) == 1

    other_space = Space(name="其它空间")
    env.db.save_space(other_space)
    other_cam = Camera(
        space_id=other_space.id, name="其它摄像头",
        rules=[CameraRule(rule_id="pet_appear", enabled=True)],
    )
    env.db.save_camera(other_cam)
    got = warns()
    assert len(got) == 1 and got[0]["camera_id"] == cam_a.id

    # 非宠物规则不参与冲突提示
    fall = env.db.get_rule("fall")
    assert fall is not None
    fall.cooldown_s = 600.0
    env.db.save_rule(fall)
    cam_a.rules = [CameraRule(rule_id="fall", enabled=True)]
    env.db.save_camera(cam_a)
    assert warns() == []


def test_service_without_bus_and_with_closed_bus(env: Any) -> None:
    pet = env.svc.save_pet(PetProfile(
        space_id=env.space.id, name="猫", species="cat", lost_after_s=10,
    ))
    # event_bus=None：只落库不派发也不报错
    no_bus = PetPresenceService(env.settings, env.db, None)
    no_bus.observe(PetObservation(space_id=env.space.id, species="cat", ts=iso(10_000)))
    lost = no_bus.evaluate(now=10_010)
    assert len(lost) == 1 and lost[0]["pet_id"] == pet.id

    # 总线已关闭：派发失败只记 last_error，状态转换仍落库
    closed_bus = EventBus()
    closed_bus.close()
    bad = PetPresenceService(env.settings, env.db, closed_bus)
    bad.observe(PetObservation(space_id=env.space.id, species="cat", ts=iso(11_000)))
    returned = bad.observe(PetObservation(space_id=env.space.id, species="cat", ts=iso(11_000)))
    # 已 lost → 同秒新观测? 上一行为 home，本行无转换；先评估判丢再观测
    assert returned == []
    bad.evaluate(now=11_100)
    again = bad.observe(PetObservation(space_id=env.space.id, species="cat", ts=iso(11_200)))
    assert len(again) == 1 and again[0]["event"] == PET_EVENT_RETURNED
    assert "派发 pet_returned 失败" in bad.stats()["last_error"]


# --------------------------------------------------------------------------- 生命周期/后台线程
def test_service_start_background_close_and_disabled_monitor(env: Any) -> None:
    pet = env.svc.save_pet(PetProfile(
        space_id=env.space.id, name="零阈值猫", species="cat", lost_after_s=0.0,
    ))
    on_settings = env.settings.model_copy(update={
        "pet_monitor_enabled": True, "pet_eval_interval_s": 0.05,
    })
    svc = PetPresenceService(on_settings, env.db, env.bus)
    svc.start()
    svc.start()  # 幂等
    try:
        stats = svc.stats()
        assert stats["subscribed"] is True and stats["monitor_running"] is True
        inc = Incident(
            camera_id=env.cam_a.id, space_id=env.space.id, rule_id="pet_appear",
            incident_type="pet_appear", severity="medium", title="宠物出现",
            event_ts=now_iso(), evidence={"gates": {"hit_classes": ["cat"]}},
        )
        env.bus.emit_incident(inc)
        # 后台线程以 0.05s 周期评估：阈值 0 → 很快转 lost 并落 pet_lost 事件
        deadline = time.monotonic() + 3.0
        lost_events: list[PetEvent] = []
        while time.monotonic() < deadline:
            lost_events = [
                e for e in env.db.list_pet_events(pet_id=pet.id)
                if e.event_type == PET_EVENT_LOST
            ]
            if lost_events:
                break
            time.sleep(0.02)
        assert lost_events, "后台评估线程应自动派发 pet_lost"
        assert svc.stats()["last_eval_ts"]
    finally:
        svc.close()
    assert svc.stats()["monitor_running"] is False and svc.stats()["subscribed"] is False
    svc.close()  # 幂等

    # 关闭总开关：start 不订阅也不起线程；incident 经总线不再自动推进
    off_settings = env.settings.model_copy(update={"pet_monitor_enabled": False})
    off = PetPresenceService(off_settings, env.db, env.bus)
    off.start()
    try:
        assert off.stats()["subscribed"] is False and off.stats()["monitor_running"] is False
        before = {r["id"]: r for r in off.status()}[pet.id]["last_seen_incident_id"]
        env.bus.emit_incident(inc.model_copy(update={"id": "ignored-inc"}))
        assert {r["id"]: r for r in off.status()}[pet.id]["last_seen_incident_id"] == before
    finally:
        off.close()


# --------------------------------------------------------------------------- re-ID 插件
class _FakeEP:
    def __init__(self, obj: Any, name: str = "acme") -> None:
        self.name = name
        self._obj = obj

    def load(self) -> Any:
        if isinstance(self._obj, Exception):
            raise self._obj
        return self._obj


def _fake_eps(eps: list[Any]) -> Any:
    def _entry_points(*, group: str | None = None) -> list[Any]:
        assert group == "camwatch.pet_reid"
        return list(eps)

    return _entry_points


def test_load_pet_reid_builtin_function_object_class_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolver, info = load_pet_reid("")
    assert isinstance(resolver, SpeciesOnlyResolver) and info["builtin"] is True
    assert info["contract"] == "1.5" and info["error"] == ""
    assert resolver.resolve(PetObservation(space_id="s", species="cat", identity=" X ")) == "x"
    assert resolver.resolve(PetObservation(space_id="s", species="cat")) is None

    # 函数式入口；入口名大小写不敏感
    monkeypatch.setattr(im, "entry_points", _fake_eps([
        _FakeEP(lambda obs: f"fn-{obs.species}"),
    ]))
    resolver, info = load_pet_reid("ACME")
    assert info["name"] == "acme" and info["builtin"] is False and info["error"] == ""
    assert resolver.resolve(PetObservation(space_id="s", species="cat")) == "fn-cat"

    # 对象入口 + 契约版本兼容
    class _ObjResolver:
        camwatch_contract = "1.5"

        def resolve(self, observation: Any) -> str:
            return "obj-id"

    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(_ObjResolver())]))
    resolver, info = load_pet_reid("acme")
    assert resolver.resolve(None) == "obj-id" and info["contract"] == "1.5"

    # 零参类入口自动实例化
    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(_ObjResolver)]))
    resolver, info = load_pet_reid("acme")
    assert resolver.resolve(None) == "obj-id"

    # 契约不兼容 → 回退内置并记录 error
    class _BadContract:
        camwatch_contract = "9.0"

        def resolve(self, observation: Any) -> str:
            return "x"

    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(_BadContract())]))
    resolver, info = load_pet_reid("acme")
    assert isinstance(resolver, SpeciesOnlyResolver) and "契约不兼容" in info["error"]

    # 入口值不支持 resolve / 可调用
    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(123)]))
    resolver, info = load_pet_reid("acme")
    assert isinstance(resolver, SpeciesOnlyResolver) and "resolve" in info["error"]

    # 加载抛错 / 未找到 / 元数据读取失败
    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(RuntimeError("boom"))]))
    resolver, info = load_pet_reid("acme")
    assert "加载失败" in info["error"]
    monkeypatch.setattr(im, "entry_points", _fake_eps([]))
    resolver, info = load_pet_reid("acme")
    assert "未找到" in info["error"]

    def _boom_eps(*, group: str | None = None) -> list[Any]:
        raise RuntimeError("broken metadata")

    monkeypatch.setattr(im, "entry_points", _boom_eps)
    resolver, info = load_pet_reid("acme")
    assert "读取 entry_points 失败" in info["error"]

    # 白名单：默认拒绝；pet_reid.acme / pet_reid.* / * 放行
    class _Good:
        camwatch_contract = "1.5"

        def resolve(self, observation: Any) -> str:
            return "good"

    monkeypatch.setattr(im, "entry_points", _fake_eps([_FakeEP(_Good())]))
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "detector.other")
    resolver, info = load_pet_reid("acme")
    assert isinstance(resolver, SpeciesOnlyResolver) and "白名单" in info["error"]
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "pet_reid.acme")
    resolver, info = load_pet_reid("acme")
    assert info["error"] == "" and resolver.resolve(None) == "good"
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "pet_reid.*")
    resolver, info = load_pet_reid("acme")
    assert info["error"] == ""
    monkeypatch.setenv("CAMWATCH_PLUGIN_ALLOWLIST", "*")
    resolver, info = load_pet_reid("acme")
    assert info["error"] == ""


# --------------------------------------------------------------------------- 装配/健康/降级
def test_build_state_health_event_bus_integration_and_degrade_without_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-pets-state-"))
    s = _settings(tmp, pet_monitor_enabled=True, pet_eval_interval_s=60.0)
    db = Database(s.db_path)
    state = build_state(s, db=db)
    try:
        assert state.pets is not None and state.pets.available
        stats = state.pets.stats()
        assert stats["available"] and stats["subscribed"] and stats["monitor_running"]
        assert stats["resolver"]["builtin"] is True and stats["resolver"]["name"] == ""
        health = _health_payload(state)
        assert health["pets"]["available"] is True
        assert health["pets"]["subscribed"] is True

        # 经真实 EventBus 的 incident 事件自动推进宠物状态
        space = Space(name="客厅")
        db.save_space(space)
        cam = Camera(space_id=space.id, name="客厅-南")
        db.save_camera(cam)
        pet = db.save_pet(PetProfile(
            space_id=space.id, name="猫", species="cat", lost_after_s=600,
        ))
        inc = Incident(
            camera_id=cam.id, space_id=space.id, rule_id="pet_appear",
            incident_type="pet_appear", severity="medium", title="宠物出现",
            event_ts=now_iso(), evidence={"gates": {"hit_classes": ["cat"]}},
        )
        state.event_bus.emit_incident(inc)
        row = {r["id"]: r for r in state.pets.status()}[pet.id]
        assert row["state"] == "home" and row["last_seen_camera_id"] == cam.id
        assert row["last_seen_incident_id"] == inc.id
        assert state.event_bus.stats()["handler_errors"] == 0
    finally:
        state.shutdown()
    assert state.pets.stats()["monitor_running"] is False
    assert state.pets.stats()["subscribed"] is False

    # 不实现 PetRepository 的存储：启动不受影响，宠物能力降级，/api/pets 返回 503
    class _NoPetStorage:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            if name in _PET_REPO_METHODS:
                raise AttributeError(name)
            return getattr(self._inner, name)

    inner = Database(str(tmp / "nopet.db"))
    wrapped = _NoPetStorage(inner)
    s2 = _settings(tmp, db_path=str(tmp / "nopet.db"))
    state2 = build_state(s2, db=wrapped)
    set_state(state2)
    try:
        assert state2.pets is not None and state2.pets.available is False
        assert state2.pets.repository_error
        assert state2.pets.list_pets() == [] and state2.pets.get_pet("x") is None
        assert state2.pets.list_events() == [] and state2.pets.status() == []
        assert state2.pets.evaluate() == []
        assert state2.pets.observe(PetObservation(space_id="x", species="cat")) == []
        assert state2.pets.delete_pet("x") is False and state2.pets.reset("x") is False
        with pytest.raises(RuntimeError):
            state2.pets.save_pet(PetProfile(space_id="x", name="猫"))
        assert _health_payload(state2)["pets"]["available"] is False
        from fastapi.testclient import TestClient

        client = TestClient(create_app(s2, db=wrapped))
        try:
            r = client.get("/api/pets")
            assert r.status_code == 503 and "PetRepository" in r.json()["detail"]
            assert client.get("/api/spaces").status_code == 200
        finally:
            client.close()
    finally:
        state2.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- REST API
def test_pet_api_crud_status_events_observe_evaluate_and_space_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-pets-api-"))
    s = _settings(tmp)
    state = build_state(s)
    set_state(state)
    from fastapi.testclient import TestClient

    client = TestClient(create_app(s))
    try:
        sp = client.post("/api/spaces", json={"name": "客厅"}).json()
        sp2 = client.post("/api/spaces", json={"name": "卧室"}).json()
        cam = client.post("/api/cameras", json={
            "name": "客厅-东", "space_id": sp["id"], "source_type": "direct",
            "pull_url": "rtsp://127.0.0.1/live",
        }).json()
        # 创建校验
        assert client.post("/api/pets", json={
            "name": "橘猫", "space_id": "ghost", "species": "cat",
        }).status_code == 400
        assert client.post("/api/pets", json={
            "name": " ", "space_id": sp["id"], "species": "cat",
        }).status_code == 422
        r = client.post("/api/pets", json={
            "name": "橘猫", "space_id": sp["id"], "species": " CAT ",
            "reid_key": "Orange-1", "lost_after_s": 60, "description": "项圈红",
        })
        assert r.status_code == 200, r.text
        pet = r.json()
        assert pet["species"] == "cat" and pet["reid_key"] == "orange-1"
        assert pet["lost_after_s"] == 60 and pet["enabled"] is True
        dup = client.post("/api/pets", json={
            "name": "另一只", "space_id": sp["id"], "species": "cat", "reid_key": "orange-1",
        })
        assert dup.status_code == 400 and "已存在" in dup.json()["detail"]
        assert [p["id"] for p in client.get("/api/pets").json()] == [pet["id"]]
        assert client.get("/api/pets", params={"space_id": sp2["id"]}).json() == []

        rows = client.get("/api/pets/status").json()
        assert rows[0]["state"] == "unknown" and rows[0]["effective_lost_after_s"] == 60.0
        assert rows[0]["cooldown_warnings"] == []
        assert client.get("/api/pets/status", params={"space_id": sp["id"]}).json()[0]["id"] == pet["id"]
        assert client.get("/api/pets/status", params={"space_id": sp2["id"]}).json() == []

        # 手动观测：摄像头自动带出空间；identity 归一化；无转换 events 为空
        ts_obs = "2026-01-01T10:00:00+08:00"
        r = client.post("/api/pets/observe", json={
            "camera_id": cam["id"], "species": "cat", "identity": "ORANGE-1", "ts": ts_obs,
        })
        assert r.status_code == 200 and r.json() == {"ok": True, "events": []}
        row = client.get("/api/pets/status").json()[0]
        assert row["state"] == "home" and row["last_seen_camera_id"] == cam["id"]
        assert row["last_seen_camera_name"] == "客厅-东"
        assert row["last_seen_ts"] == ts_obs and row["last_seen_identity"] == "orange-1"

        # 观测参数校验
        assert client.post("/api/pets/observe", json={}).status_code == 400
        assert client.post("/api/pets/observe", json={
            "space_id": sp2["id"], "camera_id": cam["id"], "species": "cat",
        }).status_code == 400
        assert client.post("/api/pets/observe", json={
            "camera_id": "ghost", "species": "cat",
        }).status_code == 404
        assert client.post("/api/pets/observe", json={
            "space_id": "ghost", "species": "cat",
        }).status_code == 400
        assert client.post("/api/pets/observe", json={
            "space_id": sp["id"], "species": "",
        }).status_code == 400
        assert client.post("/api/pets/observe", json={
            "space_id": sp["id"], "species": "cat", "ts": "not-a-time",
        }).status_code == 400

        # 立即评估：观测时刻远早于当前，超过 60s 阈值 → pet_lost
        r = client.post("/api/pets/evaluate")
        assert r.status_code == 200 and r.json()["ok"] is True and r.json()["at"]
        events = r.json()["events"]
        assert len(events) == 1 and events[0]["event"] == PET_EVENT_LOST
        assert events[0]["pet_id"] == pet["id"]
        assert client.get("/api/pets/status").json()[0]["state"] == "lost"
        assert client.post("/api/pets/evaluate").json()["events"] == []
        evs = client.get("/api/pets/events").json()
        assert len(evs) == 1 and evs[0]["event_type"] == PET_EVENT_LOST
        assert len(client.get("/api/pets/events", params={
            "pet_id": pet["id"], "space_id": sp["id"], "limit": 10,
        }).json()) == 1
        assert client.get("/api/pets/events", params={"space_id": sp2["id"]}).json() == []
        assert len(client.get("/api/pets/events", params={"limit": 0}).json()) == 1

        # 更晚观测 → home 并派发 pet_returned
        r = client.post("/api/pets/observe", json={
            "space_id": sp["id"], "species": "cat", "identity": "orange-1",
            "ts": "2026-01-01T11:00:00+08:00",
        })
        assert [e["event"] for e in r.json()["events"]] == [PET_EVENT_RETURNED]
        assert [e["event_type"] for e in client.get("/api/pets/events").json()] == [
            PET_EVENT_RETURNED, PET_EVENT_LOST,
        ]

        # 重置
        assert client.post(f"/api/pets/{pet['id']}/reset").status_code == 200
        assert client.get("/api/pets/status").json()[0]["state"] == "unknown"
        assert client.post("/api/pets/ghost/reset").status_code == 404

        # 更新
        r = client.put(f"/api/pets/{pet['id']}", json={"name": "大橘", "lost_after_s": 120})
        assert r.status_code == 200 and r.json()["name"] == "大橘"
        assert r.json()["lost_after_s"] == 120 and r.json()["reid_key"] == "orange-1"
        assert client.put("/api/pets/ghost", json={"name": "x"}).status_code == 404
        assert client.put(f"/api/pets/{pet['id']}", json={"lost_after_s": -5}).status_code == 400
        dog = client.post("/api/pets", json={
            "name": "狗", "space_id": sp["id"], "species": "dog",
        }).json()
        assert client.put(f"/api/pets/{dog['id']}", json={
            "species": "cat", "reid_key": "orange-1",
        }).status_code == 400

        # 改所属空间：旧观测不再归属，状态清空
        client.post("/api/pets/observe", json={
            "space_id": sp["id"], "species": "cat", "identity": "orange-1",
            "ts": "2026-01-02T10:00:00+08:00",
        })
        by_id = {r["id"]: r for r in client.get("/api/pets/status", params={"space_id": sp["id"]}).json()}
        assert by_id[pet["id"]]["state"] == "home"
        r = client.put(f"/api/pets/{pet['id']}", json={"space_id": sp2["id"]})
        assert r.status_code == 200 and r.json()["space_id"] == sp2["id"]
        assert client.get("/api/pets/status", params={"space_id": sp2["id"]}).json()[0]["state"] == "unknown"

        # 空间下仍有关联宠物：阻止删除空间
        r = client.delete(f"/api/spaces/{sp2['id']}")
        assert r.status_code == 400 and "宠物" in r.json()["detail"]

        # 删除档案（级联状态/事件）后 404
        assert client.delete(f"/api/pets/{pet['id']}").status_code == 200
        assert client.delete(f"/api/pets/{pet['id']}").status_code == 404
        assert client.get("/api/pets/events", params={"pet_id": pet["id"]}).json() == []

        # /api/health 暴露宠物状态机与 re-ID 解析器信息
        h = client.get("/api/health").json()
        assert h["pets"]["available"] is True
        assert h["pets"]["resolver"]["builtin"] is True and h["pets"]["resolver"]["error"] == ""
        # /api/pets/status 不存在的空间返回空列表
        assert client.get("/api/pets/status", params={"space_id": "ghost"}).json() == []
    finally:
        client.close()
        state.shutdown()
        set_state(None)
        shutil.rmtree(tmp, ignore_errors=True)
