"""ONVIF 发现模块 pytest 版单元测试（详见 discovery.py）。

补齐仅脚本风格 tests/test_onvif.py 未进入 pytest 收集的路径，并覆盖解析失败、
鉴权/连接错误、media2 回退、profile 单个失败/去重等边界。
"""
from __future__ import annotations

import base64
import hashlib
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from typing import Any, Callable

import httpx
import pytest

from camwatch import discovery as d


def _services_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Body><tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Service><tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
<tds:XAddr>http://10.0.0.5/onvif/device_service</tds:XAddr></tds:Service>
<tds:Service><tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
<tds:XAddr>http://10.0.0.5/onvif/media_service</tds:XAddr></tds:Service>
<tds:Service><tds:Namespace>http://www.onvif.org/ver20/media/wsdl</tds:Namespace>
<tds:XAddr>http://10.0.0.5/onvif/media2_service</tds:XAddr></tds:Service>
<tds:Service><tds:Namespace>http://www.onvif.org/no-xaddr</tds:Namespace></tds:Service>
</tds:GetServicesResponse></s:Body></s:Envelope>"""


def _info_xml() -> str:
    return """<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>
<tds:GetDeviceInformationResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Manufacturer>Hikvision</tds:Manufacturer><tds:Model>DS-2CD</tds:Model>
<tds:SerialNumber>SN1</tds:SerialNumber><tds:FirmwareVersion>V1</tds:FirmwareVersion>
<tds:HardwareId>HW</tds:HardwareId></tds:GetDeviceInformationResponse></s:Body></s:Envelope>"""


def _profiles_xml(items: list[tuple[str, str]]) -> str:
    body = "".join(
        f'<trt:Profiles token="{token}" fixed="true"><trt:Name>{name}</trt:Name></trt:Profiles>'
        for token, name in items
    )
    return f"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:trt="http://www.onvif.org/ver10/media/wsdl"><s:Body>
<trt:GetProfilesResponse>{body}</trt:GetProfilesResponse></s:Body></s:Envelope>"""


def _uri_xml(url: str) -> str:
    esc = url.replace("&", "&amp;")
    return f"""<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body>
<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>{esc}</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse></s:Body></s:Envelope>"""


_REAL_CLIENT = httpx.Client


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(d.httpx, "Client", lambda **kw: _REAL_CLIENT(transport=transport, trust_env=False))


class _FakeClient:
    """_post_soap 直连测试用：按顺序返回响应或抛异常。"""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def post(self, url: str, **kw: Any) -> Any:
        self.calls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_xml_builders_and_wsse_digest() -> None:
    assert "GetServices" in d.build_get_services_xml()
    assert "GetDeviceInformation" in d.build_get_device_info_xml()
    gsu = d.build_get_stream_uri_xml("tok&1", "ad<min", "p@ss")
    assert "Profile_1" not in gsu and "tok&amp;1" in gsu and "ad&lt;min" in gsu
    assert "RTP-Unicast" in gsu and "RTSP" in gsu

    header = d._ws_security_header("admin", "secret")
    root = ET.fromstring(f'<root xmlns:s="{d.NS_SOAP}">{header}</root>')
    ns = {"w": d.NS_WSSE}
    nonce = base64.b64decode(root.find(".//w:Nonce", ns).text)
    created = next(e.text for e in root.iter() if d._local(e.tag) == "Created")
    digest = root.find(".//w:Password", ns).text
    expected = base64.b64encode(hashlib.sha1(nonce + created.encode() + b"secret").digest()).decode()
    assert digest == expected
    assert d._xml_escape("a&b<c>\"d'") == "a&amp;b&lt;c&gt;&quot;d&apos;"
    assert d._local("{ns}Tag") == "Tag" and d._local("Plain") == "Plain"


