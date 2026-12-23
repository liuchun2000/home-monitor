"""用户认证原语：密码哈希、令牌生成/哈希、密码策略。

仅用标准库（hashlib.scrypt + secrets），不引入额外运行时依赖。
密码存储格式：``scrypt$n$r$p$<salt_hex>$<hash_hex>``，参数随哈希一起保存，
将来调参后旧密码仍可校验。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin"
COOKIE_NAME = "camwatch_session"
CSRF_HEADER = "X-CSRF-Token"

PASSWORD_MIN_LEN = 8

# scrypt 参数：约 16MB 内存、单次 ~50ms，适合家用自托管服务的登录频率
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024

# 常见弱口令（小写比较）：首次改密/主动改密都拒绝
_WEAK_PASSWORDS = frozenset({
    "admin", "password", "passw0rd", "12345678", "123456789", "1234567890",
    "88888888", "qwertyuiop", "camwatch", "11111111", "abc12345",
})


@dataclass
class UserRecord:
    """users 表一行的内存视图（不含任何明文密码）。"""

    id: int
    username: str
    password_hash: str
    must_change_password: bool = False
    failed_attempts: int = 0
    locked_until: float = 0.0
    last_login_at: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass
class SessionRecord:
    """sessions 表一行的内存视图（token_hash 为 SHA-256 摘要，非明文令牌）。"""

    token_hash: str
    user_id: int
    csrf_token: str
    expires_at: float | None
    created_at: float


def hash_password(password: str) -> str:
    """生成带随机盐的 scrypt 哈希串；同一密码每次结果不同。"""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验明文密码与哈希串是否匹配；格式损坏一律返回 False，不抛异常。"""
    if not password or not stored:
        return False
    try:
        scheme, n_s, r_s, p_s, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
    except (ValueError, AttributeError):
        return False
    if not expected:
        return False
    try:
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=_SCRYPT_MAXMEM,
        )
    except ValueError:
        return False
    return secrets.compare_digest(derived, expected)


def new_token() -> str:
    """生成 256 bit 熵的 URL 安全随机令牌（会话令牌 / CSRF 令牌共用）。"""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """令牌落库前做 SHA-256 摘要，库文件泄露也无法直接复用会话。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_new_password(username: str, old_password: str, new_password: str) -> str | None:
    """校验新密码强度；合规返回 None，否则返回中文错误文案。"""
    pw = new_password or ""
    if len(pw) < PASSWORD_MIN_LEN:
        return f"新密码至少 {PASSWORD_MIN_LEN} 位"
    if pw != pw.strip():
        return "新密码不能以空白字符开头或结尾"
    if pw.lower() == str(username or "").strip().lower():
        return "新密码不能与用户名相同"
    if pw.lower() in _WEAK_PASSWORDS:
        return "新密码过于简单，请更换更复杂的新密码"
    if old_password and pw == old_password:
        return "新密码不能与原密码相同"
    return None
