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

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")  # 既有用例默认关闭登录鉴权
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["CAMWATCH_STUB"] = "1"

from fastapi.testclient import TestClient      # noqa: E402

from camwatch.api.deps import build_state, set_state   # noqa: E402
from camwatch.api.main import create_app               # noqa: E402
from camwatch.config import Settings                   # noqa: E402
from camwatch.models import PipelineState               # noqa: E402

passed: list[str] = []


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-api-"))
    settings = Settings(
        db_path=str(tmp / "api.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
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
    # 阶段1/4：JS 从单页拆到 /static/app.js（ES module 入口），再拆到 /static/modules/*.js。
    # 断言语义不变（脚本随页面提供），这里按模块分别验关键函数。
    assert r.status_code == 200 and 'src="/static/app.js' in r.text, "首页应引用 app.js"
    assert 'type="module"' in r.text, "app.js 应以 ES module 方式加载"
    entry_js = client.get("/static/app.js").text
    cameras_js = client.get("/static/modules/cameras.js").text
    incidents_js = client.get("/static/modules/incidents.js").text
    status_js = client.get("/static/modules/status.js").text
    assert "cameraModal" in r.text and "function editCam" in cameras_js, "摄像头编辑弹窗与脚本应随页面提供"
    assert "tickCooldowns" in status_js and "reset-cooldown" in status_js, "冷却倒计时与重置入口应随页面提供"
    assert "api('/api/status')" in cameras_js and "resetCooldown" in cameras_js and "data-cooldown-until" in cameras_js, "冷却倒计时与重置应挂在摄像头列表的绑定规则上"
    assert "/api/status" not in incidents_js and "resetCooldown" not in incidents_js and "cooldown-countdown" not in incidents_js, "事件记录页不应再展示或操作冷却"
    assert entry_js.lstrip().startswith("/*") and "./modules/core.js" in entry_js, "入口应装配 ES modules"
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
    assert cam["stream_max_age_s"] == 0, "新建摄像头连接寿命应默认 0（关闭周期重建）"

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

    # --- 实时监控快照：复用运行中管道的帧源，返回 JPEG，不额外拉流
    snap = client.get(f"/api/cameras/{cam['id']}/snapshot")
    assert snap.status_code == 200, f"实时监控应能出帧: {snap.status_code} {snap.text[:200]}"
    assert snap.headers["content-type"].startswith("image/jpeg"), "快照应为 JPEG"
    assert snap.content[:2] == b"\xff\xd8", "快照内容应是合法 JPEG（SOI 头）"
    assert "no-store" in snap.headers.get("cache-control", ""), "快照不应被浏览器缓存"
    assert client.get("/api/cameras/no-such/snapshot").status_code == 404
    passed.append("实时监控快照接口（运行中出帧 + 不存在报 404）")

    # --- 冷却倒计时字段 + 手动重置 API
    w = state.supervisor.workers.get(cam["id"])
    rt = w.runtimes["fall"]
    w._set_cooldown(rt, 60.0)
    w._set_rule_state(rt, PipelineState.COOLDOWN, "测试冷却")
    st2 = client.get("/api/status").json()
    row = next(x for x in st2 if x["camera_id"] == cam["id"])
    fr = next(x for x in row["rules"] if x["rule_id"] == "fall")
    assert fr["cooldown_until_wall"] > time.time() + 55, "状态应带冷却墙上截止供前端倒计时"
    r = client.post(f"/api/cameras/{cam['id']}/rules/fall/reset-cooldown")
    assert r.status_code == 200 and r.json()["was_cooling"] is True, r.text
    assert client.post(f"/api/cameras/{cam['id']}/rules/not-bound/reset-cooldown").status_code == 400
    assert client.post("/api/cameras/no-such/rules/fall/reset-cooldown").status_code == 404
    passed.append("冷却倒计时字段 + 手动重置 API")

    client.post(f"/api/cameras/{cam['id']}/stop")
    # 停止后无实时画面：快照应明确 503，前端据此显示"等待画面"
    assert client.get(f"/api/cameras/{cam['id']}/snapshot").status_code == 503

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

    # --- 家人库：一次录入多张 + 单张向后兼容
    # stub 模式会拒绝一切录入，这里临时注入一个假识别器来跑通成功/部分成功路径。
    import base64
    import cv2
    import numpy as np

    def _png(color: int) -> str:
        ok, buf = cv2.imencode(".png", np.full((48, 48, 3), color, dtype=np.uint8))
        assert ok
        return "data:image/png;base64," + base64.b64encode(buf.tobytes()).decode()

    class FakeFace:
        def __init__(self, root: Path) -> None:
            self.root = root
            self.calls: list[str] = []
            self.counts: dict[str, int] = {}

        def add_person(self, name: str, image: object) -> bool:
            # 全黑图模拟「没检出人脸」，返回 False；其余成功
            ok = bool(image is not None and image.mean() > 0)  # type: ignore[union-attr]
            self.calls.append(name)
            if ok:
                self.counts[name] = self.counts.get(name, 0) + 1
                d = self.root / name
                d.mkdir(parents=True, exist_ok=True)
                (d / f"{self.counts[name]}.jpg").write_bytes(b"fake")
            return ok

        def list_people(self) -> dict[str, int]:
            return dict(self.counts)

        def rename_person(self, old_name: str, new_name: str) -> dict[str, int]:
            from camwatch.vision.face import valid_face_name
            old, new = old_name.strip(), new_name.strip()
            if not valid_face_name(old) or not valid_face_name(new):
                raise ValueError("姓名非法")
            if old not in self.counts:
                raise ValueError(f"家人「{old}」不存在")
            if old == new:
                return dict(self.counts)
            if new in self.counts:
                raise ValueError(f"姓名「{new}」已被占用")
            self.counts[new] = self.counts.pop(old)
            src, dst = self.root / old, self.root / new
            if src.is_dir():
                src.rename(dst)
            return dict(self.counts)

        def delete_person(self, name: str) -> dict[str, int]:
            from camwatch.vision.face import valid_face_name
            import shutil
            name = name.strip()
            if not valid_face_name(name):
                raise ValueError("姓名非法")
            d = self.root / name
            if name not in self.counts and not d.is_dir():
                raise ValueError(f"家人「{name}」不存在")
            if d.is_dir():
                shutil.rmtree(d)
            self.counts.pop(name, None)
            return dict(self.counts)

        def reload_gallery(self) -> dict[str, int]:
            # FaceLibrary 契约要求：重建索引并返回人数统计（假实现直接回内存计数）
            return dict(self.counts)

    face_root = tmp / "faces"           # 与 Settings(face_dir=...) 一致
    old_face, old_stub = state.face, state.stub
    state.face, state.stub = FakeFace(face_root), False
    try:
        # 旧格式 image_b64 单张仍可用
        r = client.post("/api/faces", json={"name": "测试人", "image_b64": _png(200)})
        assert r.status_code == 200 and r.json()["added"] == 1 and r.json()["total"] == 1
        # 新格式 images_b64 一次录入多张
        r = client.post("/api/faces", json={"name": "测试人", "images_b64": [_png(150), _png(160)]})
        assert r.status_code == 200 and r.json()["added"] == 2 and r.json()["total"] == 2
        # 部分成功：一张有效 + 一张「没检出人脸」，成功的不被失败的拖累
        r = client.post("/api/faces", json={"name": "测试人", "images_b64": [_png(120), _png(0)]})
        body = r.json()
        assert r.status_code == 200 and body["added"] == 1 and body["total"] == 2
        assert len(body["failed"]) == 1 and body["failed"][0]["index"] == 1, "应报告第 2 张失败"
        # 全部失败：沿用旧的 400 语义
        r = client.post("/api/faces", json={"name": "测试人", "image_b64": _png(0)})
        assert r.status_code == 400

        # --- 家人改名
        # 先把「测试人」的名字腾出来，验证改名后目录与索引都跟着变
        r = client.put("/api/faces/rename", json={"old_name": "测试人", "new_name": "爸爸"})
        assert r.status_code == 200, "改名应成功"
        body = r.json()
        assert "爸爸" in body["people"] and "测试人" not in body["people"]
        assert "爸爸" in body["photos"] and (face_root / "爸爸").is_dir(), "目录应同步改名"
        assert not (face_root / "测试人").exists()
        # 改成同名视为 no-op
        r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "爸爸"})
        assert r.status_code == 200
        # 目标名已占用 -> 400
        client.post("/api/faces", json={"name": "妈妈", "images_b64": [_png(180)]})
        r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "妈妈"})
        assert r.status_code == 400, "改到已占用的姓名应拒绝"
        # 非法姓名（目录穿越）-> 400
        r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "../evil"})
        assert r.status_code == 400, "非法姓名应拒绝"
        # 不存在的 old -> 400
        r = client.put("/api/faces/rename", json={"old_name": "不存在", "new_name": "某人"})
        assert r.status_code == 400

        # --- 按人批量删除
        assert (face_root / "爸爸").is_dir(), "删除前目录应存在"
        r = client.delete("/api/faces/person/爸爸")
        assert r.status_code == 200, "按人删除应成功"
        body = r.json()
        assert body["deleted"] >= 1 and "爸爸" not in body["people"], "应报告删除数并移除索引"
        assert not (face_root / "爸爸").exists(), "照片目录应被删除"
        assert "妈妈" in body["people"], "删除一人不应影响其他人"
        # 删除不存在的人 -> 400
        r = client.delete("/api/faces/person/不存在")
        assert r.status_code == 400
        # 非法姓名（目录穿越）-> 路由层 404 或接口层 400 都算拦截成功
        r = client.delete("/api/faces/person/..%2Fevil")
        assert r.status_code in (400, 404)
    finally:
        state.face, state.stub = old_face, old_stub

    # 演示模式下改名/删除同样被拒绝
    r = client.put("/api/faces/rename", json={"old_name": "爸爸", "new_name": "妈妈"})
    assert r.status_code == 400, "演示模式不允许改名"
    r = client.delete("/api/faces/person/爸爸")
    assert r.status_code == 400, "演示模式不允许删除家人"

    # --- 综合监控看板：空初始 / 去重保序 / 上限 9 / 删除摄像头与幽灵条目清理
    assert client.get("/api/dashboard").json() == [], "看板初始应为空"
    db_cam_ids: list[str] = []
    for i in range(10):
        c = client.post("/api/cameras", json={
            "space_id": space["id"], "name": f"看板{i}",
            "source_type": "direct", "pull_url": f"rtsp://dash/{i}",
            "enabled": False, "rules": [],   # 停用且无规则，不启动 worker
        }).json()
        db_cam_ids.append(c["id"])
    # 不存在的摄像头 -> 400
    assert client.put("/api/dashboard", json={"camera_ids": ["no-such"]}).status_code == 400, "看板应校验摄像头存在"
    # 去重保序
    r = client.put("/api/dashboard", json={"camera_ids": [db_cam_ids[0], db_cam_ids[1], db_cam_ids[0]]})
    assert r.status_code == 200 and r.json() == [db_cam_ids[0], db_cam_ids[1]], "看板应去重保序"
    assert client.get("/api/dashboard").json() == [db_cam_ids[0], db_cam_ids[1]]
    # 超过 9 路 -> 400；正好 9 路 -> 200
    assert client.put("/api/dashboard", json={"camera_ids": db_cam_ids[:10]}).status_code == 400, "看板最多 9 路"
    r = client.put("/api/dashboard", json={"camera_ids": db_cam_ids[:9]})
    assert r.status_code == 200 and len(r.json()) == 9, "9 路应放行"
    # 删除看板上的摄像头 -> 自动从看板移除
    assert client.delete(f"/api/cameras/{db_cam_ids[0]}").status_code == 200
    assert db_cam_ids[0] not in client.get("/api/dashboard").json(), "删除摄像头应清理看板引用"
    # GET 应剔除库里已不存在的幽灵 id 并回写
    state.db.set_dashboard([db_cam_ids[1], "ghost-id"])
    assert client.get("/api/dashboard").json() == [db_cam_ids[1]], "GET 应过滤幽灵 id"
    # 清理本段创建的摄像头，保持后面 cameras==[] 的断言成立
    for cid in db_cam_ids[1:]:
        assert client.delete(f"/api/cameras/{cid}").status_code == 200
    assert client.get("/api/dashboard").json() == [], "摄像头删完后看板应为空"
    passed.append("综合监控看板：空初始/去重/上限9/删除与幽灵清理")

    # --- 更新与删除
    r = client.put("/api/rules/fall", json={"confidence_threshold": 0.75})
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
    passed.append("家人库一次录入多张 + 单张兼容")
    passed.append("家人改名 + 冲突/非法校验")
    passed.append("按人批量删除照片")
    print("PASS:", " / ".join(passed))


if __name__ == "__main__":
    main()