def test_parsers_valid_and_invalid() -> None:
    services = d._parse_services(_services_xml())
    assert len(services) == 4
    assert any(s.namespace == d.NS_TDS and s.xaddr.endswith("device_service") for s in services)
    assert d._parse_services("<not xml") == []
    assert d._parse_services("<a><Service><XAddr>x</XAddr></Service></a>") == []

    info = d._parse_device_info(_info_xml())
    assert info == {
        "manufacturer": "Hikvision", "model": "DS-2CD", "serial_number": "SN1",
        "firmware_version": "V1", "hardware_id": "HW",
    }
    assert d._parse_device_info("<broken") == {
        "manufacturer": "", "model": "", "serial_number": "", "firmware_version": "", "hardware_id": "",
    }

    profiles = d._parse_profiles(_profiles_xml([("p1", "main"), ("p2", "sub")]))
    assert profiles == [("p1", "main"), ("p2", "sub")]
    assert d._parse_profiles("<bad") == []
    assert d._parse_profiles('<x><Profiles token=""><Name>n</Name></Profiles></x>') == []
    assert d._parse_profiles('<x><Profiles token="only-token"/></x>') == [("only-token", "")]

    assert d._parse_stream_uri(_uri_xml("rtsp://1.2.3.4/a?x=1&y=2")) == "rtsp://1.2.3.4/a?x=1&y=2"
    assert d._parse_stream_uri("<bad") == ""
    assert d._parse_stream_uri("<x/>") == ""


def test_is_auth_error_and_media_fallback() -> None:
    assert d._is_auth_error(401, "") is True
    assert d._is_auth_error(403, "") is True
    for text in (
        "Not Authorized", "AUTHENTICATION failed", "invalid UsernameToken",
        "<env:Subcode><env:Value>ter:NotAuthorized</env:Value></env:Subcode>",
        "Invalid Username or Password", "Access Denied",
    ):
        assert d._is_auth_error(500, text) is True, text
    # SOAP 1.2 的业务 Fault 同样带 env:Sender 与 Fault，不能当作鉴权失败
    for text in (
        "<s:Sender><s:Fault/>", "internal server error",
        "<env:Fault><env:Code><env:Value>env:Sender</env:Value></env:Code>"
        "<env:Reason><env:Text>Invalid profile token</env:Text></env:Reason></env:Fault>",
    ):
        assert d._is_auth_error(200, text) is False, text
    assert d._media_fallback("") == ""
    assert d._media_fallback("http://h/onvif/device_service") == "http://h/onvif/media_service"


def test_dataclass_to_dicts() -> None:
    dev = d.OnvifDevice(
        ip="10.0.0.5", port=80, media_xaddr="http://m", media2_xaddr="http://m2",
        services=[d.OnvifService(namespace=d.NS_TRT, xaddr="http://m")],
        manufacturer="Hik", model="M", serial_number="S", firmware_version="F",
        hardware_id="HW", suggested_name="M (10.0.0.5)",
    )
    data = dev.to_dict()
    assert data["ip"] == "10.0.0.5" and data["port"] == 80
    assert data["services"] == [{"namespace": d.NS_TRT, "xaddr": "http://m"}]
    assert data["suggested_name"] == "M (10.0.0.5)"
    assert d.StreamUri("p1", "main", "rtsp://x").to_dict() == {
        "profile_token": "p1", "profile_name": "main", "rtsp_url": "rtsp://x",
    }
    res = d.DiscoverResult(devices=[dev], scanned=3, elapsed_s=0.126)
    rd = res.to_dict()
    assert rd["scanned"] == 3 and rd["elapsed_s"] == 0.13 and len(rd["devices"]) == 1


def test_post_soap_success_and_exception() -> None:
    ok_client = _FakeClient([SimpleNamespace(status_code=200, text="ok")])
    assert d._post_soap(ok_client, "http://x", "<xml/>", 1.0) == (200, "ok")  # type: ignore[arg-type]
    bad_client = _FakeClient([httpx.ConnectError("refused")])
    status, text = d._post_soap(bad_client, "http://x", "<xml/>", 1.0)  # type: ignore[arg-type]
    assert status == 0 and "refused" in text


