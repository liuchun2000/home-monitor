"""路由域：faces（家人库照片上传、肖像与删除）。"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ...plugins import supports_face_library
from ..state import StateDep
from ._common import _decode_upload_image

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)

# 批量录入上限：一次请求里所有图片都是 base64 放在同一个 JSON 里，没有上限会
# 让几十张照片同步阻塞 HTTP 线程并占用大内存（实测家人库补库只需 3~5 张/人）。
MAX_FACE_UPLOAD_IMAGES = 10
MAX_FACE_UPLOAD_TOTAL_CHARS = 12_000_000  # base64 总字符数 ≈ 9MB 原始图片
_IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def _face_library(st: Any) -> Any | None:
    """返回具备家人库管理能力（FaceLibrary）的 face 组件；只实现识别时返回 None。"""
    face = st.face
    return face if supports_face_library(face) else None


def _require_face_library(st: Any, *, stub_message: str) -> Any:
    """家人库写接口的统一前置校验，返回具备 FaceLibrary 能力的组件。

    异常语义：
      - 演示模式 → 400（沿用历史文案）
      - 未启用人脸 / 装配失败 → 400（沿用「人脸比对不可用」提示）
      - 只实现 FaceRecognizer.recognize 的第三方组件 → 501（Not Implemented），
        明确提示缺少 FaceLibrary，而不是 AttributeError 或被误报成解码失败
    """
    if st.stub:
        raise HTTPException(400, stub_message)
    if st.face is None:
        err = st.component_errors.get("face", "")
        if err:
            raise HTTPException(
                400,
                f"人脸比对组件不可用（{err}），请安装 insightface/onnxruntime 后重启应用",
            )
        raise HTTPException(400, "未启用人脸比对（CAMWATCH_FACE_ENABLED=0），无法管理家人库")
    face = _face_library(st)
    if face is None:
        raise HTTPException(
            501,
            f"当前人脸组件 {type(getattr(st.face, 'inner', st.face)).__name__} 只实现了识别（FaceRecognizer），"
            "未实现家人库管理接口（FaceLibrary），无法录入或修改家人库；"
            "请改用内置 insightface 实现，或让插件实现 camwatch.plugins.FaceLibrary",
        )
    return face


class FaceAddIn(BaseModel):
    """用 base64 传图，避免为了 multipart 再装 python-multipart。

    兼容两种调用（可同时给，会合并去重）：
    - 单张（旧）：{"name": ..., "image_b64": "..."}
    - 多张（新）：{"name": ..., "images_b64": ["...", "..."]}
    """

    name: str = Field(min_length=1, max_length=32)
    image_b64: str | None = None
    images_b64: list[str] | None = None

    def all_images(self) -> list[str]:
        """单张/多张统一成一个列表，保持顺序并去重（image_b64 在前）。"""
        out: list[str] = []
        for one in [self.image_b64, *(self.images_b64 or [])]:
            if one and one not in out:
                out.append(one)
        return out



@router.get("/faces")
def list_faces(st: StateDep) -> dict[str, Any]:
    lib = _face_library(st)
    people: dict[str, int] = {}
    if lib is not None:
        try:
            people = lib.list_people()
        except Exception:  # noqa: BLE001
            people = {}
    if not people:
        from ...vision.face import list_known_people

        people = list_known_people(st.settings.face_dir)
    err = st.component_errors.get("face", "")
    fallback = st.face is None and not st.stub
    return {
        "enabled": st.face is not None,
        # D3：模型真正可用 / 已回退到纯 VLM，界面要给出醒目提示
        "model_ready": st.face is not None and not st.stub,
        "fallback": fallback,
        "error": err,
        "message": (
            f"人脸比对不可用（{err}），陌生人规则已退回纯 VLM 判断"
            if fallback and err
            else "未启用人脸比对（CAMWATCH_FACE_ENABLED=0），陌生人规则已退回纯 VLM 判断"
            if fallback
            else ""
        ),
        "dir": st.settings.face_dir,
        "threshold": st.settings.face_threshold,
        "people": people,
        # 当前组件是否支持家人库管理（FaceLibrary）；false 时界面禁用录入/改名/删除
        "library_capable": lib is not None,
        "photos": list_face_photos(st.settings.face_dir),
        "backend": type(getattr(st.face, "inner", st.face)).__name__ if st.face is not None else None,
    }



def list_face_photos(face_dir: str) -> dict[str, list[dict[str, str]]]:
    """列出每个人名下已录入照片：文件名 + 上传时间（文件写入时刻）。

    供界面查看已录照片、避免重复上传。时间取文件 mtime（cv2.imwrite 上传时写入），
    按本地时区格式化；读取失败留空串不影响展示。
    """

    root = Path(face_dir)
    out: dict[str, list[dict[str, str]]] = {}
    if not root.exists():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        files: list[dict[str, str]] = []
        for f in sorted(d.iterdir()):
            if not (f.is_file() and f.suffix.lower() in _IMG_EXT):
                continue
            try:
                ts = datetime.fromtimestamp(f.stat().st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
            except Exception:  # noqa: BLE001
                ts = ""
            files.append({"file": f.name, "ts": ts})
        if files:
            out[d.name] = files
    return out



def _face_photo_path(face_dir: str, name: str, filename: str) -> Path:
    """解析单张家人照片路径并做目录穿越校验，失败抛 400/404。"""
    root = Path(face_dir).resolve()
    # name 必须是单层目录名（禁止 /、..、绝对路径），filename 必须是纯文件名
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or Path(name).name != name
    ):
        raise HTTPException(400, "非法姓名")
    if (
        not filename
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
        or Path(filename).name != filename
        or Path(filename).suffix.lower() not in _IMG_EXT
    ):
        raise HTTPException(400, "非法文件名")
    path = (root / name / filename).resolve()
    if root not in path.parents:  # 解析后必须仍在家人库根目录内
        raise HTTPException(400, "非法路径")
    if not path.is_file():
        raise HTTPException(404, "照片不存在")
    return path



@router.get("/faces/photo/{name}/{filename}")
def face_photo(name: str, filename: str, st: StateDep) -> FileResponse:
    path = _face_photo_path(st.settings.face_dir, name, filename)
    media = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".bmp": "image/bmp", ".webp": "image/webp"}
    return FileResponse(path, media_type=media.get(path.suffix.lower(), "image/jpeg"))



@router.delete("/faces/photo/{name}/{filename}")
def delete_face_photo(name: str, filename: str, st: StateDep) -> dict[str, Any]:
    path = _face_photo_path(st.settings.face_dir, name, filename)
    path.unlink()
    # 删除后重建索引，让内存里的向量库立刻反映磁盘变化
    # （只实现识别的组件没有索引可建，退回按目录统计，不报错）
    lib = _face_library(st)
    people: dict[str, int] = {}
    if lib is not None:
        try:
            people = lib.reload_gallery()
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除照片后重建家人库失败: %s", exc)
    if not people:
        from ...vision.face import list_known_people
        people = list_known_people(st.settings.face_dir)
    return {"ok": True, "people": people, "photos": list_face_photos(st.settings.face_dir)}



@router.post("/faces")
def add_face(payload: FaceAddIn, st: StateDep) -> dict[str, Any]:
    face = _require_face_library(st, stub_message="演示模式不支持录入家人，请切换到真实模式后重试")

    images = payload.all_images()
    if not images:
        raise HTTPException(400, "未提供图片：请传 image_b64（单张）或 images_b64（多张）")
    if len(images) > MAX_FACE_UPLOAD_IMAGES:
        raise HTTPException(
            400, f"一次最多上传 {MAX_FACE_UPLOAD_IMAGES} 张，请分批提交（本次 {len(images)} 张）"
        )
    total_chars = sum(len(one) for one in images)
    if total_chars > MAX_FACE_UPLOAD_TOTAL_CHARS:
        raise HTTPException(
            400,
            f"图片总大小超限（base64 约 {total_chars / 1_000_000:.1f}M 字符 > "
            f"{MAX_FACE_UPLOAD_TOTAL_CHARS / 1_000_000:.1f}M），请压缩后分批上传",
        )

    import base64
    import binascii

    # 逐张解码/录入，单张失败不影响其余；全部失败才沿用旧的 400 语义。
    added = 0
    failed: list[dict[str, Any]] = []
    for idx, one in enumerate(images):
        reason: str | None = None
        raw = one.split(",", 1)[-1]   # 兼容 data:image/jpeg;base64, 前缀
        try:
            buf = base64.b64decode(raw, validate=False)
        except (binascii.Error, ValueError) as exc:
            failed.append({"index": idx, "reason": f"图片 base64 解析失败: {exc}"})
            continue
        img = _decode_upload_image(buf)
        if img is None:
            reason = "不是有效图片"
        else:
            try:
                if not face.add_person(payload.name, img):
                    reason = "这张照片里没检出人脸，换一张正脸清晰的照片"
            except ValueError as exc:
                reason = str(exc)
            except Exception as exc:  # noqa: BLE001 - 单张失败不拖累其余
                reason = f"录入失败: {exc}"
        if reason is None:
            added += 1
        else:
            failed.append({"index": idx, "reason": reason})

    if added == 0:
        first = failed[0]["reason"] if failed else "录入失败"
        raise HTTPException(
            400,
            first if len(failed) <= 1 else f"全部 {len(failed)} 张录入失败：{first}",
        )

    return {
        "ok": True,
        "added": added,
        "total": len(images),
        "failed": failed,
        "people": face.list_people(),
    }



@router.post("/faces/reload")
def reload_faces(st: StateDep) -> dict[str, Any]:
    face = _require_face_library(
        st, stub_message="演示模式不支持修改家人库，请切换到真实模式后重试"
    )
    counts = face.reload_gallery()
    return {"ok": True, "people": counts}



class FaceRenameIn(BaseModel):
    old_name: str = Field(min_length=1, max_length=32)
    new_name: str = Field(min_length=1, max_length=32)



@router.put("/faces/rename")
def rename_face(payload: FaceRenameIn, st: StateDep) -> dict[str, Any]:
    """给家人改名：磁盘目录 + 内存索引一起改（向量与姓名无关，无需重算）。"""
    face = _require_face_library(
        st, stub_message="演示模式不支持修改家人库，请切换到真实模式后重试"
    )
    try:
        people = face.rename_person(payload.old_name, payload.new_name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "people": people,
        "photos": list_face_photos(st.settings.face_dir),
    }



@router.delete("/faces/person/{name}")
def delete_face_person(name: str, st: StateDep) -> dict[str, Any]:
    """按人删除：删掉某位家人的全部照片及其人脸索引。"""
    face = _require_face_library(
        st, stub_message="演示模式不支持修改家人库，请切换到真实模式后重试"
    )
    try:
        deleted = face.list_people().get(name, 0)
        people = face.delete_person(name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "deleted": deleted,
        "people": people,
        "photos": list_face_photos(st.settings.face_dir),
    }

