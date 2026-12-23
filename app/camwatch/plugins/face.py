"""人脸组件的可选管理能力契约：家人库查询 / 录入 / 改名 / 删除 / 重建索引。

管道热路径只要求 ``FaceRecognizer.recognize``（见 ``camwatch.plugins``）；
家人库管理页面（``/api/faces*`` 的写接口）还需要下面 5 个方法。
二者拆开是为了让「只做识别」的第三方实现可以只实现 ``FaceRecognizer``，
此时管理接口按能力探测返回 501，而不是在路由里逐个 ``hasattr`` 或抛
``AttributeError``。

第三方插件请从 ``camwatch.plugins`` 导入，不要依赖本模块路径。
契约版本见 ``camwatch.plugins.CONTRACT_VERSION``（``FaceLibrary`` 为 1.1 新增）。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

__all__ = ["FaceLibrary", "FACE_LIBRARY_METHODS", "supports_face_library"]

# 家人库管理能力的 5 个方法名（supports_face_library 与路由错误文案共用）
FACE_LIBRARY_METHODS: tuple[str, ...] = (
    "list_people",
    "add_person",
    "reload_gallery",
    "rename_person",
    "delete_person",
)


@runtime_checkable
class FaceLibrary(Protocol):
    """可选管理能力：家人库的查询 / 录入 / 重建索引 / 改名 / 删除。

    约定（与内置 InsightFaceRecognizer 一致）：
      - ``list_people() -> dict[str, int]``：{姓名: 有效照片数}
      - ``add_person(name, image, save=True) -> bool``：image 为 BGR 数组；
        检出人脸并入库返回 True；``save=True`` 时同时落盘到家人库目录
      - ``reload_gallery() -> dict[str, int]``：重建索引并返回人数统计
      - ``rename_person(old_name, new_name) -> dict[str, int]``：非法姓名抛 ValueError
      - ``delete_person(name) -> dict[str, int]``：删除该姓名全部照片与索引
    """

    def list_people(self) -> dict[str, int]: ...

    def add_person(self, name: str, image: Any, save: bool = True) -> bool: ...

    def reload_gallery(self) -> dict[str, int]: ...

    def rename_person(self, old_name: str, new_name: str) -> dict[str, int]: ...

    def delete_person(self, name: str) -> dict[str, int]: ...


def supports_face_library(face: Any) -> bool:
    """能力探测：组件具备 FaceLibrary 全部 5 个可调用方法才视为支持家人库管理。

    单点判定，路由与 ``/api/health`` 的能力字段共用，避免各处 ``hasattr`` 漂移。
    """
    if face is None:
        return False
    return all(callable(getattr(face, m, None)) for m in FACE_LIBRARY_METHODS)