def test_probe_host_paths() -> None:
    services = _services_xml()
    info = _info_xml()

    # 正常：服务列表 + device info
    c1 = _FakeClient([
        SimpleNamespace(status_code=200, text=services),
        SimpleNamespace(status_code=200, text=info),
    ])
    dev = d._probe_host(c1, "10.0.0.5", 80, 1.0, True)  # type: ignore[arg-type]
    assert dev is not None
    assert dev.model == "DS-2CD" and dev.media_xaddr.endswith("media_service")
    assert dev.media2_xaddr.endswith("media2_service") and dev.device_xaddr.endswith("device_service")
    assert dev.suggested_name == "DS-2CD (10.0.0.5)"
    assert len(c1.calls) == 2

    # probe_device_info=False 少请求一次
    c2 = _FakeClient([SimpleNamespace(status_code=200, text=services)])
    dev2 = d._probe_host(c2, "10.0.0.5", 80, 1.0, False)  # type: ignore[arg-type]
    assert dev2 is not None and len(c2.calls) == 1 and dev2.manufacturer == ""

    # 连接失败 / 无服务 / 无 device 服务 → None
    c3 = _FakeClient([httpx.ConnectError("refused")])
    assert d._probe_host(c3, "10.0.0.9", 80, 1.0, True) is None  # type: ignore[arg-type]
    c4 = _FakeClient([SimpleNamespace(status_code=200, text="<x/>")])
    assert d._probe_host(c4, "10.0.0.9", 80, 1.0, True) is None  # type: ignore[arg-type]
    c5 = _FakeClient([SimpleNamespace(status_code=200, text=(
        '<x><Service><Namespace>http://www.onvif.org/ver10/media/wsdl</Namespace>'
        "<XAddr>http://m</XAddr></Service></x>"
    ))])
    assert d._probe_host(c5, "10.0.0.9", 80, 1.0, True) is None  # type: ignore[arg-type]


def test_discover_with_mock_transport_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "10.0.0.5":
            if "GetDeviceInformation" in request.content.decode():
                return httpx.Response(200, text=_info_xml())
            return httpx.Response(200, text=_services_xml())
        return httpx.Response(404, text="not found")

    _patch_transport(monkeypatch, handler)
    res = d.discover("10.0.0.4/30", timeout_s=0.2, concurrency=4)
    assert res.scanned == 2 and len(res.devices) == 1
    assert res.devices[0].ip == "10.0.0.5" and res.devices[0].model == "DS-2CD"

    with pytest.raises(ValueError, match="超过上限"):
        d.discover("10.0.0.0/24", max_hosts=10)

    # 探测函数抛异常的单个目标被吞掉，不导致整体失败
    def _boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("worker crashed")

    monkeypatch.setattr(d, "_probe_host", _boom)
    res2 = d.discover("10.0.0.4/30", timeout_s=0.1, concurrency=2)
    assert res2.devices == [] and res2.scanned == 2


