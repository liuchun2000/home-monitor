"""CLI 自检（--check / --check --deep / main）与存储校验段落测试。

不启动 uvicorn、不加载真实模型：用临时目录、假权重 zip、假 uvicorn 与假 registry.preflight。
"""
from __future__ import annotations

import shutil
import sys
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

from camwatch import cli, plugins, registry
from camwatch.api import routes as api_routes  # 预先导入，避免 monkeypatch sys.modules 影响包导入
from camwatch.config import Settings
from camwatch.models import Camera
from camwatch import storage as storage_mod


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "cli.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        clips_enabled=False,
        face_enabled=False,
        pose_enabled=False,
        mqtt_enabled=False,
        auto_start=False,
        stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def _mk_zip(path: Path, entries: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


@pytest.fixture()
def tmp(monkeypatch: pytest.MonkeyPatch) -> Path:
    import tempfile

    d = Path(tempfile.mkdtemp(prefix="camwatch-cli-"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def test_check_stub_mode_ok(tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    settings = _settings(tmp)
    rc = cli._check(settings)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "演示模式(stub): 是" in out
    assert "插件契约:" in out
    assert "存储后端: sqlite" in out
    assert f"数据库: {settings.db_path}" in out


def test_check_real_mode_reports_missing_deps_bad_weights_and_vlm(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    # 依赖缺失：cv2 / httpx / ultralytics / insightface
    monkeypatch.setitem(sys.modules, "cv2", None)
    monkeypatch.setitem(sys.modules, "httpx", None)
    monkeypatch.setitem(sys.modules, "ultralytics", None)
    monkeypatch.setitem(sys.modules, "insightface", None)
    monkeypatch.setattr(api_routes, "_probe_vlm", lambda s, stub: (False, "连接拒绝"))

    bad_no_pkl = _mk_zip(tmp / "pose-bad.pt", {"weights/other.bin": b"x"})
    not_zip = tmp / "not-a-zip.pt"
    not_zip.write_bytes(b"plain text")
    settings = _settings(
        tmp,
        yolo_model=str(tmp / "auto-download.pt"),  # 不存在 → 提示首次自动下载
        pose_model=str(not_zip),
        face_enabled=True,
    )
    rc = cli._check(settings)
    out = capsys.readouterr().out
    assert rc == 1
    assert "[缺失] opencv-python-headless" in out
    assert "[缺失] ultralytics" in out
    assert "[缺失] httpx" in out
    assert "[提示] YOLO 权重" in out and "不在本地" in out
    assert "[警告] 姿态权重" in out and "无法读取" in out
    assert "人脸比对依赖缺失" in out
    assert "[警告] VLM 服务不可用：连接拒绝" in out

    # 缺 data.pkl 的 zip 权重：判定疑似不完整
    settings2 = _settings(tmp, yolo_model=str(bad_no_pkl), pose_model=str(tmp / "missing.pt"))
    rc2 = cli._check(settings2)
    out2 = capsys.readouterr().out
    assert rc2 == 1 and "疑似不完整" in out2 and "缺少 data.pkl" in out2


def test_check_real_mode_all_available_returns_zero(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CAMWATCH_STUB", raising=False)
    fake_cv2 = types.ModuleType("cv2")
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)
    monkeypatch.setitem(sys.modules, "ultralytics", types.ModuleType("ultralytics"))
    monkeypatch.setitem(sys.modules, "insightface", types.ModuleType("insightface"))
    monkeypatch.setitem(sys.modules, "onnxruntime", types.ModuleType("onnxruntime"))
    monkeypatch.setattr(api_routes, "_probe_vlm", lambda s, stub: (True, ""))
    good_yolo = _mk_zip(tmp / "yolo.pt", {"weights/data.pkl": b"pkl"})
    good_pose = _mk_zip(tmp / "pose.pt", {"weights/data.pkl": b"pkl"})
    settings = _settings(tmp, yolo_model=str(good_yolo), pose_model=str(good_pose), face_enabled=True)
    rc = cli._check(settings)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "[可用] YOLO 权重" in out and "[可用] 姿态权重" in out
    assert "[可用] insightface / onnxruntime" in out
    assert "[可用] VLM 服务" in out
    assert "演示模式(stub): 否" in out


def test_probe_vlm_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from camwatch.api.routes import system

    settings = _settings(Path("/tmp/unused-cli-probe"), vlm_base_url="http://vlm.local:11434/v1")

    class _Resp:
        def __init__(self, code: int) -> None:
            self.status_code = code

    monkeypatch.setattr("httpx.get", lambda *a, **k: _Resp(200))
    assert system._probe_vlm(settings, False) == (True, "")
    monkeypatch.setattr("httpx.get", lambda *a, **k: _Resp(503))
    ok, err = system._probe_vlm(settings, False)
    assert ok is False and "HTTP 503" in err

    def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("connection refused")

    monkeypatch.setattr("httpx.get", _boom)
    ok2, err2 = system._probe_vlm(settings, False)
    assert ok2 is False and "VLM 服务不可达" in err2
    assert system._probe_vlm(settings, True) == (True, "演示模式：使用 StubVlm")


def test_check_storage_branches(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(tmp)

    monkeypatch.setattr(storage_mod, "build_storage", lambda s: (_ for _ in ()).throw(RuntimeError("磁盘只读")))
    lines: list[str] = []
    assert cli._check_storage(settings, lines) is False
    assert "打开失败: 磁盘只读" in lines[-1]

    class _NoVersion:
        closed = False

        def close(self) -> None:
            self.closed = True

    no_ver = _NoVersion()
    monkeypatch.setattr(storage_mod, "build_storage", lambda s: no_ver)
    lines = []
    assert cli._check_storage(settings, lines) is True
    assert lines[-1] == "[可用] 存储后端 sqlite"
    assert no_ver.closed is True

    class _OldSchema:
        schema_version = 1

    monkeypatch.setattr(storage_mod, "build_storage", lambda s: _OldSchema())
    lines = []
    assert cli._check_storage(settings, lines) is False
    assert "[不兼容] 数据库 schema v1" in lines[-1]

    class _GoodSchema:
        schema_version = storage_mod.SCHEMA_VERSION

    monkeypatch.setattr(storage_mod, "build_storage", lambda s: _GoodSchema())
    lines = []
    assert cli._check_storage(settings, lines) is True
    assert f"[可用] 存储后端 sqlite (schema v{storage_mod.SCHEMA_VERSION})" in lines[-1]


def test_check_plugins_deep_and_multi_notifier_and_incompatible(
    tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp)
    calls: list[dict[str, Any]] = []

    def _fake_preflight(kind: str, name: str, *, deep: bool = False, args: tuple[Any, ...] = ()) -> dict[str, Any]:
        calls.append({"kind": kind, "name": name, "deep": deep, "args": args})
        if kind == "clip_encoder" and deep and len(args) >= 2:
            Path(args[1]).write_bytes(b"tmp")  # 模拟深预检产出文件，应由 _check_plugins 清理
        compat = not (kind == "notifier" and name == "b")
        return {"name": name, "compatible": compat, "contract": "1.5", "reason": "" if compat else "主版本不兼容"}

    monkeypatch.setattr(registry, "preflight", _fake_preflight)
    monkeypatch.setattr(plugins, "COMPONENT_KINDS", ("detector", "clip_encoder", "stream", "tracker", "notifier"))
    settings.notifier_impls = "a,b"
    lines: list[str] = []
    ok = cli._check_plugins(settings, False, lines, deep=True)
    assert ok is False
    assert any(f"detector={registry.DEFAULT_IMPL['detector']}" in ln for ln in lines)
    assert any(ln.startswith("[不兼容] notifier[b]") for ln in lines)
    assert any("主版本不兼容" in ln for ln in lines)
    by_kind = {c["kind"]: c for c in calls}
    assert len(by_kind["clip_encoder"]["args"]) == 5
    clip_path = Path(by_kind["clip_encoder"]["args"][1])
    assert not clip_path.exists(), "clip_encoder 深预检的临时文件应被清理"
    assert len(by_kind["stream"]["args"]) == 2 and isinstance(by_kind["stream"]["args"][1], Camera)
    assert len(by_kind["detector"]["args"]) == 1
    assert [c["name"] for c in calls if c["kind"] == "notifier"] == ["a", "b"]

    # 非 deep：不构造参数
    calls.clear()
    lines = []
    assert cli._check_plugins(settings, False, lines, deep=False) is False
    assert all(c["args"] == () for c in calls)

    # 多通道配置非法：报错段落且不影响后续 kind 预检
    settings.notifier_impls = "a,,b"
    lines = []
    assert cli._check_plugins(settings, True, lines) is False
    assert any("[配置错误] 通知器多通道" in ln for ln in lines)


def test_check_event_subscribers_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    from camwatch import events

    # 无 entry points：直接通过、不输出段落
    monkeypatch.setattr(events, "iter_event_entry_points", lambda: [])
    lines: list[str] = []
    assert cli._check_event_subscribers(lines) is True
    assert lines == []

    class _Ep:
        name = "incident.bad"

    monkeypatch.setattr(events, "iter_event_entry_points", lambda: [_Ep()])
    monkeypatch.setattr(
        events, "probe_event_subscriber",
        lambda ep: {"label": ep.name, "compatible": False, "contract": "2.0", "priority": 0, "reason": "主版本不兼容"},
    )
    lines = []
    assert cli._check_event_subscribers(lines) is False
    assert any("[不兼容] incident.bad" in ln for ln in lines)
    assert any("主版本不兼容" in ln for ln in lines[1:])


def test_check_plugins_failover_chain_and_bad_config(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(tmp)
    calls: list[tuple[str, str]] = []

    def _fake_preflight(kind: str, name: str, *, deep: bool = False, args: tuple[Any, ...] = ()) -> dict[str, Any]:
        calls.append((kind, name))
        compat = name != "__missing__"
        return {"name": name, "compatible": compat, "contract": "1.5", "reason": "" if compat else "未找到实现"}

    monkeypatch.setattr(registry, "preflight", _fake_preflight)
    settings.detector_impls = "__a__,__missing__"
    lines: list[str] = []
    assert cli._check_plugins(settings, False, lines) is False
    assert ("detector", "__a__") in calls and ("detector", "__missing__") in calls
    assert any("[不兼容] detector[__missing__]" in ln for ln in lines)
    assert not any("detector=yolo" in ln for ln in lines), "配置了 failover 链时不应只查默认实现"

    # 互斥配置显式报错
    settings.detector_impl = "yolo"
    lines = []
    assert cli._check_plugins(settings, False, lines) is False
    assert any("[配置错误] detector 多实现链" in ln for ln in lines)


def test_check_plugin_routes_and_pet_reid(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from camwatch.api import plugin_routes
    from camwatch import pets

    settings = _settings(tmp)
    monkeypatch.setattr(plugin_routes, "probe_plugin_routes", lambda: [
        {"label": "routes.acme", "compatible": True, "contract": "1.5", "reason": ""},
        {"label": "routes.bad", "compatible": False, "contract": None, "reason": "主版本不兼容"},
    ])
    lines: list[str] = []
    assert cli._check_plugin_routes(lines) is False
    assert any("插件路由（camwatch.routes）:" in ln for ln in lines)
    assert any("[可用] routes.acme (契约 1.5)" in ln for ln in lines)
    assert any("[不兼容] routes.bad" in ln for ln in lines)
    assert any("主版本不兼容" in ln for ln in lines)

    monkeypatch.setattr(plugin_routes, "probe_plugin_routes", lambda: [])
    lines = []
    assert cli._check_plugin_routes(lines) is True and lines == []

    lines = []
    assert cli._check_pet_reid(settings, lines) is True
    assert any("[可用] pet_reid=SPECIES_ONLY" in ln for ln in lines)

    settings.pet_reid_impl = "acme"
    monkeypatch.setattr(
        pets, "load_pet_reid",
        lambda impl: (None, {"name": impl, "builtin": True, "contract": "1.5",
                             "module": "", "error": "入口 pet_reid.acme 被白名单排除"}),
    )
    lines = []
    assert cli._check_pet_reid(settings, lines) is False
    assert any("[不兼容] pet_reid=acme" in ln for ln in lines)
    assert any("白名单排除" in ln for ln in lines)


def test_main_deep_requires_check_and_uvicorn_paths(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--deep"])

    env_file = tmp / "cli.env"
    env_file.write_text(
        f"CAMWATCH_STUB=1\nCAMWATCH_DB={tmp / 'm.db'}\nCAMWATCH_EVIDENCE_DIR={tmp / 'ev'}\n"
        "CAMWATCH_FACE_DIR=" + str(tmp / "faces") + "\nCAMWATCH_CLIPS_DIR=" + str(tmp / "clips") + "\n",
        encoding="utf-8",
    )
    # --check 走 main 全路径
    assert cli.main(["--check", "--env-file", str(env_file)]) == 0
    assert "演示模式(stub): 是" in capsys.readouterr().out

    # 未安装 uvicorn：提示并返回 1
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    assert cli.main(["--env-file", str(env_file)]) == 1
    assert "未安装 uvicorn" in capsys.readouterr().err

    # 正常启动：透传 host/port/reload/log_level 到 uvicorn.run
    runs: list[dict[str, Any]] = []
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda target, **kwargs: runs.append({"target": target, **kwargs})  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    rc = cli.main(["--host", "127.0.0.1", "--port", "9999", "--reload", "--env-file", str(env_file)])
    assert rc == 0
    assert runs and runs[0]["target"] == "camwatch.api.main:app"
    assert runs[0]["host"] == "127.0.0.1" and runs[0]["port"] == 9999 and runs[0]["reload"] is True
    out = capsys.readouterr().out
    assert "camwatch 启动 → http://127.0.0.1:9999" in out
