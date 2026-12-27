"""大华默认云台控制实现（DH-E6A-5M Pro，ONVIF PTZ）。

针对 DH-E6A-5M Pro 实测能力实现：PanTilt 归一化 [-1, 1] 坐标、TranslationSpaceFov、
VelocityGenericSpace、ContinuousMove / RelativeMove / Stop、GetStatus 与预置点。
该设备不支持光学变倍与 Home，因此不声明 zoom / home 能力。

所有 SOAP 构造与鉴权复用 camwatch.plugins 暴露的宿主 ONVIF 能力，不重复实现协议栈；
凭据只来自 CameraControlContext，不写日志、不进 describe()/status() 返回值。
私有配置经 CAMWATCH_PLUGIN_DAHUA_*（如 INVERT_X / INVERT_Y / SPEED）读取。
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx

from camwatch.plugins import (
    NS_TDS,
    NS_TRT,
    NS_TRT2,
    NS_TT,
    CameraControlContext,
    get_profiles_xml,
    is_auth_error,
    normalize_control_key,
    parse_profiles,
    parse_services,
    plugin_config,
    post_soap,
    soap_envelope,
    ws_security_header,
    xml_local,
)

logger = logging.getLogger(__name__)

NS_TPTZ = "http://www.onvif.org/ver20/ptz/wsdl"
SPACE_FOV = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/TranslationSpaceFov"
SPACE_SPEED = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/GenericSpeedSpace"
SPACE_VELOCITY = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"

MODELS = ("DH-E6A-5M Pro",)
BRAND_ALIASES = ("dahua", "大华", "浙江大华", "dahuatransfertechnology")
camwatch_contract = "1.5"


def _clamp(value: float, low: float = -1.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _fault_text(text: str) -> str:
    """从 SOAP Fault 提取子码与原因（非 Fault 返回空串），避免整段 XML 返回前端。

    组合 Subcode/Reason/Message 以保留设备给出的具体原因（如 ProfileToken 无效）。
    """
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ""
    fault = next((elem for elem in root.iter() if xml_local(elem.tag) == "Fault"), None)
    if fault is None:
        return ""
    parts: list[str] = []
    for elem in fault.iter():
        name = xml_local(elem.tag)
        val = (elem.text or "").strip()
        if not val:
            continue
        if name == "Value":
            # 跳过顶层 Code(Value=env:Sender/env:Receiver)，保留厂商 Subcode(Value=ter:InvalidArgVal)
            if val.lower().startswith(("env:", "soap")) or val.lower() in ("sender", "receiver", "client", "server"):
                continue
        elif name not in ("Text", "faultstring", "Message"):
            continue
        if val not in parts:
            parts.append(val)
    return " / ".join(parts)[:160] or "设备返回 SOAP Fault"


class DahuaOnvifPtzDriver:
    """以 ONVIF PTZ 控制大华云台；每个摄像头按需解析服务地址与 ProfileToken 并缓存。"""

    def __init__(self, settings: Any = None) -> None:
        cfg = plugin_config("dahua")
        self.speed = _clamp(cfg.get_float("speed", 0.25), 0.02, 1.0)
        self.move_scale = _clamp(cfg.get_float("move_scale", 0.25), 0.01, 1.0)
        self.timeout_s = _clamp(cfg.get_float("timeout_s", 3.0), 0.5, 30.0)
        self.invert_x = cfg.get_bool("invert_x", False)
        self.invert_y = cfg.get_bool("invert_y", False)
        # key = device_xaddr + username，value = (ptz_xaddr, profile_token)
        self._cache: dict[str, tuple[str, str]] = {}

    def describe(self) -> dict[str, Any]:
        return {
            "brand": "dahua",
            "aliases": list(BRAND_ALIASES),
            "models": list(MODELS),
            "label": "大华 ONVIF PTZ（DH-E6A-5M Pro 默认）",
            "capabilities": {
                "pan_tilt": True,
                "stop": True,
                "status": True,
                "presets": True,
                "home": False,
                "zoom": False,
            },
        }

    def supports(self, ctx: CameraControlContext) -> int:
        """型号精确匹配优先；其次按厂商名或大华 RTSP 路径特征识别品牌默认。"""
        ctx_brand = normalize_control_key(ctx.manufacturer)
        ctx_model = normalize_control_key(ctx.model)
        if ctx_model and ctx_model in {normalize_control_key(m) for m in MODELS}:
            return 100
        if ctx_brand in {normalize_control_key(a) for a in BRAND_ALIASES}:
            return 30
        if not ctx_brand and "/cam/realmonitor" in (ctx.pull_url or "").lower():
            return 20
        return 0

    def _safe(self, text: str, ctx: CameraControlContext) -> str:
        return text.replace(ctx.password, "***") if ctx.password else text

    def _soap(self, ctx: CameraControlContext, url: str, body: str) -> str:
        xml = soap_envelope(body, ws_security_header(ctx.username, ctx.password))
        with httpx.Client(trust_env=False) as client:
            st, text = post_soap(client, url, xml, self.timeout_s)
        if st <= 0:
            raise RuntimeError(f"连接 ONVIF PTZ 服务失败: {self._safe(text[:120], ctx)}")
        if is_auth_error(st, text):
            raise PermissionError("ONVIF 鉴权失败：请检查拉流地址中的 ONVIF 用户名/密码")
        if st >= 400:
            raise RuntimeError(f"ONVIF PTZ 请求失败(HTTP {st}): {self._safe(_fault_text(text) or text[:120], ctx)}")
        # ONVIF SOAP 1.2 业务 Fault 以 HTTP 200 返回，需显式检出并透出原因，
        # 避免上层 XML 解析只报「响应格式无效」。
        fault = _fault_text(text)
        if fault:
            raise RuntimeError(f"ONVIF PTZ 设备拒绝请求: {self._safe(fault, ctx)}")
        return text

    def _media_profiles(self, ctx: CameraControlContext, xaddr: str) -> list[str]:
        """从 ONVIF media 服务读取 ProfileToken 列表，复用宿主的 GetProfiles 构造与解析。"""
        xml = get_profiles_xml(ctx.username, ctx.password)
        with httpx.Client(trust_env=False) as client:
            st, text = post_soap(client, xaddr, xml, self.timeout_s)
        if st <= 0:
            raise RuntimeError(f"连接 ONVIF media 服务失败: {self._safe(text[:120], ctx)}")
        if is_auth_error(st, text):
            raise PermissionError("ONVIF 鉴权失败：请检查拉流地址中的 ONVIF 用户名/密码")
        if st >= 400:
            raise RuntimeError(f"ONVIF media 请求失败(HTTP {st}): {self._safe(_fault_text(text) or text[:120], ctx)}")
        return [token for token, _ in parse_profiles(text)]

    def _resolve(self, ctx: CameraControlContext) -> tuple[str, str]:
        """解析 (ptz_xaddr, profile_token)；首次调用通过 GetServices / GetProfiles 问路。

        ONVIF PTZ 的 ProfileToken 指向 media profile，而非 PTZConfiguration token；
        因此优先取 media profile 并用 GetStatus 校验，PTZConfiguration token 仅作回退。
        """
        device_xaddr = ctx.xaddr or (ctx.onvif_targets[0] if ctx.onvif_targets else "")
        if not device_xaddr:
            raise ValueError("缺少 ONVIF 设备地址（请先获取设备信息或填写包含 ONVIF 地址的拉流地址）")
        if not ctx.username or not ctx.password:
            raise ValueError("拉流地址中未包含 ONVIF 用户名/密码，无法控制云台")
        key = f"{device_xaddr}|{ctx.username}"
        cached = self._cache.get(key)
        if cached:
            return cached

        services_body = (
            f'<tds:GetServices xmlns:tds="{NS_TDS}">'
            "<tds:IncludeCapability>false</tds:IncludeCapability></tds:GetServices>"
        )
        ptz_xaddr = media_xaddr = media2_xaddr = ""
        for svc in parse_services(self._soap(ctx, device_xaddr, services_body)):
            ns = svc.namespace.rstrip("/")
            if ns == NS_TPTZ and svc.xaddr and not ptz_xaddr:
                ptz_xaddr = svc.xaddr
            elif ns == NS_TRT and svc.xaddr and not media_xaddr:
                media_xaddr = svc.xaddr
            elif ns == NS_TRT2 and svc.xaddr and not media2_xaddr:
                media2_xaddr = svc.xaddr
        if not ptz_xaddr:
            ptz_xaddr = device_xaddr.replace("device_service", "ptz_service")

        tokens: list[str] = []
        for target in (media_xaddr, media2_xaddr):
            if not target:
                continue
            try:
                tokens.extend(self._media_profiles(ctx, target))
            except (RuntimeError, PermissionError) as exc:
                logger.debug("从 ONVIF media 服务 %s 读取 ProfileToken 失败: %s", target, exc)
            if tokens:
                break

        cfg_body = f'<tptz:GetConfigurations xmlns:tptz="{NS_TPTZ}"/>'
        root = ET.fromstring(self._soap(ctx, ptz_xaddr, cfg_body))
        # 兼容 token 作为属性或子元素返回的固件差异。
        fallback = ""
        for elem in root.iter():
            if xml_local(elem.tag) != "PTZConfiguration":
                continue
            fallback = elem.attrib.get("token", "")
            if not fallback:
                for child in elem:
                    val = (child.text or "").strip()
                    if xml_local(child.tag) in ("token", "Token", "ProfileToken") and val:
                        fallback = val
                        break
            if fallback:
                break
        if fallback and fallback not in tokens:
            tokens.append(fallback)

        last_error = ""
        for token in tokens:
            status_body = (
                f'<tptz:GetStatus xmlns:tptz="{NS_TPTZ}">'
                f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
                "</tptz:GetStatus>"
            )
            try:
                ET.fromstring(self._soap(ctx, ptz_xaddr, status_body))
            except (RuntimeError, ET.ParseError) as exc:  # noqa: BLE001 - 逐个候选探测，失败继续下一个
                last_error = str(exc)
                continue
            result = (ptz_xaddr, token)
            self._cache[key] = result
            return result
        if tokens:
            # 设备不支持 GetStatus 时无法校验，按首个候选继续以透出后续操作的真实错误
            result = (ptz_xaddr, tokens[0])
            self._cache[key] = result
            return result
        raise RuntimeError(last_error or "设备未返回可用的 ProfileToken，无法控制云台")

    def _directions(self, pan: float, tilt: float) -> tuple[float, float]:
        x = _clamp(float(pan)) * (-1.0 if self.invert_x else 1.0)
        y = _clamp(float(tilt)) * (-1.0 if self.invert_y else 1.0)
        return x, y

    def move(
        self, ctx: CameraControlContext, pan: float, tilt: float, *, duration_s: float = 0.0
    ) -> dict[str, Any]:
        """duration_s=0 走 ContinuousMove（直到 stop），否则用 RelativeMove 按 FOV 比例平移。"""
        ptz_xaddr, token = self._resolve(ctx)
        x, y = self._directions(pan, tilt)
        if duration_s <= 0:
            body = (
                f'<tptz:ContinuousMove xmlns:tptz="{NS_TPTZ}" xmlns:tt="{NS_TT}">'
                f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
                f"<tptz:Velocity><tt:PanTilt x=\"{x * self.speed:.4f}\" y=\"{y * self.speed:.4f}\" "
                f'space="{SPACE_VELOCITY}"/></tptz:Velocity>'
                "</tptz:ContinuousMove>"
            )
            action = "continuous"
        else:
            tx, ty = x * self.move_scale, y * self.move_scale
            body = (
                f'<tptz:RelativeMove xmlns:tptz="{NS_TPTZ}" xmlns:tt="{NS_TT}">'
                f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
                f"<tptz:Translation><tt:PanTilt x=\"{tx:.4f}\" y=\"{ty:.4f}\" "
                f'space="{SPACE_FOV}"/></tptz:Translation>'
                f"<tptz:Speed><tt:PanTilt x=\"{self.speed:.4f}\" y=\"{self.speed:.4f}\" "
                f'space="{SPACE_SPEED}"/></tptz:Speed>'
                "</tptz:RelativeMove>"
            )
            action = "relative"
        self._soap(ctx, ptz_xaddr, body)
        return {"ok": True, "action": action, "pan": x, "tilt": y}

    def stop(self, ctx: CameraControlContext) -> dict[str, Any]:
        ptz_xaddr, token = self._resolve(ctx)
        body = (
            f'<tptz:Stop xmlns:tptz="{NS_TPTZ}" xmlns:tt="{NS_TT}">'
            f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
            "<tptz:PanTilt>true</tptz:PanTilt>"
            "</tptz:Stop>"
        )
        self._soap(ctx, ptz_xaddr, body)
        return {"ok": True}

    def status(self, ctx: CameraControlContext) -> dict[str, Any]:
        ptz_xaddr, token = self._resolve(ctx)
        body = (
            f'<tptz:GetStatus xmlns:tptz="{NS_TPTZ}">'
            f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
            "</tptz:GetStatus>"
        )
        root = ET.fromstring(self._soap(ctx, ptz_xaddr, body))
        for elem in root.iter():
            if xml_local(elem.tag) != "PTZStatus":
                continue
            for child in elem.iter():
                if xml_local(child.tag) == "PanTilt":
                    return {
                        "ok": True,
                        "x": float(child.attrib.get("x", 0.0)),
                        "y": float(child.attrib.get("y", 0.0)),
                        "space": child.attrib.get("space", ""),
                    }
        return {"ok": True, "x": None, "y": None}

    def presets(self, ctx: CameraControlContext) -> dict[str, Any]:
        ptz_xaddr, token = self._resolve(ctx)
        body = (
            f'<tptz:GetPresets xmlns:tptz="{NS_TPTZ}">'
            f"<tptz:ProfileToken>{xml_escape(token)}</tptz:ProfileToken>"
            "</tptz:GetPresets>"
        )
        root = ET.fromstring(self._soap(ctx, ptz_xaddr, body))
        out: list[dict[str, str]] = []
        for elem in root.iter():
            if xml_local(elem.tag) != "Preset":
                continue
            preset_token = elem.attrib.get("token", "")
            name = ""
            for child in elem:
                if xml_local(child.tag) == "Name":
                    name = (child.text or "").strip()
            if preset_token:
                out.append({"token": preset_token, "name": name or preset_token})
        return {"presets": out}

    def preset(self, ctx: CameraControlContext, token: str) -> dict[str, Any]:
        ptz_xaddr, profile = self._resolve(ctx)
        body = (
            f'<tptz:GotoPreset xmlns:tptz="{NS_TPTZ}" xmlns:tt="{NS_TT}">'
            f"<tptz:ProfileToken>{xml_escape(profile)}</tptz:ProfileToken>"
            f"<tptz:PresetToken>{xml_escape(token)}</tptz:PresetToken>"
            f"<tptz:Speed><tt:PanTilt x=\"{self.speed:.4f}\" y=\"{self.speed:.4f}\" "
            f'space="{SPACE_SPEED}"/></tptz:Speed>'
            "</tptz:GotoPreset>"
        )
        self._soap(ctx, ptz_xaddr, body)
        return {"ok": True, "token": token}

    def close(self) -> None:
        self._cache.clear()


def build_driver(settings: Any = None) -> DahuaOnvifPtzDriver:
    """构造大华默认控制驱动；配置经 CAMWATCH_PLUGIN_DAHUA_* 读取。"""
    return DahuaOnvifPtzDriver(settings)


setattr(build_driver, "camwatch_contract", "1.5")

__all__ = ["DahuaOnvifPtzDriver", "build_driver", "camwatch_contract"]
