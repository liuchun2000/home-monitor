"""ONVIF 摄像头发现（只做"问路"，不传视频）。

职责分两段，对应摄像头管理页的两步交互：
  1) discover()      —— 匿名扫网段，找出支持 ONVIF 的设备（GetServices / GetDeviceInformation）。
                        这一步不需要用户名密码，任何设备都能问出"我是谁、我的服务在哪"。
  2) get_stream_uris() —— 用户选中设备、填了用户名密码后，用 WS-Security 鉴权调用
                        GetProfiles + GetStreamUri，把该设备的 RTSP 流地址问出来，
                        供前端自动填充 pull_url。

设计约束：
  - 不引入新依赖：HTTP 用已有 httpx，CIDR 用标准库 ipaddress，XML 用 ElementTree，
    WS-Security 的 PasswordDigest 用 hashlib/base64/secrets 标准库即可。
  - 凭据只在 get_stream_uris() 的入参里出现，不写日志、不落库、不进返回结果。
  - trust_env=False：扫描内网时必须绕过环境里的 HTTP(S)_PROXY，否则请求会被代理劫持。
  - 限制网段规模（max_hosts），避免误填大网段打爆网络。

协议要点（ONVIF Core / Media WSDL）：
  - 匿名 GetServices 返回每个服务的命名空间与 XAddr；media (ver10) 的 XAddr 用来拿流。
  - WS-Security UsernameToken：Digest = Base64(SHA1(nonce_bytes + created + password))，
    nonce 用"解码后的原始字节"参与运算，created 是 UTC 时间戳，这是 ONVIF 的标准算法。
  - GetProfiles 拿 profile token，GetStreamUri(RTP-Unicast/RTSP) 拿对应码流的 RTSP URL。
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import secrets
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

# 命名空间常量
NS_SOAP = "http://www.w3.org/2003/05/soap-envelope"
NS_TDS = "http://www.onvif.org/ver10/device/wsdl"       # device management (ver10)
NS_TRT = "http://www.onvif.org/ver10/media/wsdl"        # media (ver10)
NS_TRT2 = "http://www.onvif.org/ver20/media/wsdl"       # media2 (ver20)
NS_TT = "http://www.onvif.org/ver10/schema"             # ONVIF schema types
NS_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
NS_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
PASSWORD_DIGEST_TYPE = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
)
NONCE_BASE64_TYPE = (
    "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"
)

# ONVIF 设备默认 HTTP 端口；绝大多数设备是 80。可由配置/API 覆盖。
DEFAULT_PORTS = (80,)
# 单网段最多扫描的地址数（/20 = 4096）；防止误填 10.0.0.0/8 之类把网络打爆。
DEFAULT_MAX_HOSTS = 4096


# --------------------------------------------------------------------------- 数据结构
@dataclass
class OnvifService:
    namespace: str
    xaddr: str


@dataclass
class OnvifDevice:
    ip: str
    port: int
    device_xaddr: str = ""            # device service 地址（鉴权请求打到这）
    media_xaddr: str = ""             # media ver10 服务地址（GetProfiles/GetStreamUri）
    media2_xaddr: str = ""            # media2 ver20 服务地址（备用）
    services: list[OnvifService] = field(default_factory=list)
    manufacturer: str = ""
    model: str = ""
    serial_number: str = ""
    firmware_version: str = ""
    hardware_id: str = ""
    suggested_name: str = ""          # 给前端的默认名称建议

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ip": self.ip,
            "port": self.port,
            "device_xaddr": self.device_xaddr,
            "media_xaddr": self.media_xaddr,
            "media2_xaddr": self.media2_xaddr,
            "services": [{"namespace": s.namespace, "xaddr": s.xaddr} for s in self.services],
            "manufacturer": self.manufacturer,
            "model": self.model,
            "serial_number": self.serial_number,
            "firmware_version": self.firmware_version,
            "hardware_id": self.hardware_id,
            "suggested_name": self.suggested_name,
        }


@dataclass
class StreamUri:
    profile_token: str
    profile_name: str
    rtsp_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_token": self.profile_token,
            "profile_name": self.profile_name,
            "rtsp_url": self.rtsp_url,
        }


@dataclass
class DiscoverResult:
    devices: list[OnvifDevice]
    scanned: int
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "devices": [d.to_dict() for d in self.devices],
            "scanned": self.scanned,
            "elapsed_s": round(self.elapsed_s, 2),
        }


# --------------------------------------------------------------------------- helpers
def _local(tag: str) -> str:
    """取 XML 标签的本地名（去掉 {namespace} 前缀），兼容各厂商不同的命名空间前缀。"""
    return tag.split("}", 1)[1] if "}" in tag else tag


def iter_hosts(network: str) -> list[str]:
    """把 CIDR（或单个 IP）展开成主机地址列表。

    单 IP（无斜杠）按 /32 处理。用 strict=False 容忍 192.168.50.1/24 这类主机位非零写法。
    """
    net = ipaddress.ip_network(network.strip(), strict=False)
    return [str(h) for h in net.hosts()]


def build_get_services_xml() -> str:
    """匿名 GetServices 请求体（已在大华设备上实测可匿名返回）。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{NS_SOAP}">'
        "<s:Body>"
        f'<tds:GetServices xmlns:tds="{NS_TDS}">'
        "<tds:IncludeCapability>false</tds:IncludeCapability>"
        "</tds:GetServices>"
        "</s:Body></s:Envelope>"
    )


