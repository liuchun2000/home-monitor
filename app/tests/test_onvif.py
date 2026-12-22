"""ONVIF 发现自测：CIDR 展开、SOAP 构造、响应解析、WS-Security、鉴权失败、discover 并发去重。

运行：
    cd app && python tests/test_onvif.py
说明：全部用假 SOAP 响应 + httpx MockTransport，不需要真实摄像头、不需要网络。
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402

from camwatch import config as d_config  # noqa: E402
from camwatch import discovery as d  # noqa: E402

passed: list[str] = []


def ok(cond: bool, msg: str) -> None:
    assert cond, msg
    passed.append(msg)


def fake_get_services_response() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Body><tds:GetServicesResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Service>
  <tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
  <tds:XAddr>http://192.168.50.154/onvif/device_service</tds:XAddr>
</tds:Service>
<tds:Service>
  <tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
  <tds:XAddr>http://192.168.50.154/onvif/media_service</tds:XAddr>
</tds:Service>
<tds:Service>
  <tds:Namespace>http://www.onvif.org/ver20/media/wsdl</tds:Namespace>
  <tds:XAddr>http://192.168.50.154/onvif/media2_service</tds:XAddr>
</tds:Service>
</tds:GetServicesResponse></s:Body></s:Envelope>"""


def fake_device_info_response() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Body><tds:GetDeviceInformationResponse xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
<tds:Manufacturer>Dahua</tds:Manufacturer>
<tds:Model>IPC-HFW1234T</tds:Model>
<tds:SerialNumber>DS2A1B2C3D</tds:SerialNumber>
<tds:FirmwareVersion>V2.620.00</tds:FirmwareVersion>
<tds:HardwareId>HW-01</tds:HardwareId>
</tds:GetDeviceInformationResponse></s:Body></s:Envelope>"""


def fake_profiles_response() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">
<s:Body><trt:GetProfilesResponse xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
<trt:Profiles token="Profile_1" fixed="true"><trt:Name>mainStream</trt:Name></trt:Profiles>
<trt:Profiles token="Profile_2" fixed="true"><trt:Name>subStream</trt:Name></trt:Profiles>
</trt:GetProfilesResponse></s:Body></s:Envelope>"""


def fake_stream_uri_response(url: str) -> str:
    # 真实设备在 XML 里会把 & 转义成 &amp;，ElementTree 解析时自动解码回 &
    escaped = url.replace("&", "&amp;")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:tt="http://www.onvif.org/ver10/schema">
<s:Body><trt:GetStreamUriResponse xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
<trt:MediaUri>
  <tt:Uri>{escaped}</tt:Uri>
  <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
