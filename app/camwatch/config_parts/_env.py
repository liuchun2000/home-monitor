"""配置域公共设施：环境变量统一读取、.env 解析、本机网段探测。"""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path


def _env_str(key: str, default: str) -> str:
    """统一环境变量读取（字符串）：语义等同 os.getenv(key, default)。"""
    return os.getenv(key, default)


def _env_int(key: str, default: int) -> int:
    """统一环境变量读取（整数）：语义等同 int(os.getenv(key, str(default)))。"""
    return int(os.getenv(key, str(default)))


def _env_float(key: str, default: float) -> float:
    """统一环境变量读取（浮点）：语义等同 float(os.getenv(key, str(default)))。"""
    return float(os.getenv(key, str(default)))


def _env_bool(key: str, default: bool = False) -> bool:
    """统一环境变量读取（0/1 布尔）：语义等同 os.getenv(key, "1" if default else "0") == "1"。"""
    return os.getenv(key, "1" if default else "0") == "1"


def _load_dotenv(path: str | os.PathLike[str]) -> None:
    """极简 .env 解析：仅覆盖尚未设置的环境变量。"""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def detect_local_network(prefix: int = 24) -> str:
    """探测本机默认出口 IP，返回其所在网段 CIDR（默认 /24）。

    用 UDP connect（不会真正发包）让内核按默认路由选出出口网卡的 IP，
    这样多网卡时拿到的是通常连着摄像头的那块网卡地址，而不是 127.0.0.1。
    探测失败返回空串，调用方再回退到手工填写。
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except Exception:  # noqa: BLE001 - 探测失败不应阻断应用启动
        return ""
    if not ip or ip.startswith("127."):
        return ""
    try:
        return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
    except ValueError:
        return ""