def build_get_device_info_xml() -> str:
    """匿名 GetDeviceInformation 请求体，拿厂商/型号/序列号。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{NS_SOAP}">'
        "<s:Body>"
        f'<tds:GetDeviceInformation xmlns:tds="{NS_TDS}"/>'
        "</s:Body></s:Envelope>"
    )


def _ws_security_header(username: str, password: str) -> str:
    """构造 WS-Security UsernameToken（PasswordDigest 算法）。

    Digest = Base64( SHA1( nonce原始字节 + created字符串 + password字符串 ) )
    nonce 用随机 16 字节，created 用 UTC 的 ISO8601（秒精度，带 Z）。
    """
    nonce_bytes = secrets.token_bytes(16)
    nonce_b64 = base64.b64encode(nonce_bytes).decode("ascii")
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest_input = nonce_bytes + created.encode("utf-8") + password.encode("utf-8")
    digest = base64.b64encode(hashlib.sha1(digest_input).digest()).decode("ascii")
    return (
        f'<s:Header><Security s:mustUnderstand="1" xmlns="{NS_WSSE}">'
        "<UsernameToken>"
        f"<Username>{_xml_escape(username)}</Username>"
        f'<Password Type="{PASSWORD_DIGEST_TYPE}">{digest}</Password>'
        f'<Nonce EncodingType="{NONCE_BASE64_TYPE}">{nonce_b64}</Nonce>'
        f'<Created xmlns="{NS_WSU}">{created}</Created>'
        "</UsernameToken>"
        "</Security></s:Header>"
    )


def _soap_envelope(body: str, header: str = "") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{NS_SOAP}">{header}<s:Body>{body}</s:Body></s:Envelope>'
    )


def _xml_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def build_get_profiles_xml(username: str, password: str) -> str:
    body = f'<trt:GetProfiles xmlns:trt="{NS_TRT}"/>'
    return _soap_envelope(body, _ws_security_header(username, password))


def build_get_stream_uri_xml(profile_token: str, username: str, password: str) -> str:
    """GetStreamUri：RTP-Unicast + RTSP 传输，拿指定 profile 的 RTSP 地址。"""
    body = (
        f'<trt:GetStreamUri xmlns:trt="{NS_TRT}">'
        "<trt:StreamSetup>"
        f'<tt:Stream xmlns:tt="{NS_TT}">RTP-Unicast</tt:Stream>'
        f'<tt:Transport xmlns:tt="{NS_TT}"><tt:Protocol>RTSP</tt:Protocol></tt:Transport>'
        "</trt:StreamSetup>"
        f"<trt:ProfileToken>{_xml_escape(profile_token)}</trt:ProfileToken>"
        "</trt:GetStreamUri>"
    )
    return _soap_envelope(body, _ws_security_header(username, password))


def _post_soap(
    client: httpx.Client, url: str, xml: str, timeout: float
) -> tuple[int, str]:
    """发一条 SOAP POST，返回 (http_status, response_text)。网络异常返回 (0, 原因)。"""
    try:
        resp = client.post(
            url,
            content=xml.encode("utf-8"),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            timeout=timeout,
        )
        return resp.status_code, resp.text
    except Exception as exc:  # noqa: BLE001 - 扫描阶段单个目标失败必须被吞掉
        return 0, str(exc)


def _parse_services(text: str) -> list[OnvifService]:
    """从 GetServicesResponse 解析服务列表。失败返回空列表。"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    services: list[OnvifService] = []
    for elem in root.iter():
        if _local(elem.tag) == "Service":
            ns = xaddr = ""
            for child in elem:
                name = _local(child.tag)
                if name == "Namespace":
                    ns = (child.text or "").strip()
                elif name == "XAddr":
                    xaddr = (child.text or "").strip()
            if ns:
                services.append(OnvifService(namespace=ns, xaddr=xaddr))
    return services


