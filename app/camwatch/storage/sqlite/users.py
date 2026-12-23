"""用户与会话（users / sessions）持久化 mixin：登录鉴权数据面。"""

from __future__ import annotations

import sqlite3

from ...auth import SessionRecord, UserRecord
from ...models import now_iso
from .base import SqliteStore


def _user_from_row(row: sqlite3.Row) -> UserRecord:
    return UserRecord(
        id=int(row["id"]),
        username=str(row["username"]),
        password_hash=str(row["password_hash"]),
        must_change_password=bool(row["must_change_password"]),
        failed_attempts=int(row["failed_attempts"] or 0),
        locked_until=float(row["locked_until"] or 0.0),
        last_login_at=str(row["last_login_at"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


class UsersMixin(SqliteStore):
    def count_users(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"]) if row else 0

    def get_user_by_username(self, username: str) -> UserRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username=?", (username,)
            ).fetchone()
        return _user_from_row(row) if row else None

    def get_user(self, user_id: int) -> UserRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        return _user_from_row(row) if row else None

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        must_change_password: bool = True,
    ) -> int:
        """新增用户；用户名重复时抛 sqlite3.IntegrityError。"""
        now = now_iso()
        with self._lock, self._conn:
            cur = self._conn.execute(
                """INSERT INTO users(
                       username, password_hash, must_change_password, created_at, updated_at)
                   VALUES (?,?,?,?,?)""",
                (username, password_hash, 1 if must_change_password else 0, now, now),
            )
            return int(cur.lastrowid or 0)

    def update_user_login_failure(
        self, user_id: int, failed_attempts: int, locked_until: float
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE users SET failed_attempts=?, locked_until=?, updated_at=? WHERE id=?",
                (int(failed_attempts), float(locked_until), now_iso(), int(user_id)),
            )

    def mark_user_login_success(self, user_id: int) -> None:
        now = now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET failed_attempts=0, locked_until=0,
                       last_login_at=?, updated_at=? WHERE id=?""",
                (now, now, int(user_id)),
            )

    def update_user_password(self, user_id: int, password_hash: str) -> None:
        """改密：写入新哈希、清除首登改密标记与失败计数。"""
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET password_hash=?, must_change_password=0,
                       failed_attempts=0, locked_until=0, updated_at=? WHERE id=?""",
                (password_hash, now_iso(), int(user_id)),
            )

    def reset_user_password(self, user_id: int, password_hash: str) -> None:
        """管理脚本重置密码：写入哈希，并恢复首登强制改密、解锁登录失败锁定。"""
        with self._lock, self._conn:
            self._conn.execute(
                """UPDATE users SET password_hash=?, must_change_password=1,
                       failed_attempts=0, locked_until=0, updated_at=? WHERE id=?""",
                (password_hash, now_iso(), int(user_id)),
            )


class SessionsMixin(SqliteStore):
    def create_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        csrf_token: str,
        expires_at: float | None,
        created_at: float,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT OR REPLACE INTO sessions(
                       token_hash, user_id, csrf_token, expires_at, created_at)
                   VALUES (?,?,?,?,?)""",
                (token_hash, int(user_id), csrf_token, expires_at, float(created_at)),
            )

    def get_session_with_user(
        self, token_hash: str
    ) -> tuple[SessionRecord, UserRecord] | None:
        """按令牌摘要取会话及其用户（过期判断交给调用方，便于记录过期原因）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE token_hash=?", (token_hash,)
            ).fetchone()
            if row is None:
                return None
            user_row = self._conn.execute(
                "SELECT * FROM users WHERE id=?", (int(row["user_id"]),)
            ).fetchone()
        if user_row is None:
            return None
        session = SessionRecord(
            token_hash=str(row["token_hash"]),
            user_id=int(row["user_id"]),
            csrf_token=str(row["csrf_token"]),
            expires_at=(
                float(row["expires_at"]) if row["expires_at"] is not None else None
            ),
            created_at=float(row["created_at"]),
        )
        return session, _user_from_row(user_row)

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    def delete_user_sessions(self, user_id: int) -> None:
        """吊销某用户全部会话（改密/禁用后调用）。"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM sessions WHERE user_id=?", (int(user_id),))

    def delete_expired_sessions(self, now: float) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (float(now),),
            )
            return int(cur.rowcount or 0)