def test_get_stream_uris_edge_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    device = {"media_xaddr": "http://10.0.0.5/onvif/media_service", "media2_xaddr": "", "device_xaddr": ""}

    with pytest.raises(ValueError, match="用户名和密码不能为空"):
        d.get_stream_uris(device, "", "")
    with pytest.raises(ValueError, match="缺少 ONVIF 服务地址"):
        d.get_stream_uris({}, "u", "p")

    # 连接失败
    def conn_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    _patch_transport(monkeypatch, conn_fail)
    with pytest.raises(RuntimeError, match="连接 ONVIF media 服务失败"):
        d.get_stream_uris(device, "u", "p")

    # 鉴权失败
    _patch_transport(monkeypatch, lambda req: httpx.Response(401, text="Unauthorized"))
    with pytest.raises(PermissionError, match="鉴权失败"):
        d.get_stream_uris(device, "u", "p")

    # 无 profile 且无 media2 → 报错
    _patch_transport(monkeypatch, lambda req: httpx.Response(200, text=_profiles_xml([])))
    with pytest.raises(RuntimeError, match="未从设备读到任何 Profile"):
        d.get_stream_uris(device, "u", "p")

    # media 无 profile，回退 media2 拿到 profile；随后一个 profile 失败、一个返回空 URI、其余去重成功
    device_fb = {
        "media_xaddr": "http://10.0.0.5/onvif/media_service",
        "media2_xaddr": "http://10.0.0.5/onvif/media2_service",
        "device_xaddr": "",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = request.content.decode()
        if "GetProfiles" in body:
            if "media2_service" in url:
                return httpx.Response(200, text=_profiles_xml([("p1", "main"), ("p2", "sub"), ("p3", "third")]))
            return httpx.Response(200, text=_profiles_xml([]))
        if "GetStreamUri" in body:
            if "p1" in body:
                return httpx.Response(500, text="error")
            if "p2" in body:
                return httpx.Response(200, text=_uri_xml("rtsp://10.0.0.5/live"))
            if "p3" in body:
                return httpx.Response(200, text=_uri_xml("rtsp://10.0.0.5/live"))  # 与 p2 相同 → 去重
        return httpx.Response(200, text="<x/>")

    _patch_transport(monkeypatch, handler)
    streams = d.get_stream_uris(device_fb, "u", "p")
    assert len(streams) == 1 and streams[0].profile_token == "p2"
    assert "u:p@" in streams[0].rtsp_url

    # profile 都在但没有任何可用 URI → 报错
    def handler_no_uri(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "GetProfiles" in body:
            return httpx.Response(200, text=_profiles_xml([("p1", "main")]))
        return httpx.Response(200, text="<x/>")

    _patch_transport(monkeypatch, handler_no_uri)
    with pytest.raises(RuntimeError, match="未返回可用的 RTSP 地址"):
        d.get_stream_uris(device, "u", "p")

    # 只有 device_xaddr：回退 media_service 地址
    seen: list[str] = []

    def handler_device_only(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        body = request.content.decode()
        if "GetProfiles" in body:
            return httpx.Response(200, text=_profiles_xml([("p1", "main")]))
        return httpx.Response(200, text=_uri_xml("rtsp://10.0.0.5/stream"))

    _patch_transport(monkeypatch, handler_device_only)
    out = d.get_stream_uris({"device_xaddr": "http://10.0.0.5/onvif/device_service"}, "u", "p")
    assert out and seen[0].endswith("/onvif/media_service")


def test_targets_and_inject_credentials_edges() -> None:
    targets, user, pwd = d.onvif_targets_from_pull_url("rtsp://u:p%40ss@[fe80::1]:554/live")
    assert targets == ["http://[fe80::1]/onvif/device_service"] and user == "u" and pwd == "p@ss"
    with pytest.raises(ValueError, match="拉流地址格式无效"):
        d.onvif_targets_from_pull_url("rtsp://u:p@[bad/live")
    with pytest.raises(ValueError, match="不是 RTSP 地址"):
        d.onvif_targets_from_pull_url("http://u:p@1.2.3.4/x")

    # 畸形 URL / 缺用户名 原样返回
    assert d.inject_credentials("rtsp://[bad", "u", "p") == "rtsp://[bad"
    assert d.inject_credentials("rtsp://1.2.3.4/x", "", "p") == "rtsp://1.2.3.4/x"
    assert d.inject_credentials("rtsps://1.2.3.4/x", "u", "p") == "rtsps://u:p@1.2.3.4/x"


def test_get_device_info_edge_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "http://10.0.0.5/onvif/device_service"
    with pytest.raises(ValueError, match="缺少 ONVIF device 服务地址"):
        d.get_device_info("", "u", "p")
    with pytest.raises(ValueError, match="用户名和密码不能为空"):
        d.get_device_info(url, "u", "")

    def conn_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    _patch_transport(monkeypatch, conn_fail)
    with pytest.raises(RuntimeError, match="连接 ONVIF device 服务失败"):
        d.get_device_info(url, "u", "p")

    _patch_transport(monkeypatch, lambda req: httpx.Response(200, text="<x/>"))
    with pytest.raises(RuntimeError, match="未返回有效的 GetDeviceInformation"):
        d.get_device_info(url, "u", "p")

    _patch_transport(monkeypatch, lambda req: httpx.Response(200, text=_info_xml()))
    info = d.get_device_info(url, "u", "p")
    assert info["manufacturer"] == "Hikvision"