def _parse_device_info(text: str) -> dict[str, str]:
    """从 GetDeviceInformationResponse 解析设备信息。"""
    keys = {
        "Manufacturer": "manufacturer",
        "Model": "model",
        "SerialNumber": "serial_number",
        "FirmwareVersion": "firmware_version",
        "HardwareId": "hardware_id",
    }
    out: dict[str, str] = {v: "" for v in keys.values()}
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return out
    for elem in root.iter():
        key = keys.get(_local(elem.tag))
        if key:
            out[key] = (elem.text or "").strip()
    return out


def _parse_profiles(text: str) -> list[tuple[str, str]]:
    """从 GetProfilesResponse 解析 [(token, name), ...]。"""
    profiles: list[tuple[str, str]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return profiles
    for elem in root.iter():
        if _local(elem.tag) != "Profiles":
            continue
        token = elem.attrib.get("token", "")
        name = ""
        for child in elem:
            if _local(child.tag) == "Name":
                name = (child.text or "").strip()
                break
        if token:
            profiles.append((token, name))
    return profiles


def _parse_stream_uri(text: str) -> str:
    """从 GetStreamUriResponse 解析 MediaUri/Uri。"""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ""
    for elem in root.iter():
        if _local(elem.tag) == "Uri":
            return (elem.text or "").strip()
    return ""


def _is_auth_error(status: int, text: str) -> bool:
    """判断 ONVIF 响应是否确属鉴权/授权失败，用于给用户明确提示。

    SOAP 1.2 的业务 Fault 也以 HTTP 200 返回并带 `env:Sender` 与 `<env:Fault>`，
    因此仅认 HTTP 401/403 或 Fault 子码/原因中明确的鉴权类关键词，避免掩盖真实错误。
    """
    if status in (401, 403):
        return True
    low = text.lower()
    return any(
        token in low
        for token in (
            "not authorized",
            "notauthorized",
            "unauthorized",
            "authentication failed",
            "authentication error",
            "invalid username",
            "invalid password",
            "usernametoken",
            "access denied",
        )
    )


# --------------------------------------------------------------------------- 发现
def discover(
    network: str,
    *,
    ports: Iterable[int] = DEFAULT_PORTS,
    timeout_s: float = 1.5,
    concurrency: int = 32,
    max_hosts: int = DEFAULT_MAX_HOSTS,
    probe_device_info: bool = True,
) -> DiscoverResult:
    """匿名扫描网段内的 ONVIF 设备。

    对每个 (host, port) 发 GetServices；返回有效 GetServicesResponse 即认定为 ONVIF 设备，
    再从响应里提取 media 服务地址，并（可选）匿名拿设备信息。按 IP:port 去重。
    """
    started = time.monotonic()
    hosts = iter_hosts(network)
    if len(hosts) > max_hosts:
        raise ValueError(
            f"网段 {network} 含 {len(hosts)} 个地址，超过上限 {max_hosts}；请缩小网段"
        )
    targets = [(ip, p) for ip in hosts for p in ports]
    scanned = 0
    found: dict[str, OnvifDevice] = {}

    # 用一个共享 client（连接池），trust_env=False 绕过代理；所有线程复用。
    limits = httpx.Limits(max_connections=max(1, concurrency), max_keepalive_connections=concurrency)
    with httpx.Client(trust_env=False, limits=limits) as client:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures = {
                pool.submit(_probe_host, client, ip, port, timeout_s, probe_device_info): (ip, port)
                for ip, port in targets
            }
            for fut in as_completed(futures):
                scanned += 1
                try:
                    device = fut.result()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("ONVIF 探测异常 %s: %s", futures[fut], exc)
                    continue
                if device is not None:
                    found[device.address] = device

    devices = sorted(found.values(), key=lambda d: ipaddress.ip_address(d.ip))
    return DiscoverResult(devices=devices, scanned=scanned, elapsed_s=time.monotonic() - started)


def _probe_host(
    client: httpx.Client, ip: str, port: int, timeout: float, probe_device_info: bool
) -> OnvifDevice | None:
    """探测单个 (ip, port)。不是 ONVIF 设备返回 None。"""
    base = f"http://{ip}:{port}/onvif/device_service"
    status, text = _post_soap(client, base, build_get_services_xml(), timeout)
    if status <= 0:
        return None
    services = _parse_services(text)
    if not services:
        return None
    # 认定是 ONVIF 设备：至少要有 device 服务。
    if not any(NS_TDS in s.namespace for s in services):
        return None

    device = OnvifDevice(ip=ip, port=port, services=services, device_xaddr=base)
    for s in services:
        if s.namespace.rstrip("/") == NS_TRT and not device.media_xaddr:
            device.media_xaddr = s.xaddr
        elif s.namespace.rstrip("/") == NS_TRT2 and not device.media2_xaddr:
            device.media2_xaddr = s.xaddr
        elif NS_TDS in s.namespace and s.xaddr and not device.device_xaddr:
            device.device_xaddr = s.xaddr

    if probe_device_info:
        st, info_text = _post_soap(client, device.device_xaddr, build_get_device_info_xml(), timeout)
        if st > 0:
            info = _parse_device_info(info_text)
            for k, v in info.items():
                setattr(device, k, v)
    label = device.model or device.manufacturer or "ONVIF"
    device.suggested_name = f"{label} ({ip})"
    return device


def get_stream_uris(
    device: dict[str, Any],
    username: str,
    password: str,
    *,
    timeout_s: float = 5.0,
) -> list[StreamUri]:
    """用用户名密码鉴权，拿到设备的所有 RTSP 流地址。

    device 是发现结果里某一个设备的 to_dict()（前端原样回传）。
    凭据只用于本函数的请求头，不会出现在返回结果里。
    """
    media_xaddr = device.get("media_xaddr") or ""
    media2_xaddr = device.get("media2_xaddr") or ""
    device_xaddr = device.get("device_xaddr") or ""
    if not username or not password:
        raise ValueError("用户名和密码不能为空")
    if not media_xaddr and not media2_xaddr and not device_xaddr:
        raise ValueError("设备缺少 ONVIF 服务地址，无法获取流地址")

    # 优先 media ver10；没有则用 media2；再不行退回 device 地址（个别固件把 media 挂在同一路径）。
    target = media_xaddr or media2_xaddr or _media_fallback(device_xaddr)
    with httpx.Client(trust_env=False) as client:
        st, text = _post_soap(
            client, target, build_get_profiles_xml(username, password), timeout_s
        )
        if st <= 0:
            raise RuntimeError(f"连接 ONVIF media 服务失败: {text}")
        if _is_auth_error(st, text):
            raise PermissionError("ONVIF 鉴权失败：用户名或密码错误（或该用户无 ONVIF 权限）")
        profiles = _parse_profiles(text)
        if not profiles:
            # media 服务没 profile，尝试 media2 地址
            if media2_xaddr and media2_xaddr != target:
                st, text = _post_soap(
                    client, media2_xaddr, build_get_profiles_xml(username, password), timeout_s
                )
                profiles = _parse_profiles(text) if st > 0 else []
            if not profiles:
                raise RuntimeError("未从设备读到任何 Profile（该设备可能未配置码流）")

        streams: list[StreamUri] = []
        seen: set[str] = set()
        for token, name in profiles:
            st, uri_text = _post_soap(
                client, target, build_get_stream_uri_xml(token, username, password), timeout_s
            )
            if st <= 0 or _is_auth_error(st, uri_text):
                continue  # 单个 profile 失败不影响其它
            raw = _parse_stream_uri(uri_text)
            if raw:
                # 注入用户凭据：设备返回的流地址多半不带 user/pass，直接拉会失败。
                url = inject_credentials(raw, username, password)
                if url not in seen:
                    seen.add(url)
                    streams.append(StreamUri(profile_token=token, profile_name=name, rtsp_url=url))
    if not streams:
        raise RuntimeError("鉴权成功，但设备未返回可用的 RTSP 地址")
    return streams


def onvif_targets_from_pull_url(pull_url: str) -> tuple[list[str], str, str]:
    """从已添加摄像头的 pull_url 推导 ONVIF device 地址候选与鉴权凭据。

    例：rtsp://admin:pwd@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0 →
    (["http://192.168.50.154/onvif/device_service"], "admin", "pwd")。

    默认优先 80 端口（ONVIF 设备服务常规端口，与大华/海康一致）；若 RTSP 端口
    既不是 80 也不是 554，再把它作为备用候选。缺用户名密码时抛 ValueError。
    """
    try:
        parts = urlsplit((pull_url or "").strip())
    except Exception as exc:  # noqa: BLE001
        raise ValueError("拉流地址格式无效") from exc
    if parts.scheme not in ("rtsp", "rtsps") or not parts.hostname:
        raise ValueError("该摄像头不是 RTSP 地址，无法通过 ONVIF 获取设备信息")
    username = unquote(parts.username or "")
    password = unquote(parts.password or "")
    if not username or not password:
        raise ValueError("拉流地址中未包含 ONVIF 用户名/密码，无法鉴权获取设备信息")
    host = parts.hostname
    if ":" in host:  # IPv6
        host = f"[{host}]"
    targets = [f"http://{host}/onvif/device_service"]
    if parts.port and parts.port not in (80, 554):
        alt = f"http://{host}:{parts.port}/onvif/device_service"
        if alt not in targets:
            targets.append(alt)
    return targets, username, password


def get_device_info(
    xaddr: str, username: str, password: str, *, timeout_s: float = 5.0
) -> dict[str, str]:
    """带 WS-Security 鉴权调用 GetDeviceInformation，返回厂商/型号/序列号等。

    与 discover() 的匿名探测分开：多数厂商对 GetDeviceInformation 强制鉴权，
    匿名调用只会得到 401。凭据只用于本次请求，不写日志、不落库。
    """
    if not xaddr:
        raise ValueError("缺少 ONVIF device 服务地址")
    if not username or not password:
        raise ValueError("ONVIF 用户名和密码不能为空")
    body = f'<tds:GetDeviceInformation xmlns:tds="{NS_TDS}"/>'
    xml = _soap_envelope(body, _ws_security_header(username, password))
    with httpx.Client(trust_env=False) as client:
        st, text = _post_soap(client, xaddr, xml, timeout_s)
        if st <= 0:
            raise RuntimeError(f"连接 ONVIF device 服务失败: {text}")
        if _is_auth_error(st, text):
            raise PermissionError("ONVIF 鉴权失败：用户名或密码错误（或该用户无 ONVIF 权限）")
        info = _parse_device_info(text)
        if not any(info.values()):
            raise RuntimeError("设备未返回有效的 GetDeviceInformation 内容")
    return info


def fetch_device_info_for_camera(
    camera: Any, *, timeout_s: float = 2.0
) -> tuple[dict[str, str], str] | None:
    """用摄像头拉流凭据带鉴权获取 ONVIF 设备信息，返回 (raw, xaddr)；失败返回 None。

    供新增摄像头后台入库与打开实时监控时的按需探测共用，凭据只用于本次请求。
    """
    try:
        targets, username, password = onvif_targets_from_pull_url(
            getattr(camera, "pull_url", "")
        )
    except ValueError:
        return None
    for xaddr in targets:
        try:
            raw = get_device_info(xaddr, username, password, timeout_s=timeout_s)
        except Exception:  # noqa: BLE001 - 不可达或无 ONVIF 权限时静默跳过
            continue
        if any(raw.values()):
            return raw, xaddr
    return None


def _media_fallback(device_xaddr: str) -> str:
    """没有显式 media 地址时，把 device_service 路径替换成 media_service 作为兜底。"""
    if not device_xaddr:
        return ""
    return device_xaddr.replace("device_service", "media_service")


def inject_credentials(url: str, username: str, password: str) -> str:
    """把用户名:密码嵌入 RTSP URL 的 authority 部分，确保下游能直接拉流。

    ONVIF 的 GetStreamUri 很多设备返回不带凭据的地址（rtsp://ip:554/path），
    直接拿来拉流会失败；这里统一注入 rtsp://user:pass@ip:554/path。

    - URL 里若已有凭据，先剥掉再换成用户填的（避免设备返回占位符 user:password）。
    - 用户名/密码里的特殊字符（@ : / # 等）做 percent-encoding，防止解析错乱。
    - 非 rtsp/rtsps 或解析失败时原样返回，不做破坏性改写。
    """
    if not url or not username:
        return url
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("rtsp", "rtsps") or not parts.hostname:
            return url
        # 剥离可能存在的旧凭据（含占位符）
        host = parts.hostname
        if ":" in host:  # IPv6 需要方括号包裹
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
        userinfo = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        netloc = f"{userinfo}{host}{port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:  # noqa: BLE001 - URL 畸形时原样返回，不能让发现流程崩掉
        return url
