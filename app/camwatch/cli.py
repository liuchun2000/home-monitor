"""命令行启动器。

用法：
    python -m camwatch.cli                      # 读 .env，默认 127.0.0.1:8080
    python -m camwatch.cli --port 9000 --reload
    CAMWATCH_STUB=1 python -m camwatch.cli      # 演示模式，无需摄像头与模型
    python -m camwatch.cli --check              # 只做自检：配置、依赖、数据库、组件/failover 链与五组插件扩展点
    python -m camwatch.cli --check --deep       # 追加构造组件校验形状与签名（有副作用）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

from .config import Settings


def _deep_preflight_args(kind: str, settings: Settings) -> tuple[Any, ...]:
    """为 --check --deep 构造各 kind 工厂所需的最小参数。"""
    from .models import Camera

    if kind == "clip_encoder":
        import tempfile

        return (settings, Path(tempfile.gettempdir()) / "camwatch-preflight.mp4", 64, 64, 1)
    if kind in ("stream", "tracker"):
        camera = Camera(
            space_id="__preflight__", name="__preflight__",
            pull_url="rtsp://127.0.0.1:1/__preflight__",
        )
        return (settings, camera)
    return (settings,)


def _check_plugins(settings: Settings, stub: bool, lines: list[str], *, deep: bool = False) -> bool:
    """插件契约预检段落：默认不构造实例，deep=True 时构造并校验形状。"""
    from . import registry
    from .notify import NotifierConfigError, parse_notifier_impls
    from .plugins import COMPONENT_KINDS

    lines.append(f"插件契约: {registry.CONTRACT_VERSION}" + ("（深预检）" if deep else ""))
    allow = registry.plugin_allowlist()
    if allow:
        lines.append(f"插件白名单: {', '.join(allow)}（未列出的第三方入口不会加载）")
    ok = True
    notifier_multi: list[str] = []
    try:
        notifier_multi = parse_notifier_impls(settings)
    except NotifierConfigError as exc:
        lines.append(f"[配置错误] 通知器多通道: {exc}")
        ok = False
    for kind in COMPONENT_KINDS:
        if stub and kind in ("detector", "vlm", "pose", "face"):
            continue  # 演示模式视觉四类是固定 stub，*_impl 不生效
        if kind == "notifier" and notifier_multi:
            names = notifier_multi
        elif kind in ("detector", "vlm"):
            # failover 链与 *_IMPL 互斥；按实际装配顺序逐个预检，而非只查默认实现。
            try:
                chain = registry.parse_component_impls(settings, kind)
            except ValueError as exc:
                lines.append(f"[配置错误] {kind} 多实现链: {exc}")
                ok = False
                continue
            names = chain or [getattr(settings, f"{kind}_impl", "") or registry.DEFAULT_IMPL[kind]]
        else:
            names = [getattr(settings, f"{kind}_impl", "") or registry.DEFAULT_IMPL[kind]]
        for name in names:
            args = _deep_preflight_args(kind, settings) if deep else ()
            try:
                result = registry.preflight(kind, name, deep=deep, args=args)
            finally:
                if deep and kind == "clip_encoder":
                    Path(args[1]).unlink(missing_ok=True)  # 清理深预检产生的临时片段文件
            status = "[可用]" if result["compatible"] else "[不兼容]"
            contract = result["contract"] or "未声明"
            label = f"{kind}[{name}]" if len(names) > 1 else f"{kind}={result['name']}"
            source = result.get("source") or {}
            origin = ""
            if source:
                origin = (
                    " 来源=内置" if source.get("builtin")
                    else f" 来源={source.get('distribution') or '第三方'}"
                         + (f" {source['version']}" if source.get("version") else "")
                )
            lines.append(f"{status} {label} (契约 {contract}){origin}")
            if not result["compatible"]:
                ok = False
                lines.append(f"    {result['reason']}")
            report = result.get("validation") or {}
            for issue in report.get("issues", []) or []:
                if issue.get("severity") == "error":
                    continue  # 错误原因已在上方 reason 中汇总
                lines.append(
                    f"    [警告] {issue.get('method') or '契约'}: {issue.get('message')}"
                )
    return ok


def _check_event_subscribers(lines: list[str]) -> bool:
    """事件订阅预检（契约 1.4）：解析 camwatch.events entry_points 并校验契约，不实际订阅。"""
    from .events import (
        EVENT_ENTRY_POINT_GROUP,
        iter_event_entry_points,
        probe_event_subscriber,
    )

    eps = iter_event_entry_points()
    if not eps:
        return True
    lines.append(f"事件订阅（{EVENT_ENTRY_POINT_GROUP}）:")
    ok = True
    for ep in eps:
        info = probe_event_subscriber(ep)
        status = "[可用]" if info["compatible"] else "[不兼容]"
        contract = info["contract"] or "未声明"
        lines.append(
            f"{status} {info['label']} (契约 {contract}，优先级 {info['priority']})"
        )
        if not info["compatible"]:
            ok = False
            lines.append(f"    {info['reason']}")
    return ok


def _check_plugin_routes(lines: list[str]) -> bool:
    """插件路由预检（camwatch.routes）：白名单、契约、路由与 UI 一致性，不挂载路由。"""
    from .api.plugin_routes import ENTRY_POINT_GROUP, probe_plugin_routes

    results = probe_plugin_routes()
    if not results:
        return True
    lines.append(f"插件路由（{ENTRY_POINT_GROUP}）:")
    ok = True
    for info in results:
        status = "[可用]" if info["compatible"] else "[不兼容]"
        contract = info["contract"] or "未声明"
        lines.append(f"{status} {info['label']} (契约 {contract})")
        if not info["compatible"]:
            ok = False
            lines.append(f"    {info['reason']}")
    return ok


def _check_camera_control(lines: list[str]) -> bool:
    """摄像头控制驱动预检（camwatch.camera_control：白名单、入口名与契约，不构造实例）。"""
    from .camera_control import ENTRY_POINT_GROUP, CameraControlRegistry

    results = CameraControlRegistry().probe()
    if not results:
        return True
    lines.append(f"摄像头控制驱动（{ENTRY_POINT_GROUP}）:")
    ok = True
    for info in results:
        status = "[可用]" if info["compatible"] else "[不兼容]"
        contract = info["contract"] or "未声明"
        lines.append(f"{status} {info['label']} (契约 {contract})")
        if not info["compatible"]:
            ok = False
            lines.append(f"    {info['reason']}")
    return ok


def _check_pet_reid(settings: Settings, lines: list[str]) -> bool:
    """宠物 re-ID 解析器预检（camwatch.pet_reid：白名单、入口与契约）。

    复用装配期 ``load_pet_reid``，入口为零参类时会实例化该轻量解析器。
    """
    from .pets import load_pet_reid

    lines.append("宠物 re-ID（camwatch.pet_reid）:")
    impl = str(getattr(settings, "pet_reid_impl", "") or "").strip().lower()
    if not impl:
        _, info = load_pet_reid("")
        lines.append(f"[可用] pet_reid=SPECIES_ONLY (契约 {info['contract']}，内置物种级)")
        return True
    _resolver, info = load_pet_reid(impl)
    ok = not info["error"]
    status = "[可用]" if ok else "[不兼容]"
    lines.append(f"{status} pet_reid={info['name']} (契约 {info['contract']})")
    if not ok:
        lines.append(f"    {info['error']}")
    return ok


def _check_storage(settings: Settings, lines: list[str]) -> bool:
    """存储后端校验段落：后端可解析、协议校验通过、schema 版本匹配。"""
    from .storage import SCHEMA_VERSION, StorageConfigError, available_backends, build_storage

    backend = (settings.storage_backend or "sqlite").strip().lower()
    choices = ", ".join(available_backends())
    lines.append(f"存储后端: {backend}（可选: {choices}）")
    try:
        db = build_storage(settings)
    except StorageConfigError as exc:
        lines.append(f"[不可用] 存储后端 {backend}: {exc}")
        return False
    except Exception as exc:  # noqa: BLE001 - 自检要把任何打开失败报出来而非崩溃
        lines.append(f"[不可用] 存储后端 {backend} 打开失败: {exc}")
        return False
    try:
        version = getattr(db, "schema_version", None)
        if version is None:
            lines.append(f"[可用] 存储后端 {backend}")
            return True
        if version != SCHEMA_VERSION:
            lines.append(f"[不兼容] 数据库 schema v{version}，期望 v{SCHEMA_VERSION}")
            return False
        lines.append(f"[可用] 存储后端 {backend} (schema v{version})")
        return True
    finally:
        close = getattr(db, "close", None)
        if callable(close):
            close()


def _check(settings: Settings, *, deep: bool = False) -> int:
    """启动前自检：把最容易踩的坑提前报出来，而不是等到运行中报错。"""
    lines: list[str] = []
    ok = True
    stub = os.getenv("CAMWATCH_STUB", "0") == "1"
    lines.append(f"演示模式(stub): {'是' if stub else '否'}")
    lines.append(f"数据库: {settings.db_path}")
    lines.append(f"证据图目录: {settings.evidence_dir}")
    lines.append(f"媒体基地址: {settings.media_rtsp_base}")
    lines.append(f"YOLO: {settings.yolo_model} device={settings.yolo_device} conf={settings.yolo_conf}")
    lines.append(f"VLM: {settings.vlm_model} @ {settings.vlm_base_url}")
    lines.append(f"监听: {settings.host}:{settings.port}")

    if not _check_storage(settings, lines):
        ok = False

    if not stub:
        try:
            import cv2  # noqa: F401
        except ImportError:
            ok = False
            lines.append("[缺失] opencv-python-headless：pip install -r requirements.txt")
        try:
            import ultralytics  # noqa: F401
        except ImportError:
            ok = False
            lines.append('[缺失] ultralytics：pip install -e ".[vision]"')
        try:
            import httpx  # noqa: F401
        except ImportError:
            ok = False
            lines.append("[缺失] httpx：pip install -r requirements.txt")

        # 决定真实模式能否跑通的三项权重检查
        # 不仅检查"文件在不在"：残缺权重（zip 中缺少 data.pkl）会导致首次推理失败。
        for label, model in (("YOLO 权重", settings.yolo_model), ("姿态权重", settings.pose_model)):
            p = Path(model)
            if not p.exists():
                lines.append(
                    f"[提示] {label} {model} 不在本地，首次推理时 ultralytics 会自动下载（需联网）"
                )
                continue
            try:
                import zipfile

                with zipfile.ZipFile(p) as z:
                    valid = any(n.endswith("data.pkl") for n in z.namelist())
                if valid:
                    lines.append(f"[可用] {label}: {p}")
                else:
                    ok = False
                    lines.append(
                        f"[警告] {label} {p} 疑似不完整（{p.stat().st_size} bytes，缺少 data.pkl）；"
                        "删除该文件让 ultralytics 重新下载，否则首次推理会失败"
                    )
            except Exception as exc:  # noqa: BLE001
                ok = False
                lines.append(f"[警告] {label} {p} 无法读取: {exc}")
        if settings.face_enabled:
            try:
                import insightface  # noqa: F401
                import onnxruntime  # noqa: F401

                lines.append("[可用] insightface / onnxruntime（人脸比对）")
            except ImportError as exc:
                lines.append(
                    f"[提示] 人脸比对依赖缺失（{exc}），陌生人规则将退回纯 VLM 判断；"
                    '如需启用：pip install -e ".[face]"'
                )
        from .api.routes import _probe_vlm

        reachable, err = _probe_vlm(settings, stub)
        if reachable:
            lines.append("[可用] VLM 服务")
        else:
            ok = False
            lines.append(
                f"[警告] VLM 服务不可用：{err}；真实模式不会产生判定结果。"
                f"请启动 Ollama 并 pull {settings.vlm_model}"
            )

    # 插件组件契约预检（默认不构造实例；--deep 显式 opt-in 构造并校验形状）
    if not _check_plugins(settings, stub, lines, deep=deep):
        ok = False
    # 1.4：第三方事件订阅（camwatch.events entry_points）契约预检
    if not _check_event_subscribers(lines):
        ok = False
    # 1.5：第三方插件路由（camwatch.routes）与宠物 re-ID（camwatch.pet_reid）预检
    if not _check_plugin_routes(lines):
        ok = False
    if not _check_camera_control(lines):
        ok = False
    if not _check_pet_reid(settings, lines):
        ok = False

    print("\n".join(lines))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camwatch", description="家庭监控应用")
    parser.add_argument("--host", default=None, help="监听地址，默认取 CAMWATCH_HOST")
    parser.add_argument("--port", type=int, default=None, help="监听端口，默认取 CAMWATCH_PORT")
    parser.add_argument("--reload", action="store_true", help="代码变更自动重载（开发用）")
    parser.add_argument("--check", action="store_true", help="只做配置与依赖自检后退出")
    parser.add_argument(
        "--deep", action="store_true",
        help="与 --check 联用：构造组件并校验契约形状与签名（可能加载模型/重依赖）",
    )
    parser.add_argument("--env-file", default=None, help="指定 .env 路径")
    args = parser.parse_args(argv)
    if args.deep and not args.check:
        parser.error("--deep 需与 --check 联用")

    settings = Settings.load(args.env_file)
    if args.check:
        return _check(settings, deep=args.deep)

    try:
        import uvicorn
    except ImportError:
        print("未安装 uvicorn：pip install -r requirements.txt 或 pip install -e .", file=sys.stderr)
        return 1

    host = args.host or settings.host
    port = args.port or settings.port
    print(f"camwatch 启动 → http://{host}:{port}  (Ctrl+C 停止)")
    uvicorn.run(
        "camwatch.api.main:app",
        host=host,
        port=port,
        reload=args.reload,
        log_level=settings.log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
