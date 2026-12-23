"""登录鉴权回归（方案 A）：默认 admin/admin 首登强制改密、Cookie 会话 + CSRF、Bearer 服务令牌。

所有用例显式 ``auth_enabled=True``（conftest 默认把环境变量置 0，供既有业务用例使用）。
运行：
    cd app && .venv/bin/python -m pytest tests/test_auth.py -q
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("CAMWATCH_AUTH_ENABLED", "1")

from fastapi.testclient import TestClient  # noqa: E402

from camwatch.api.deps import build_state, set_state  # noqa: E402
from camwatch.api.main import create_app  # noqa: E402
from camwatch.auth import (  # noqa: E402
    COOKIE_NAME,
    hash_password,
    hash_token,
    new_token,
    validate_new_password,
    verify_password,
)
from camwatch.config import Settings  # noqa: E402
from camwatch.db import Database  # noqa: E402

GOOD_PW = "Camwatch#2026"


def _drop(tmp: Path, state: Any, db: Database | None = None) -> None:
    state.shutdown()
    set_state(None)
    if db is not None:
        db.close()
    shutil.rmtree(tmp, ignore_errors=True)


def make_client(**settings_kw: Any) -> tuple[Path, Settings, Any, TestClient]:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-auth-"))
    kwargs: dict[str, Any] = dict(
        db_path=str(tmp / "auth.db"),
        evidence_dir=str(tmp / "ev"),
        face_dir=str(tmp / "faces"),
        clips_dir=str(tmp / "clips"),
        auto_start=False,
        stream_buffer_s=0.0,
        mqtt_enabled=False,
        auth_enabled=True,
        api_token="",
        session_ttl_s=3600,
    )
    kwargs.update(settings_kw)
    s = Settings(**kwargs)
    state = build_state(s)
    set_state(state)
    app = create_app(s)
    return tmp, s, state, TestClient(app)


def _login(
    client: TestClient, username: str = "admin", password: str = "admin"
) -> Any:
    return client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )


# --------------------------------------------------------------------------- 密码原语
def test_password_hash_and_policy() -> None:
    stored = hash_password("admin")
    assert stored.startswith("scrypt$") and "admin" not in stored
    assert verify_password("admin", stored) is True
    assert verify_password("wrong", stored) is False
    assert verify_password("", stored) is False
    assert verify_password("admin", "not-a-hash") is False
    assert hash_password("admin") != stored, "每次哈希应带随机盐"

    assert validate_new_password("admin", "admin", "short") is not None
    assert validate_new_password("admin", "admin", "admin") is not None
    assert validate_new_password("admin", "admin", "12345678") is not None
    assert validate_new_password("admin", "admin", "admin") is not None
    assert validate_new_password("admin", "OldPass#1", "OldPass#1") is not None
    assert validate_new_password("admin", "admin", GOOD_PW) is None


# --------------------------------------------------------------------------- 默认用户与种子
def test_default_admin_seeded_once_and_password_update_persists() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="camwatch-auth-db-"))
    db_path = str(tmp / "seed.db")
    db = Database(db_path)
    try:
        assert db.count_users() == 1
        user = db.get_user_by_username("admin")
        assert user is not None and user.must_change_password is True
        assert user.password_hash != "admin" and verify_password("admin", user.password_hash)
        # 再次打开同一库不重复种入、不重置已改密码
        db.update_user_password(user.id, hash_password(GOOD_PW))
    finally:
        db.close()
    db2 = Database(db_path)
    try:
        assert db2.count_users() == 1
        again = db2.get_user_by_username("admin")
        assert again is not None and again.must_change_password is False
        assert verify_password(GOOD_PW, again.password_hash) is True
        assert verify_password("admin", again.password_hash) is False
    finally:
        db2.close()
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- 未登录拦截 / 白名单
def test_unauthenticated_blocked_and_public_allowed() -> None:
    tmp, s, state, client = make_client()
    try:
        for method, path in (
            ("get", "/api/cameras"),
            ("get", "/api/status"),
            ("get", "/api/incidents"),
            ("post", "/api/pipeline/sync"),
            ("delete", "/api/incidents"),
            ("get", "/api/health/alerts"),
        ):
            resp = getattr(client, method)(path)
            assert resp.status_code == 401, f"{method} {path} 应 401，实际 {resp.status_code}"
        assert client.get("/docs").status_code == 401
        assert client.get("/openapi.json").status_code == 401

        # 页面层：未登录访问首页 → 302 到独立登录页 /login；登录页与静态资源放行
        root = client.get("/", follow_redirects=False)
        assert root.status_code == 302 and root.headers["location"] == "/login"
        page = client.get("/login")
        assert page.status_code == 200
        assert 'id="loginForm"' in page.text and "/static/login.js" in page.text
        assert client.get("/static/login.js").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/modules/auth.js").status_code == 200
        assert client.get("/api/health").status_code == 200
        me = client.get("/api/auth/me")
        assert me.status_code == 200 and me.json()["authenticated"] is False
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- 登录 + 首登改密 + CSRF
def test_login_force_change_and_csrf() -> None:
    tmp, s, state, client = make_client()
    try:
        assert _login(client, "admin", "wrong").status_code == 401
        assert _login(client, "ghost", "admin").status_code == 401

        r = _login(client, "admin", "admin")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["must_change_password"] is True
        csrf = body["csrf_token"]
        assert csrf
        assert COOKIE_NAME in r.cookies
        set_cookie = r.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie and "samesite=lax" in set_cookie

        # 首登未改密：除改密/登出/me 外的业务接口一律 403；页面跳转到改密页
        blocked = client.get("/api/cameras")
        assert blocked.status_code == 403 and "首次登录" in blocked.json()["detail"]
        must = client.get("/", follow_redirects=False)
        assert must.status_code == 302 and must.headers["location"] == "/login?change=1"
        me = client.get("/api/auth/me").json()
        assert me["authenticated"] is True and me["csrf_token"] == csrf

        # 改密参数校验
        wrong_old = client.post(
            "/api/auth/change-password",
            json={"old_password": "bad", "new_password": GOOD_PW},
            headers={"X-CSRF-Token": csrf},
        )
        assert wrong_old.status_code == 400 and "原密码" in wrong_old.json()["detail"]
        weak = client.post(
            "/api/auth/change-password",
            json={"old_password": "admin", "new_password": "12345678"},
            headers={"X-CSRF-Token": csrf},
        )
        assert weak.status_code == 400

        # 缺 CSRF 头的写请求被拒（Cookie 会话）
        no_csrf = client.post(
            "/api/auth/change-password",
            json={"old_password": "admin", "new_password": GOOD_PW},
        )
        assert no_csrf.status_code == 403 and "CSRF" in no_csrf.json()["detail"]

        # 正确改密：成功且全部会话作废
        ok = client.post(
            "/api/auth/change-password",
            json={"old_password": "admin", "new_password": GOOD_PW},
            headers={"X-CSRF-Token": csrf},
        )
        assert ok.status_code == 200 and ok.json()["relogin"] is True
        assert client.get("/api/cameras").status_code == 401, "改密后旧会话应失效"
        assert _login(client, "admin", "admin").status_code == 401, "旧密码应不可登录"

        r2 = _login(client, "admin", GOOD_PW)
        assert r2.status_code == 200 and r2.json()["must_change_password"] is False
        csrf2 = r2.json()["csrf_token"]

        # 改密后：首页正常返回，访问登录页回首页；?change=1 允许已登录用户主动改密
        home = client.get("/", follow_redirects=False)
        assert home.status_code == 200 and "cameraModal" in home.text
        back = client.get("/login", follow_redirects=False)
        assert back.status_code == 302 and back.headers["location"] == "/"
        vol = client.get("/login?change=1")
        assert vol.status_code == 200 and 'id="changeForm"' in vol.text

        # 改密后可正常访问受保护接口
        assert client.get("/api/cameras").status_code == 200
        # Cookie 写请求：无 CSRF 头 403；正确头 200
        assert client.post("/api/spaces", json={"name": "客厅"}).status_code == 403
        bad = client.post(
            "/api/spaces", json={"name": "客厅"}, headers={"X-CSRF-Token": "nope"}
        )
        assert bad.status_code == 403
        good = client.post(
            "/api/spaces", json={"name": "客厅"}, headers={"X-CSRF-Token": csrf2}
        )
        assert good.status_code == 200, good.text
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- Bearer 服务令牌
def test_bearer_service_token_needs_no_cookie_or_csrf() -> None:
    tmp, s, state, client = make_client(api_token="svc-token-123")
    try:
        h = {"Authorization": "Bearer svc-token-123"}
        # 服务令牌写请求免 CSRF、且不受默认用户首登改密门禁影响
        r = client.post("/api/spaces", json={"name": "书房"}, headers=h)
        assert r.status_code == 200, r.text
        assert client.get("/api/cameras", headers={"X-API-Key": "svc-token-123"}).status_code == 200
        assert client.get("/api/cameras", headers={"Authorization": "Bearer wrong"}).status_code == 401
        me = client.get("/api/auth/me", headers=h).json()
        assert me["authenticated"] is True and me["auth_kind"] == "token"
        assert me["csrf_token"] == "", "Bearer 不应下发 CSRF 令牌"
        assert client.get("/api/cameras").status_code == 401, "不带凭证仍应 401"
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- 登出 / 过期 / TTL
def test_logout_and_session_expiry() -> None:
    tmp, s, state, client = make_client()
    try:
        assert _login(client, "admin", "admin").status_code == 200
        assert client.get("/api/cameras").status_code == 403  # 未改密
        # 登出公开可用，登出后会话失效
        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/auth/me").json()["authenticated"] is False

        # 手工插入已过期会话：401 且过期行被惰性清理
        user = state.db.get_user_by_username("admin")
        assert user is not None
        token = new_token()
        state.db.create_session(
            user_id=user.id,
            token_hash=hash_token(token),
            csrf_token=new_token(),
            expires_at=time.time() - 5,
            created_at=time.time() - 100,
        )
        resp = client.get("/api/cameras", headers={"Cookie": f"{COOKIE_NAME}={token}"})
        assert resp.status_code == 401
        assert state.db.get_session_with_user(hash_token(token)) is None
    finally:
        _drop(tmp, state)


def test_session_ttl_zero_means_no_expiry_cookie() -> None:
    tmp, s, state, client = make_client(session_ttl_s=0)
    try:
        r = _login(client, "admin", "admin")
        assert r.status_code == 200
        set_cookie = r.headers.get("set-cookie", "").lower()
        assert "camwatch_session=" in set_cookie
        assert "max-age" not in set_cookie, "TTL=0 时不应设置 Max-Age（浏览器会话 Cookie）"
        assert client.get("/api/auth/me").json()["authenticated"] is True
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- 登录限流 / Origin 校验
def test_login_lockout_and_origin_check() -> None:
    tmp, s, state, client = make_client()
    try:
        bad_origin = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin"},
            headers={"Origin": "http://evil.example"},
        )
        assert bad_origin.status_code == 403
        good_origin = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "admin"},
            headers={"Origin": "http://testserver"},
        )
        assert good_origin.status_code == 200

        for _ in range(5):
            assert _login(client, "admin", "bad").status_code == 401
        locked = _login(client, "admin", "admin")
        assert locked.status_code == 429, "连续失败 5 次应锁定"
        user = state.db.get_user_by_username("admin")
        assert user is not None and user.locked_until > time.time()
        state.db.update_user_login_failure(user.id, 0, 0.0)
        assert _login(client, "admin", "admin").status_code == 200
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- 关闭开关（测试/排障）
def test_auth_disabled_keeps_open_access() -> None:
    tmp, s, state, client = make_client(auth_enabled=False)
    try:
        assert client.get("/api/cameras").status_code == 200
        assert client.get("/").status_code == 200
        nologin = client.get("/login", follow_redirects=False)
        assert nologin.status_code == 302 and nologin.headers["location"] == "/"
        me = client.get("/api/auth/me").json()
        assert me["authenticated"] is True and me["auth_enabled"] is False
    finally:
        _drop(tmp, state)


# --------------------------------------------------------------------------- 重置脚本
def test_reset_admin_password_script() -> None:
    """scripts/reset_admin_password.py：改密+锁定后重置回 admin/admin 并踢掉旧会话。"""
    tmp, s, state, client = make_client()
    script = Path(__file__).resolve().parents[1] / "scripts" / "reset_admin_password.py"
    try:
        r = _login(client, "admin", "admin")
        assert r.status_code == 200
        csrf = r.json()["csrf_token"]
        changed = client.post(
            "/api/auth/change-password",
            json={"old_password": "admin", "new_password": GOOD_PW},
            headers={"X-CSRF-Token": csrf},
        )
        assert changed.status_code == 200
        assert _login(client, "admin", GOOD_PW).status_code == 200
        for _ in range(5):
            _login(client, "admin", "wrong")
        user = state.db.get_user_by_username("admin")
        assert user is not None and user.locked_until > time.time()

        proc = subprocess.run(
            [sys.executable, str(script), "--db", s.db_path],
            capture_output=True, text=True, cwd=str(script.parents[1]),
        )
        assert proc.returncode == 0, proc.stderr
        assert "admin / admin" in proc.stdout

        user = state.db.get_user_by_username("admin")
        assert user is not None
        assert user.must_change_password is True
        assert user.failed_attempts == 0 and user.locked_until == 0.0
        assert verify_password("admin", user.password_hash) is True
        # 旧会话被吊销、旧密码失效，默认密码可登录且要求改密
        assert client.get("/api/cameras").status_code == 401
        assert _login(client, "admin", GOOD_PW).status_code == 401
        relogin = _login(client, "admin", "admin")
        assert relogin.status_code == 200 and relogin.json()["must_change_password"] is True

        # 数据库路径不存在时报错退出且不新建空库
        missing = tmp / "nope.db"
        bad = subprocess.run(
            [sys.executable, str(script), "--db", str(missing)],
            capture_output=True, text=True, cwd=str(script.parents[1]),
        )
        assert bad.returncode != 0 and not missing.exists()
    finally:
        _drop(tmp, state)
