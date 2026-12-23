"""D1 存储注入点验收：Storage 工厂、协议校验、build_state/create_app 注入、--check 存储段落。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camwatch.api.bootstrap import build_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.api.state import get_state  # noqa: E402
from camwatch.cli import _check_storage  # noqa: E402
from camwatch.config import Settings  # noqa: E402
from camwatch.models import Space  # noqa: E402
from camwatch.storage import (  # noqa: E402
    SCHEMA_VERSION,
    Database,
    Storage,
    StorageConfigError,
    available_backends,
    build_storage,
    validate_storage,
)
from camwatch.storage.factory import storage_methods, storage_problems  # noqa: E402


def _settings(tmp: Path, **kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        db_path=str(tmp / "t.db"), evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"), clips_dir=str(tmp / "clips"),
        clips_enabled=False, face_enabled=False, pose_enabled=False,
        mqtt_enabled=False, auto_start=False, stream_buffer_s=0.0,
    )
    base.update(kw)
    return Settings(**base)


class _DuckStorage:
    """动态返回任意可调用成员的鸭子类型存储（协议成员齐备即通过校验）。"""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **kwargs: None


def test_storage_methods_cover_protocol() -> None:
    methods = storage_methods()
    assert len(methods) >= 50
    assert {"close", "list_spaces", "list_incidents", "search_incidents", "create_session"} <= set(methods)
    assert all(not m.startswith("_") for m in methods)


def test_available_backends_contains_sqlite() -> None:
    assert available_backends() == ["sqlite"]


def test_build_storage_default_sqlite_initializes_schema() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    db = None
    try:
        s = _settings(tmp)
        db = build_storage(s)
        assert isinstance(db, Database)
        assert isinstance(db, Storage)
        assert db.schema_version == SCHEMA_VERSION
        assert Path(s.db_path).exists()
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_unknown_backend_raises_with_choices() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    try:
        s = _settings(tmp, storage_backend="postgres")
        with pytest.raises(StorageConfigError, match="postgres") as exc_info:
            build_storage(s)
        assert "sqlite" in str(exc_info.value)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_storage_backend_env_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STORAGE_BACKEND", "bogus")
    assert Settings(db_path=":memory:").storage_backend == "bogus"
    monkeypatch.delenv("CAMWATCH_STORAGE_BACKEND")
    assert Settings(db_path=":memory:").storage_backend == "sqlite"


def test_validate_storage_accepts_duck_typed_implementation() -> None:
    # 动态 __getattr__ 的实现在 Python 3.12 的 runtime_checkable isinstance 下会被判 False，
    # 装配期校验以 validate_storage 的成员 + 签名检查为准。
    fake = _DuckStorage()
    assert storage_problems(fake) == []
    validate_storage(fake)


def test_validate_storage_reports_missing_and_bad_signature() -> None:
    class _Missing:
        def list_spaces(self) -> list[Any]:
            return []

    missing = storage_problems(_Missing())
    assert any(p.startswith("close:") for p in missing)
    assert any(p.startswith("list_incidents:") for p in missing)
    with pytest.raises(StorageConfigError, match="Storage 协议"):
        validate_storage(_Missing())

    class _BadSignature(_DuckStorage):
        def list_incidents(self) -> list[Any]:  # 协议要求可接收 camera_id / limit
            return []

    problems = storage_problems(_BadSignature())
    assert any(p.startswith("list_incidents: 签名不兼容") for p in problems)
    with pytest.raises(StorageConfigError, match="list_incidents"):
        validate_storage(_BadSignature())


def test_build_state_uses_injected_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    db = Database(str(tmp / "injected.db"))
    state = None
    try:
        s = _settings(tmp, db_path=str(tmp / "unused.db"))
        state = build_state(s, db=db)
        assert state.db is db
        assert not Path(s.db_path).exists(), "注入存储后不应再按 db_path 新建 SQLite"
    finally:
        if state is not None:
            state.shutdown()
        else:
            db.close()
        shutil.rmtree(tmp, ignore_errors=True)


def test_build_state_rejects_invalid_injected_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    try:
        s = _settings(tmp)
        with pytest.raises(StorageConfigError):
            build_state(s, db=object())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_create_app_uses_injected_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("CAMWATCH_STUB", "1")
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    db = Database(str(tmp / "injected.db"))
    try:
        db.save_space(Space(name="注入空间"))
        s = _settings(tmp, db_path=str(tmp / "unused.db"))
        app = create_app(s, db=db)
        with TestClient(app) as client:
            assert get_state().db is db
            resp = client.get("/api/health")
            assert resp.status_code == 200
        assert not Path(s.db_path).exists()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_check_storage_section() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-d1-"))
    try:
        lines: list[str] = []
        ok = _check_storage(_settings(tmp), lines)
        assert ok is True
        text = "\n".join(lines)
        assert "存储后端: sqlite" in text
        assert f"[可用] 存储后端 sqlite (schema v{SCHEMA_VERSION})" in text

        bad_lines: list[str] = []
        ok_bad = _check_storage(_settings(tmp, storage_backend="postgres"), bad_lines)
        assert ok_bad is False
        assert "[不可用] 存储后端 postgres" in "\n".join(bad_lines)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
