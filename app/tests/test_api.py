"""HTTP 冒烟自测：空间/摄像头/规则 CRUD、状态、事件、家人库、页面。

运行：
    cd app && CAMWATCH_STUB=1 python tests/test_api.py
说明：用 TestClient 直接驱动 FastAPI，不需要 uvicorn、不需要真实摄像头。
      stub 模式下一路摄像头会在几秒内跑出事件，用来验证"配置 → 管道 → 落库"确实通了。
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["CAMWATCH_STUB"] = "1"

from fastapi.testclient import TestClient      # noqa: E402

from camwatch.api.deps import build_state, set_state   # noqa: E402
from camwatch.api.main import create_app               # noqa: E402
from camwatch.config import Settings                   # noqa: E402

passed: list[str] = []


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-api-"))
    settings = Settings(
        db_path=str(tmp / "api.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        auto_start=True,
        # 显式关闭流缓冲：测试进程 import api.main 时会把本地 .env 灌进环境变量，
        # 不能让本机配置的缓冲秒数拖慢/影响端到端等待时间（缓冲行为由 test_stream_health 覆盖）。
        stream_buffer_s=0.0,
        # 同理，.env 里的 MQTT 配置也会被灌进环境变量；测试临时库里的演示告警
        # 不能发到本机真实 broker，否则订阅端会收到 API 查询不到的“幽灵事件”。
        mqtt_enabled=False,
    )
    state = build_state(settings)
    set_state(state)
    app = create_app(settings)
    client = TestClient(app)

    # --- 页面与健康检查
    r = client.get("/")
    assert r.status_code == 200 and "camwatch" in r.text, "管理页面应可打开"
    assert "cameraModal" in r.text and "function editCam" in r.text, "摄像头编辑弹窗与脚本应随页面提供"
    h = client.get("/api/health").json()
    assert h["stub"] is True, "应为演示模式"
    assert h["pose"] and h["face"], "演示模式应注入姿态与人脸 stub"

    # --- 空间 / 摄像头 / 规则
    space = client.post("/api/spaces", json={"name": "客厅大门", "description": "入户"}).json()
    rules = client.get("/api/rules").json()
    assert len(rules) >= 5, f"应预置 5 类规则，实际 {len(rules)}"
    assert any(r["use_pose"] for r in rules), "摔倒规则应启用姿态初筛"
    assert any(r["use_face"] for r in rules), "陌生人规则应启用人脸初筛"

    cam = client.post(
        "/api/cameras",
        json={
            "space_id": space["id"],
            "name": "大门",
            "source_type": "mediamtx",
            "ingest_path": "cam_front_door",
            "rules": [{"rule_id": "fall", "enabled": True, "overrides": {"idle_interval_s": 0.1}}],
        },
    ).json()
    assert cam["pull_url"].endswith("cam_front_door"), "mediamtx 应自动拼出拉流地址"
    assert cam["stream_max_age_s"] == 180, "新建摄像头连接寿命应默认 180s（老摄像头行为不变）"

    # 参数覆盖生效：摄像头级把巡检周期压到 0.1s
    st = client.get("/api/status").json()
    assert st and st[0]["camera_id"] == cam["id"]

    probe = client.post(f"/api/cameras/{cam['id']}/probe").json()
    assert probe["ok"] is True, "演示模式 probe 应直接通过"

    # --- 管道跑起来并落库
    client.post(f"/api/cameras/{cam['id']}/start")
    deadline = time.time() + 12
    incidents = []
    while time.time() < deadline:
        incidents = client.get("/api/incidents").json()
        if incidents:
            break
        time.sleep(0.2)
    assert incidents, "启动后应产生事件（演示模式：有人 + 姿态确认倒地）"
    first = incidents[0]
    assert first["incident_type"] == "fall", f"应为摔倒事件，实际 {first['incident_type']}"
    assert first["evidence"].get("gates", {}).get("pose"), "事件证据应包含姿态判断"

    client.post(f"/api/cameras/{cam['id']}/stop")

    # --- 摄像头全字段编辑（含事件规则绑定与参数覆盖）
    r = client.put(
        f"/api/cameras/{cam['id']}",
        json={
            "name": "大门-改",
            "space_id": space["id"],
            "source_type": "mediamtx",
            "pull_url": "",
            "ingest_path": "cam_front_door_v2",
            "stream_max_age_s": 0,   # 逐路关闭周期重建
            "enabled": False,
            "rules": [{"rule_id": "stranger", "enabled": True, "overrides": {"idle_interval_s": 0.2}}],
        },
    )
    assert r.status_code == 200, r.text
    edited = r.json()
    assert edited["stream_max_age_s"] == 0, "连接寿命应按摄像头独立设置（0=关闭周期重建）"
    assert edited["name"] == "大门-改", "名称应可改"
    assert edited["space_id"] == space["id"], "所属空间应可改"
    assert edited["source_type"] == "mediamtx"
    assert edited["pull_url"].endswith("cam_front_door_v2"), "编辑时 mediamtx 也应自动补全拉流地址"
    assert edited["enabled"] is False, "启用状态应可改"
    assert [x["rule_id"] for x in edited["rules"]] == ["stranger"], "事件规则绑定应可改"
    assert edited["rules"][0]["overrides"]["idle_interval_s"] == 0.2, "摄像头级参数覆盖应可改"
    # 局部更新：只改名称，其余字段（含已绑定规则）不得丢失
    r = client.put(f"/api/cameras/{cam['id']}", json={"name": "大门-局部"})
    assert r.status_code == 200
    partial = r.json()
    assert partial["name"] == "大门-局部"
    assert [x["rule_id"] for x in partial["rules"]] == ["stranger"], "PUT 局部更新不应丢失已绑定规则"
    # 校验 space_id 存在
    r = client.put(f"/api/cameras/{cam['id']}", json={"space_id": "not-exist"})
    assert r.status_code == 400, "应校验 space_id 存在"

    # --- 家人库
    faces = client.get("/api/faces").json()
    assert faces["enabled"] is True and faces["backend"] == "StubFaceRecognizer"
    r = client.post("/api/faces", json={"name": "爸爸", "image_b64": "AAAA"})
    assert r.status_code == 400, "演示模式不允许录入家人"

    # --- 更新与删除
    r = client.put(f"/api/rules/fall", json={"confidence_threshold": 0.75})
    assert r.status_code == 200 and r.json()["confidence_threshold"] == 0.75, "规则应可局部更新"
    r = client.delete(f"/api/cameras/{cam['id']}")
    assert r.status_code == 200
    assert client.get("/api/cameras").json() == []

    state.shutdown()
    passed.append("页面/健康检查")
    passed.append("空间-摄像头-规则 CRUD")
    passed.append("probe / start / stop")
    passed.append("摄像头全字段编辑 + 规则绑定/覆盖可改")
    passed.append("管道落库 + 姿态证据")
    passed.append("家人库接口与规则局部更新")
    print("PASS:", " / ".join(passed))


if __name__ == "__main__":
    main()