</trt:MediaUri>
</trt:GetStreamUriResponse></s:Body></s:Envelope>"""


def main() -> None:
    # --- CIDR 展开
    ok(d.iter_hosts("192.168.50.0/30") == ["192.168.50.1", "192.168.50.2"],
       "/30 展开为两个可用主机地址")
    ok(d.iter_hosts("192.168.50.154") == ["192.168.50.154"], "单个 IP 视为 /32")
    ok(len(d.iter_hosts("192.168.50.0/24")) == 254, "/24 展开为 254 个主机地址")

    # --- SOAP 请求构造
    gs = d.build_get_services_xml()
    ok("GetServices" in gs and "http://www.w3.org/2003/05/soap-envelope" in gs,
       "GetServices SOAP 请求体合法")
    gp = d.build_get_profiles_xml("admin", "p@ss")
    ok("GetProfiles" in gp and "UsernameToken" in gp, "GetProfiles 带 WS-Security 头")
    gsu = d.build_get_stream_uri_xml("Profile_1", "admin", "p@ss")
    ok("GetStreamUri" in gsu and "RTP-Unicast" in gsu and "Profile_1" in gsu,
       "GetStreamUri 含 RTP-Unicast/RTSP 与 profile token")
    ok("&amp;" in d.build_get_stream_uri_xml("a&b", "u", "p"), "XML 特殊字符被转义")

    # --- WS-Security PasswordDigest 算法
    import base64
    import hashlib
    import xml.etree.ElementTree as ET

    xml = d._ws_security_header("admin", "secret")
    root = ET.fromstring(f'<root xmlns:s="http://www.w3.org/2003/05/soap-envelope">{xml}</root>')
    ns = {"w": d.NS_WSSE}
    username = root.find(".//w:Username", ns).text
    pwd = root.find(".//w:Password", ns).text
    nonce_b64 = root.find(".//w:Nonce", ns).text
    created = [e.text for e in root.iter() if d._local(e.tag) == "Created"][0]
    nonce_bytes = base64.b64decode(nonce_b64)
    expect = base64.b64encode(
        hashlib.sha1(nonce_bytes + created.encode() + b"secret").digest()
    ).decode()
    ok(username == "admin", "WS-Security Username 正确")
    ok(pwd == expect, "PasswordDigest = Base64(SHA1(nonce+created+password)) 算法正确")

    # --- 响应解析
    services = d._parse_services(fake_get_services_response())
    ok(len(services) == 3 and any(d.NS_TRT in s.namespace for s in services),
       "GetServices 解析出 3 个服务（含 media）")
    info = d._parse_device_info(fake_device_info_response())
    ok(info["manufacturer"] == "Dahua" and info["serial_number"] == "DS2A1B2C3D",
       "GetDeviceInformation 解析出厂商与序列号")
    profiles = d._parse_profiles(fake_profiles_response())
    ok(profiles == [("Profile_1", "mainStream"), ("Profile_2", "subStream")],
       "GetProfiles 解析出两个 profile（token + 名称）")
    url = "rtsp://admin:x@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0"
    ok(d._parse_stream_uri(fake_stream_uri_response(url)) == url, "GetStreamUri 解析出 RTSP 地址")
    ok(d._parse_services("<html>not soap</html>") == [], "非 SOAP 响应解析为空列表")

    # --- inject_credentials：把 user:pass 嵌入流地址，特殊字符转义，旧凭据被替换
    inj = d.inject_credentials("rtsp://192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
                               "admin", "p@ss:1/2")
    ok(inj == "rtsp://admin:p%40ss%3A1%2F2@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0",
       "无凭据地址注入编码后的用户名密码")
    ok(d.inject_credentials("rtsp://old:old@192.168.50.154:554/main", "admin", "new")
       == "rtsp://admin:new@192.168.50.154:554/main", "已有旧凭据被新凭据替换")
    ok(d.inject_credentials("rtsp://192.168.50.154/main", "admin", "p")
       == "rtsp://admin:p@192.168.50.154/main", "无端口地址也能注入")
    ok(d.inject_credentials("http://192.168.50.154/x", "admin", "p") == "http://192.168.50.154/x",
       "非 rtsp 地址原样返回")
    ok(d.inject_credentials("", "admin", "p") == "", "空地址原样返回")

    # --- detect_local_network：用假 socket 验证取出本机 IP 的 /24
    class _FakeSock:
        def settimeout(self, _): pass
        def connect(self, _): pass
        def getsockname(self): return ("192.168.50.43", 12345)
        def close(self): pass

    with patch.object(d_config.socket, "socket", lambda *a, **k: _FakeSock()):
        net = d_config.detect_local_network()
    ok(net == "192.168.50.0/24", "detect_local_network 由本机 IP 推出 /24 网段")

    # --- discover：用 MockTransport 模拟网段，验证识别 + 去重 + 打标
    def handler(request: httpx.Request) -> httpx.Response:
        # 192.168.50.154 的 device_service 返回设备信息；其它地址返回 404
        if request.url.host == "192.168.50.154":
            body = request.content.decode()
            if "GetDeviceInformation" in body:
                return httpx.Response(200, text=fake_device_info_response())
            return httpx.Response(200, text=fake_get_services_response())
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    with patch.object(httpx, "Client", lambda **kw: real_client(transport=transport, trust_env=False)):
        result = d.discover("192.168.50.152/30", timeout_s=0.5, concurrency=8)
    ok(len(result.devices) == 1, "discover 在网段中识别出 1 台 ONVIF 设备")
    dev = result.devices[0]
    ok(dev.ip == "192.168.50.154" and dev.model == "IPC-HFW1234T", "发现结果含设备型号")
    ok(dev.media_xaddr.endswith("/onvif/media_service"), "发现结果提取出 media 服务地址")
    ok(dev.suggested_name.startswith("IPC-HFW1234T"), "生成了默认名称建议")
    ok(result.scanned == 2, "/30 扫描了 2 个地址")

    # --- discover 超过 max_hosts 直接拒绝
    try:
        d.discover("10.0.0.0/8", max_hosts=100)
        raised = False
    except ValueError:
        raised = True
    ok(raised, "超大网段超过 max_hosts 时抛 ValueError")

    # --- get_stream_uris：鉴权成功后拿到两条流，凭据不出现在结果里
    def uri_handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "GetProfiles" in body:
            return httpx.Response(200, text=fake_profiles_response())
        if "GetStreamUri" in body:
            if "Profile_1" in body:
                return httpx.Response(200, text=fake_stream_uri_response(
                    "rtsp://admin:p@192.168.50.154:554/main"))
            return httpx.Response(200, text=fake_stream_uri_response(
                "rtsp://admin:p@192.168.50.154:554/sub"))
        return httpx.Response(400, text="bad")

    transport2 = httpx.MockTransport(uri_handler)
    with patch.object(httpx, "Client", lambda **kw: real_client(transport=transport2, trust_env=False)):
        streams = d.get_stream_uris(
            {"media_xaddr": "http://192.168.50.154/onvif/media_service", "device_xaddr": "", "media2_xaddr": ""},
            "admin", "p@ss",
        )
    ok(len(streams) == 2, "get_stream_uris 拿到 2 条码流")
    ok(streams[0].rtsp_url.endswith("/main") and streams[1].rtsp_url.endswith("/sub"),
       "每条码流都解析出对应 RTSP 地址")
    ok("admin:p%40ss@" in streams[0].rtsp_url,
       "流地址用用户填的凭据覆盖设备返回的旧凭据（可直接拉流）")
    ok("p@ss" not in streams[0].rtsp_url, "密码中的特殊字符被转义，不裸写")

    # --- get_stream_uris：鉴权失败抛 PermissionError
    def auth_fail_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="HTTP Unauthorized")

    transport3 = httpx.MockTransport(auth_fail_handler)
    with patch.object(httpx, "Client", lambda **kw: real_client(transport=transport3, trust_env=False)):
        try:
            d.get_stream_uris(
                {"media_xaddr": "http://192.168.50.154/onvif/media_service"}, "admin", "wrong"
            )
            raised = False
        except PermissionError:
            raised = True
    ok(raised, "鉴权失败抛 PermissionError")

    # --- 用户名密码为空直接拒绝
    try:
        d.get_stream_uris({"media_xaddr": "http://x"}, "", "")
        raised = False
    except ValueError:
        raised = True
    ok(raised, "用户名或密码为空抛 ValueError")

    # --- onvif_targets_from_pull_url：从已添加摄像头拉流地址推导 ONVIF 端点与凭据
    targets, user, pwd = d.onvif_targets_from_pull_url(
        "rtsp://admin:p%40ss@192.168.50.154:554/cam/realmonitor?channel=1&subtype=0"
    )
    ok(targets == ["http://192.168.50.154/onvif/device_service"] and user == "admin" and pwd == "p@ss",
       "从 RTSP 地址解析出 ONVIF XAddr 与解码后的凭据")
    targets, _, _ = d.onvif_targets_from_pull_url("rtsp://u:p@192.168.50.20:8080/stream")
    ok(len(targets) == 2 and targets[1].endswith(":8080/onvif/device_service"),
       "非标准 RTSP 端口作为备用 ONVIF 候选地址")
    for bad in ("rtsp://192.168.50.20/stream", "http://u:p@192.168.50.20/x", ""):
        try:
            d.onvif_targets_from_pull_url(bad)
            raised = False
        except ValueError:
            raised = True
        ok(raised, f"无凭据/非 RTSP 地址被拒绝: {bad or '(空)'}")

    # --- get_device_info：带 WS-Security 头鉴权读取厂商/型号/序列号
    def info_handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "UsernameToken" not in body or "Password" not in body:
            return httpx.Response(401, text="HTTP Unauthorized")
        return httpx.Response(200, text=fake_device_info_response())

    transport4 = httpx.MockTransport(info_handler)
    with patch.object(httpx, "Client", lambda **kw: real_client(transport=transport4, trust_env=False)):
        info = d.get_device_info("http://192.168.50.154/onvif/device_service", "admin", "secret")
    ok(info["manufacturer"] == "Dahua" and info["model"] == "IPC-HFW1234T"
       and info["serial_number"] == "DS2A1B2C3D", "带鉴权的 GetDeviceInformation 读出厂商/型号/序列号")
    transport5 = httpx.MockTransport(lambda req: httpx.Response(401, text="HTTP Unauthorized"))
    with patch.object(httpx, "Client", lambda **kw: real_client(transport=transport5, trust_env=False)):
        try:
            d.get_device_info("http://192.168.50.154/onvif/device_service", "admin", "wrong")
            raised = False
        except PermissionError:
            raised = True
    ok(raised, "匿名/错误凭据调 GetDeviceInformation 抛 PermissionError")

    print(f"\n[PASS] test_onvif.py — {len(passed)} 项通过")


if __name__ == "__main__":
    main()
